"""RemoteRuntime — a `Runtime` reached over the runtime-2.0 wire protocol
(runtime-providers.md §15).

`runtime_provider = "remote"` with `runtime_url` and `runtime_token` set runs
every tenant's work wherever that URL is served — by `octopus runtime serve`
(the reference server, wrapping a LocalRuntime on the far box) or by any
provider that speaks the protocol. Nothing above the `Runtime` interface can
tell the difference, which is the point: the conformance suite passes against
this client exactly as it does against LocalRuntime.

Three things the network makes this client do that LocalRuntime never had to:

* **Unreachable is offline.** A connection that fails, or a server that
  answers 503, is `RuntimeOffline` — the caller's existing handling (§13).
* **History appends are written behind.** A turn appends a row per event; a
  round trip per row would put the network's latency on every token. Appends
  are batched per tenant (32 rows or half a second, the batching LocalHistory
  does for the same reason) and every other history call for that tenant
  flushes first, so a reader always sees what was appended before it.
* **An execution's output is a stream that can drop.** The client reattaches
  after the last frame it read (frames are numbered), so a blip loses nothing;
  a stream that cannot be reattached ends the execution's streams and makes
  `wait()` raise `RuntimeOffline`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Sequence
from typing import Any

import httpx

from ..config import settings
from ..workspace import UserPaths
from . import wire
from .base import (
    DirEntry,
    ExecSpec,
    Exposed,
    FileStat,
    HistoryRow,
    RuntimeOffline,
    TenantId,
)
from .remote_server import paths_from_templates

logger = logging.getLogger(__name__)

FLUSH_AFTER_SECONDS = 0.5
FLUSH_EVERY_APPENDS = 32
# How many times a dropped output stream is reattached, and how long between.
REATTACH_ATTEMPTS = 5
REATTACH_DELAY_S = 0.5
# A reader's buffer beyond which the output stream stops being read — the
# remote counterpart of a full pipe. Never below the reader's line limit, so a
# line that fits the limit always fits the buffer.
HIGH_WATER = 1024 * 1024
_DEFAULT_LINE_LIMIT = 64 * 1024  # asyncio's StreamReader default


class _Pipe:
    """One of an execution's output streams, as `AsyncReader`.

    Fed by the output pump and read by the caller. Feeding waits while the
    buffer is past its high-water mark *and* holds a complete line — while a
    reader could make progress — so a caller that stops reading stops the
    stream, and a long line still arrives whole."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._high = max(HIGH_WATER, 2 * limit)
        self._buf = bytearray()
        self._eof = False
        self._changed = asyncio.Condition()

    async def feed(self, data: bytes) -> None:
        async with self._changed:
            await self._changed.wait_for(
                lambda: len(self._buf) < self._high or b"\n" not in self._buf
            )
            self._buf += data
            self._changed.notify_all()

    async def feed_eof(self) -> None:
        async with self._changed:
            self._eof = True
            self._changed.notify_all()

    async def readline(self) -> bytes:
        async with self._changed:
            while True:
                i = self._buf.find(b"\n")
                if i >= 0:
                    if i + 1 > self._limit:
                        raise ValueError("Separator is found, but chunk is longer than limit")
                    line = bytes(self._buf[: i + 1])
                    del self._buf[: i + 1]
                    self._changed.notify_all()
                    return line
                if len(self._buf) > self._limit:
                    raise ValueError("Separator is not found, and chunk exceed the limit")
                if self._eof:
                    line = bytes(self._buf)
                    self._buf.clear()
                    self._changed.notify_all()
                    return line
                await self._changed.wait()

    async def read(self, n: int = -1) -> bytes:
        async with self._changed:
            if n < 0:
                # Drained as it arrives, not held until EOF: a buffer left
                # full would keep the feeder waiting for room, and the feeder
                # is what brings the EOF — reading everything must keep the
                # stream moving, as reading a pipe to the end does.
                collected = bytearray()
                while True:
                    collected += self._buf
                    self._buf.clear()
                    self._changed.notify_all()
                    if self._eof:
                        break
                    await self._changed.wait()
                return bytes(collected)
            else:
                await self._changed.wait_for(lambda: self._eof or len(self._buf) > 0)
                data = bytes(self._buf[:n])
                del self._buf[:n]
            self._changed.notify_all()
            return data

    def __aiter__(self) -> _Pipe:
        return self

    async def __anext__(self) -> bytes:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


class _Stdin:
    """The execution's stdin, as `AsyncWriter`. `write` queues; a writer task
    sends in order; `drain` waits for everything written so far."""

    def __init__(self, execution: RemoteExecution) -> None:
        self._ex = execution
        self._pending: deque[bytes] = deque()
        self._closing = False
        self._task: asyncio.Task[None] | None = None
        self._error: BaseException | None = None

    def write(self, data: bytes) -> None:
        if self._closing:
            raise RuntimeError("write after close")
        if data:
            self._pending.append(bytes(data))
            self._kick()

    def _kick(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._send())

    async def _send(self) -> None:
        try:
            while self._pending:
                chunk = self._pending.popleft()
                await self._ex._call("POST", "stdin", content=chunk)
            if self._closing:
                await self._ex._call("POST", "stdin/close")
        except BaseException as exc:  # noqa: BLE001 — surfaced on the next drain
            self._error = exc
            self._pending.clear()

    async def drain(self) -> None:
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)
        if self._error is not None:
            error, self._error = self._error, None
            if isinstance(error, RuntimeOffline):
                raise error
            raise BrokenPipeError(str(error)) from error

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._kick()

    def is_closing(self) -> bool:
        return self._closing


class RemoteExecution:
    """An execution held by the runtime server, as the `Execution` protocol."""

    def __init__(self, runtime: RemoteRuntime, exec_id: str, spec: ExecSpec) -> None:
        self._rt = runtime
        self.id = exec_id
        self.spec = spec
        limit = spec.line_limit or _DEFAULT_LINE_LIMIT
        self.stdout: _Pipe | None = _Pipe(limit)
        self.stderr: _Pipe | None = _Pipe(limit) if spec.stderr == "pipe" else None
        self.stdin: _Stdin | None = _Stdin(self) if spec.stdin == "pipe" else None
        self._returncode: int | None = None
        self._exited = asyncio.Event()
        self._lost: RuntimeOffline | None = None
        self._last_seq = 0
        self._pump = asyncio.get_running_loop().create_task(self._read_output())

    @property
    def returncode(self) -> int | None:
        return self._returncode

    async def _call(self, method: str, suffix: str, **kw: Any) -> Any:
        return await self._rt._request(method, f"/v1/exec/{self.id}/{suffix}", **kw)

    async def _read_output(self) -> None:
        attempts = 0
        stderr_sink = self.stderr if self.stderr is not None else self.stdout
        while True:
            try:
                async with self._rt._client().stream(
                    "GET",
                    f"/v1/exec/{self.id}/output",
                    params={"after": self._last_seq},
                    timeout=httpx.Timeout(None, connect=10.0),
                ) as resp:
                    if resp.status_code != 200:
                        body = json.loads(await resp.aread() or b"null")
                        wire.raise_for(body, resp.status_code)
                    buf = bytearray()
                    async for chunk in resp.aiter_raw():
                        attempts = 0
                        buf += chunk
                        while len(buf) >= wire.HEADER_SIZE:
                            kind, seq, length = wire.unpack_header(bytes(buf[: wire.HEADER_SIZE]))
                            if len(buf) < wire.HEADER_SIZE + length:
                                break
                            payload = bytes(buf[wire.HEADER_SIZE : wire.HEADER_SIZE + length])
                            del buf[: wire.HEADER_SIZE + length]
                            if seq <= self._last_seq:
                                continue  # replayed: already delivered
                            self._last_seq = seq
                            if await self._deliver(kind, payload, stderr_sink):
                                return
            except asyncio.CancelledError:
                raise
            except FileNotFoundError as exc:
                # The server no longer holds the execution: nothing to reattach to.
                await self._lose(f"the runtime no longer has the execution: {exc}")
                return
            except Exception as exc:  # noqa: BLE001 — a dropped connection, in any of its shapes
                attempts += 1
                if attempts > REATTACH_ATTEMPTS:
                    await self._lose(f"the execution's output stream was lost: {exc}")
                    return
                await asyncio.sleep(REATTACH_DELAY_S)
                continue
            # The stream ended without an exit frame: reattach.
            attempts += 1
            if attempts > REATTACH_ATTEMPTS:
                await self._lose("the execution's output stream ended before it exited")
                return
            await asyncio.sleep(REATTACH_DELAY_S)

    async def _deliver(self, kind: int, payload: bytes, stderr_sink: _Pipe | None) -> bool:
        """One frame to its reader; True once the execution has exited."""
        if kind == wire.STDOUT and self.stdout is not None:
            await self.stdout.feed(payload)
        elif kind == wire.STDERR and stderr_sink is not None:
            await stderr_sink.feed(payload)
        elif kind == wire.STDOUT_EOF and self.stdout is not None:
            await self.stdout.feed_eof()
        elif kind == wire.STDERR_EOF and self.stderr is not None:
            await self.stderr.feed_eof()
        elif kind == wire.EXIT:
            self._returncode = int(json.loads(payload)["code"])
            self._exited.set()
            # Let the server let go of it; best-effort.
            with contextlib.suppress(Exception):
                await self._rt._request("DELETE", f"/v1/exec/{self.id}")
            return True
        return False

    async def _lose(self, reason: str) -> None:
        self._lost = RuntimeOffline(reason)
        for pipe in (self.stdout, self.stderr):
            if pipe is not None:
                await pipe.feed_eof()
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        if self._returncode is None:
            assert self._lost is not None
            raise self._lost
        return self._returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        async def nothing() -> bytes:
            return b""

        out, err = await asyncio.gather(
            self.stdout.read() if self.stdout is not None else nothing(),
            self.stderr.read() if self.stderr is not None else nothing(),
        )
        await self.wait()
        return out, err

    def signal(self, sig: int, *, group: bool = True) -> bool:
        """Queued, as the protocol allows: the signal is on its way when this
        returns. True for a group signal to a process not yet known to have
        exited — the answer the server would give, without waiting for it."""
        if self._returncode is not None or self._exited.is_set():
            return False

        async def send() -> None:
            try:
                await self._call("POST", "signal", json={"sig": sig, "group": group})
            except Exception:  # noqa: BLE001 — best-effort, like a local kill
                logger.debug("signal %s to execution %s not delivered", sig, self.id, exc_info=True)

        asyncio.get_running_loop().create_task(send())
        return group

    def __repr__(self) -> str:
        return f"<RemoteExecution {self.id} rc={self._returncode}>"


class _HistoryBuffer:
    """Appends not yet sent, per (tenant, session), in order."""

    def __init__(self) -> None:
        self.rows: dict[TenantId, list[tuple[str, HistoryRow]]] = {}
        self.timer: dict[TenantId, asyncio.TimerHandle] = {}
        self.lock: dict[TenantId, asyncio.Lock] = {}


class RemoteRuntime:
    """The `Runtime` protocol, over HTTP to a runtime server."""

    def __init__(self, url: str | None = None, token: str | None = None) -> None:
        self.url = (url if url is not None else settings.runtime_url).rstrip("/")
        self.token = token if token is not None else settings.runtime_token
        self.name = "remote"
        self._http: httpx.AsyncClient | None = None
        self._info: dict[str, Any] | None = None
        self._history = _HistoryBuffer()

    # ------------------------------------------------------------ plumbing

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=httpx.Timeout(60.0, connect=10.0),
            )
        return self._http

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        params: dict[str, Any] | None = None,
        raw: bool = False,
    ) -> Any:
        try:
            resp = await self._client().request(
                method, path, json=json, content=content,
                params={k: v for k, v in (params or {}).items() if v is not None},
            )
        except httpx.TransportError as exc:
            raise RuntimeOffline(f"the runtime at {self.url} is unreachable: {exc}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {"error": "Internal", "message": resp.text[:500]}
            if resp.status_code == 401:
                raise RuntimeOffline(f"the runtime at {self.url} refused this server's token")
            wire.raise_for(body, resp.status_code)
        if raw:
            return resp.content
        return resp.json().get("value")

    async def _post(self, op: str, tenant: TenantId, **body: Any) -> Any:
        return await self._request("POST", f"/v1/{op}", json={"tenant": tenant, **body})

    def _layout(self) -> dict[str, Any]:
        if self._info is None:
            raise RuntimeError("RemoteRuntime.start() has not run: the layout is not known yet")
        return self._info

    # ----------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Connect: read the protocol version and the layout."""
        if not self.url:
            raise ValueError("runtime_provider 'remote' needs runtime_url")
        info = await self._request("GET", "/v1/info", raw=True)
        parsed = json.loads(info)
        if parsed.get("protocol") != wire.PROTOCOL_VERSION:
            raise RuntimeError(
                f"the runtime at {self.url} speaks {parsed.get('protocol')!r}, "
                f"this server {wire.PROTOCOL_VERSION!r}"
            )
        # The layout is every `UserPaths` field, and a field is added when a
        # new kind of tenant state is (an Antigravity credential's home, for
        # one). A runtime that predates one would otherwise connect and fail
        # with a KeyError at the first file op that needs it; refused here, it
        # says which, and that the runtime is the one to upgrade.
        paths = parsed.get("paths") or {}
        missing = sorted(
            {f for f in wire.PATH_FIELDS for part in ("install", "tenant")
             if f not in (paths.get(part) or {})}
        )
        if missing:
            raise RuntimeError(
                f"the runtime at {self.url} lays out no {', '.join(missing)}: it "
                f"predates this server's layout; upgrade the runtime"
            )
        self._info = parsed

    async def close(self) -> None:
        with contextlib.suppress(RuntimeOffline):
            for tenant in list(self._history.rows):
                await self.history_flush(tenant)
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def ensure(self, tenant: TenantId) -> None:
        await self._post("ensure", tenant)

    async def release(self, tenant: TenantId) -> None:
        await self._flush_history(tenant)
        await self._post("release", tenant)

    async def exec(self, spec: ExecSpec) -> RemoteExecution:
        exec_id = await self._post(
            "exec",
            spec.tenant,
            argv=list(spec.argv),
            env=dict(spec.env),
            base=spec.base,
            cwd=spec.cwd,
            stdin=spec.stdin,
            stderr=spec.stderr,
            process_group=spec.process_group,
            line_limit=spec.line_limit,
            hints=dict(spec.hints),
        )
        return RemoteExecution(self, exec_id, spec)

    async def expose(self, tenant: TenantId) -> Exposed:
        value = await self._post("expose", tenant)
        return Exposed(port=int(value["port"]), dial=str(value["dial"]))

    def callback_base(self, tenant: TenantId) -> str:
        bases = self._layout()["callback_base"]
        if tenant is None:
            return str(bases["install"])
        return str(bases["tenant"]).replace(wire.TENANT_PLACEHOLDER, tenant)

    def paths(self, tenant: TenantId) -> UserPaths:
        return paths_from_templates(self._layout()["paths"], tenant)

    async def confine(
        self, requested: str | None, tenant: TenantId, *, extra_roots: list[str] | None = None
    ) -> str:
        # A refusal arrives as `WorkspaceError`, raised again by `wire.raise_for`.
        return str(
            await self._post("confine", tenant, requested=requested, extra_roots=extra_roots)
        )

    # --------------------------------------------------------------- files

    async def home(self, tenant: TenantId) -> str:
        return str(await self._post("home", tenant))

    async def getenv(self, tenant: TenantId, name: str) -> str | None:
        return await self._post("getenv", tenant, name=name)

    async def stat(self, tenant: TenantId, path: str) -> FileStat | None:
        return wire.stat_from_wire(await self._post("stat", tenant, path=path))

    async def realpath(self, tenant: TenantId, path: str) -> str:
        return str(await self._post("realpath", tenant, path=path))

    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes:
        return bytes(
            await self._request(
                "GET", "/v1/files",
                params={"tenant": tenant, "path": path, "offset": offset, "length": length},
                raw=True,
            )
        )

    async def write_file(
        self, tenant: TenantId, path: str, data: bytes, *, mode: int | None = None
    ) -> None:
        await self._request(
            "PUT", "/v1/files",
            params={"tenant": tenant, "path": path, "mode": mode},
            content=bytes(data),
        )

    async def append_file(self, tenant: TenantId, path: str, data: bytes) -> None:
        await self._request(
            "POST", "/v1/files/append",
            params={"tenant": tenant, "path": path},
            content=bytes(data),
        )

    async def list_dir(self, tenant: TenantId, path: str) -> list[DirEntry]:
        return [wire.entry_from_wire(e) for e in await self._post("list_dir", tenant, path=path)]

    async def glob(self, tenant: TenantId, root: str, pattern: str) -> list[str]:
        return [str(p) for p in await self._post("glob", tenant, root=root, pattern=pattern)]

    async def make_dirs(self, tenant: TenantId, path: str) -> None:
        await self._post("make_dirs", tenant, path=path)

    async def remove(self, tenant: TenantId, path: str, *, recursive: bool = False) -> bool:
        return bool(await self._post("remove", tenant, path=path, recursive=recursive))

    async def copy(self, tenant: TenantId, src: str, dst: str) -> None:
        await self._post("copy", tenant, src=src, dst=dst)

    async def rename(self, tenant: TenantId, src: str, dst: str) -> None:
        await self._post("rename", tenant, src=src, dst=dst)

    # ------------------------------------------------------------- history

    def _history_lock(self, tenant: TenantId) -> asyncio.Lock:
        lock = self._history.lock.get(tenant)
        if lock is None:
            lock = self._history.lock[tenant] = asyncio.Lock()
        return lock

    async def _flush_history(self, tenant: TenantId) -> None:
        """Send this tenant's pending appends, in order. On failure the rows
        stay pending — nothing is dropped — and the error is the caller's."""
        handle = self._history.timer.pop(tenant, None)
        if handle is not None:
            handle.cancel()
        async with self._history_lock(tenant):
            pending = self._history.rows.get(tenant)
            while pending:
                session_id = pending[0][0]
                batch = []
                while pending and pending[0][0] == session_id:
                    batch.append(pending[0][1])
                    pending.pop(0)
                try:
                    await self._post(
                        "history/append", tenant, session_id=session_id,
                        rows=[wire.row_to_wire(r) for r in batch],
                    )
                except BaseException:
                    pending[:0] = [(session_id, r) for r in batch]
                    raise
            self._history.rows.pop(tenant, None)

    def _flush_later(self, tenant: TenantId) -> None:
        if tenant in self._history.timer:
            return
        loop = asyncio.get_running_loop()

        def fire() -> None:
            self._history.timer.pop(tenant, None)
            task = loop.create_task(self._flush_history(tenant))
            task.add_done_callback(_log_flush_failure)

        self._history.timer[tenant] = loop.call_later(FLUSH_AFTER_SECONDS, fire)

    async def history_append(
        self, tenant: TenantId, session_id: str, rows: Sequence[HistoryRow]
    ) -> None:
        if not rows:
            return
        pending = self._history.rows.setdefault(tenant, [])
        pending.extend((session_id, r) for r in rows)
        if len(pending) >= FLUSH_EVERY_APPENDS:
            await self._flush_history(tenant)
        else:
            self._flush_later(tenant)

    async def _history_call(self, op: str, tenant: TenantId, **body: Any) -> Any:
        await self._flush_history(tenant)
        return await self._post(f"history/{op}", tenant, **body)

    async def history_read(
        self,
        tenant: TenantId,
        session_id: str,
        *,
        max_seq: int | None = None,
        limit: int = 0,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[HistoryRow]:
        rows = await self._history_call(
            "read", tenant, session_id=session_id, max_seq=max_seq, limit=limit,
            offset=offset, newest_first=newest_first,
        )
        return [wire.row_from_wire(r) for r in rows]

    async def history_count(self, tenant: TenantId, session_id: str) -> int:
        return int(await self._history_call("count", tenant, session_id=session_id))

    async def history_last(self, tenant: TenantId) -> dict[str, HistoryRow]:
        last = await self._history_call("last", tenant)
        return {sid: wire.row_from_wire(r) for sid, r in last.items()}

    async def history_copy(self, tenant: TenantId, src: str, dst: str, *, max_seq: int) -> int:
        return int(await self._history_call("copy", tenant, src=src, dst=dst, max_seq=max_seq))

    async def history_set_attachments(
        self, tenant: TenantId, session_id: str, seq: int, attachments: list[dict[str, Any]]
    ) -> None:
        await self._history_call(
            "set_attachments", tenant, session_id=session_id, seq=seq, attachments=attachments
        )

    async def history_delete(
        self, tenant: TenantId, session_id: str, *, from_seq: int | None = None
    ) -> None:
        await self._history_call("delete", tenant, session_id=session_id, from_seq=from_seq)

    async def history_sessions(self, tenant: TenantId) -> list[str]:
        return [str(s) for s in await self._history_call("sessions", tenant)]

    async def history_flush(self, tenant: TenantId) -> None:
        await self._history_call("flush", tenant)


def _log_flush_failure(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # Kept pending and retried by the next history call for the tenant,
        # which raises if the runtime is still unreachable.
        logger.warning("history appends not yet written to the runtime: %s", exc)
