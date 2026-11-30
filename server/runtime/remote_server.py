"""The reference runtime server: any `Runtime`, served over the runtime-2.0
wire protocol (runtime-providers.md §15). `octopus runtime serve` runs it
around a `LocalRuntime`.

It exists for two reasons. A provider written in another language needs a
working server to read next to the spec; and the conformance suite runs
against `RemoteRuntime` talking to this server, so the protocol is tested end
to end rather than only described — a case that passes against LocalRuntime
and fails over the wire is a protocol bug, found here first.

Executions outlive the request that started them, as they must (a background
task's process outlives its caller): each is held here under an id until its
exit has been read and the client lets it go, or until `REAP_AFTER_EXIT_S`
after it exited. Its output frames are numbered, and the last
`REPLAY_FRAMES` stay readable, so a client whose stream dropped reattaches
with `?after=<seq>` and loses nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from ..workspace import UserPaths
from . import wire
from .base import ExecSpec, Execution, HistoryRow, Runtime, TenantId

logger = logging.getLogger(__name__)

READ_CHUNK = 64 * 1024
# Frames in flight between the child's pipes and the client: the bound is
# what turns a client that stopped reading into a child that blocks on write.
QUEUE_FRAMES = 64
REPLAY_FRAMES = 256
REAP_AFTER_EXIT_S = 300.0

# An account id as it may appear in a path: what Octopus issues (12 hex
# characters) and anything of the same shape. Refused otherwise, so a tenant
# cannot name a directory outside the layout by being called `../x`.
_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class _BadRequest(Exception):
    pass


def _tenant(value: Any) -> TenantId:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _TENANT_RE.match(value):
        raise _BadRequest(f"not a tenant id: {value!r}")
    return value


@dataclass
class _Served:
    """One execution, held for the client that started it."""

    id: str
    tenant: TenantId
    execution: Execution
    queue: asyncio.Queue[tuple[int, int, bytes]] = field(
        default_factory=lambda: asyncio.Queue(QUEUE_FRAMES)
    )
    sent: deque[tuple[int, int, bytes]] = field(
        default_factory=lambda: deque(maxlen=REPLAY_FRAMES)
    )
    seq: int = 0
    exited_at: float | None = None
    exit_sent: bool = False
    pump: asyncio.Task[None] | None = None
    reader_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def put(self, kind: int, payload: bytes = b"") -> None:
        self.seq += 1
        await self.queue.put((self.seq, kind, payload))


def _encode(seq: int, kind: int, payload: bytes) -> bytes:
    return wire.frame(kind, seq, payload)


class RuntimeServer:
    """The HTTP surface of one `Runtime`."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        token: str,
        dial_host: str | None = None,
    ) -> None:
        if not token:
            raise ValueError("a runtime server needs a token")
        self.runtime = runtime
        self._token = token.encode()
        self._dial_host = dial_host
        self._executions: dict[str, _Served] = {}
        self._reaper: asyncio.Task[None] | None = None
        self.app = Starlette(
            routes=self._routes(),
            on_startup=[self._startup],
            on_shutdown=[self._shutdown],
        )

    # ------------------------------------------------------------ plumbing

    def _authorized(self, request: Request) -> bool:
        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            presented.encode(), self._token
        )

    def _endpoint(
        self, handler: Callable[[Request], Awaitable[Response]]
    ) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            if not self._authorized(request):
                return JSONResponse({"error": "Unauthorized", "message": "bad token"}, 401)
            try:
                return await handler(request)
            except _BadRequest as exc:
                return JSONResponse({"error": "ValueError", "message": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001 — every error crosses the wire
                body = wire.error_body(exc)
                if body is None:
                    logger.exception("runtime server: %s failed", request.url.path)
                    return JSONResponse(
                        {"error": "Internal", "message": f"{type(exc).__name__}: {exc}"}, 500
                    )
                return JSONResponse(body, wire.STATUS[body["error"]])

        return endpoint

    def _routes(self) -> list[Route]:
        def r(path: str, handler: Callable[[Request], Awaitable[Response]], *methods: str) -> Route:
            return Route(path, self._endpoint(handler), methods=list(methods or ("POST",)))

        return [
            r("/v1/info", self.info, "GET"),
            r("/v1/ensure", self.ensure),
            r("/v1/release", self.release),
            r("/v1/expose", self.expose),
            r("/v1/confine", self.confine),
            r("/v1/home", self.home),
            r("/v1/getenv", self.getenv),
            r("/v1/stat", self.stat),
            r("/v1/realpath", self.realpath),
            r("/v1/files", self.read_file, "GET"),
            r("/v1/files", self.write_file, "PUT"),
            r("/v1/files/append", self.append_file),
            r("/v1/list_dir", self.list_dir),
            r("/v1/glob", self.glob),
            r("/v1/make_dirs", self.make_dirs),
            r("/v1/remove", self.remove),
            r("/v1/copy", self.copy),
            r("/v1/rename", self.rename),
            r("/v1/history/{op}", self.history),
            r("/v1/exec", self.exec),
            r("/v1/exec/{id}/output", self.output, "GET"),
            r("/v1/exec/{id}/stdin", self.stdin),
            r("/v1/exec/{id}/stdin/close", self.stdin_close),
            r("/v1/exec/{id}/signal", self.signal),
            r("/v1/exec/{id}", self.forget, "DELETE"),
        ]

    async def _startup(self) -> None:
        await self.runtime.start()
        self._reaper = asyncio.create_task(self._reap_forever())

    async def _shutdown(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
        for served in list(self._executions.values()):
            if served.execution.returncode is None:
                served.execution.signal(9, group=True)
            if served.pump is not None:
                served.pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await served.pump
        self._executions.clear()
        await self.runtime.close()

    @staticmethod
    async def _json(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise _BadRequest(f"body is not JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise _BadRequest("body must be a JSON object")
        return body

    @staticmethod
    def _ok(value: Any = None) -> Response:
        return JSONResponse({"value": value})

    # ---------------------------------------------------------- the surface

    async def info(self, request: Request) -> Response:
        """The protocol version and the layout: `paths` is a pure function of
        the tenant, so the client computes it from these templates rather
        than asking for every call."""
        tenant_paths = self.runtime.paths(wire.TENANT_PLACEHOLDER)
        return JSONResponse(
            {
                "protocol": wire.PROTOCOL_VERSION,
                "name": self.runtime.name,
                "paths": {
                    "install": wire.paths_to_wire(self.runtime.paths(None)),
                    "tenant": wire.paths_to_wire(tenant_paths),
                },
                "callback_base": {
                    "install": self.runtime.callback_base(None),
                    "tenant": self.runtime.callback_base(wire.TENANT_PLACEHOLDER),
                },
            }
        )

    async def ensure(self, request: Request) -> Response:
        await self.runtime.ensure(_tenant((await self._json(request)).get("tenant")))
        return self._ok()

    async def release(self, request: Request) -> Response:
        await self.runtime.release(_tenant((await self._json(request)).get("tenant")))
        return self._ok()

    async def expose(self, request: Request) -> Response:
        exposed = await self.runtime.expose(_tenant((await self._json(request)).get("tenant")))
        dial = exposed.dial
        if self._dial_host is not None:
            dial = f"{self._dial_host}:{dial.rpartition(':')[2]}"
        return self._ok({"port": exposed.port, "dial": dial})

    async def confine(self, request: Request) -> Response:
        b = await self._json(request)
        path = await self.runtime.confine(
            b.get("requested"), _tenant(b.get("tenant")), extra_roots=b.get("extra_roots")
        )
        return self._ok(path)

    async def home(self, request: Request) -> Response:
        return self._ok(await self.runtime.home(_tenant((await self._json(request)).get("tenant"))))

    async def getenv(self, request: Request) -> Response:
        b = await self._json(request)
        return self._ok(await self.runtime.getenv(_tenant(b.get("tenant")), str(b["name"])))

    async def stat(self, request: Request) -> Response:
        b = await self._json(request)
        return self._ok(wire.stat_to_wire(await self.runtime.stat(_tenant(b.get("tenant")), b["path"])))

    async def realpath(self, request: Request) -> Response:
        b = await self._json(request)
        return self._ok(await self.runtime.realpath(_tenant(b.get("tenant")), b["path"]))

    async def read_file(self, request: Request) -> Response:
        q = request.query_params
        data = await self.runtime.read_file(
            _tenant(q.get("tenant")),
            q["path"],
            offset=int(q.get("offset", "0")),
            length=int(q.get("length", "-1")),
        )
        return Response(data, media_type="application/octet-stream")

    async def write_file(self, request: Request) -> Response:
        q = request.query_params
        mode = q.get("mode")
        await self.runtime.write_file(
            _tenant(q.get("tenant")),
            q["path"],
            await request.body(),
            mode=int(mode) if mode is not None else None,
        )
        return self._ok()

    async def append_file(self, request: Request) -> Response:
        q = request.query_params
        await self.runtime.append_file(_tenant(q.get("tenant")), q["path"], await request.body())
        return self._ok()

    async def list_dir(self, request: Request) -> Response:
        b = await self._json(request)
        entries = await self.runtime.list_dir(_tenant(b.get("tenant")), b["path"])
        return self._ok([e.__dict__ for e in entries])

    async def glob(self, request: Request) -> Response:
        b = await self._json(request)
        return self._ok(await self.runtime.glob(_tenant(b.get("tenant")), b["root"], b["pattern"]))

    async def make_dirs(self, request: Request) -> Response:
        b = await self._json(request)
        await self.runtime.make_dirs(_tenant(b.get("tenant")), b["path"])
        return self._ok()

    async def remove(self, request: Request) -> Response:
        b = await self._json(request)
        removed = await self.runtime.remove(
            _tenant(b.get("tenant")), b["path"], recursive=bool(b.get("recursive"))
        )
        return self._ok(removed)

    async def copy(self, request: Request) -> Response:
        b = await self._json(request)
        await self.runtime.copy(_tenant(b.get("tenant")), b["src"], b["dst"])
        return self._ok()

    async def rename(self, request: Request) -> Response:
        b = await self._json(request)
        await self.runtime.rename(_tenant(b.get("tenant")), b["src"], b["dst"])
        return self._ok()

    async def history(self, request: Request) -> Response:
        op = request.path_params["op"]
        b = await self._json(request)
        rt, tenant = self.runtime, _tenant(b.get("tenant"))
        if op == "append":
            rows = [wire.row_from_wire(r) for r in b["rows"]]
            await rt.history_append(tenant, b["session_id"], rows)
            return self._ok()
        if op == "read":
            rows_out: list[HistoryRow] = await rt.history_read(
                tenant,
                b["session_id"],
                max_seq=b.get("max_seq"),
                limit=int(b.get("limit", 0)),
                offset=int(b.get("offset", 0)),
                newest_first=bool(b.get("newest_first")),
            )
            return self._ok([wire.row_to_wire(r) for r in rows_out])
        if op == "count":
            return self._ok(await rt.history_count(tenant, b["session_id"]))
        if op == "last":
            last = await rt.history_last(tenant)
            return self._ok({sid: wire.row_to_wire(r) for sid, r in last.items()})
        if op == "copy":
            return self._ok(
                await rt.history_copy(tenant, b["src"], b["dst"], max_seq=int(b["max_seq"]))
            )
        if op == "set_attachments":
            await rt.history_set_attachments(
                tenant, b["session_id"], int(b["seq"]), list(b["attachments"])
            )
            return self._ok()
        if op == "delete":
            await rt.history_delete(tenant, b["session_id"], from_seq=b.get("from_seq"))
            return self._ok()
        if op == "sessions":
            return self._ok(await rt.history_sessions(tenant))
        if op == "flush":
            await rt.history_flush(tenant)
            return self._ok()
        raise _BadRequest(f"no history operation {op!r}")

    # ---------------------------------------------------------- executions

    async def exec(self, request: Request) -> Response:
        b = await self._json(request)
        spec = ExecSpec(
            tenant=_tenant(b.get("tenant")),
            argv=[str(a) for a in b["argv"]],
            env={str(k): str(v) for k, v in (b.get("env") or {}).items()},
            base=b.get("base", "agent"),
            cwd=b.get("cwd"),
            stdin=b.get("stdin", "devnull"),
            stderr=b.get("stderr", "pipe"),
            process_group=bool(b.get("process_group", True)),
            line_limit=b.get("line_limit"),
            hints={str(k): str(v) for k, v in (b.get("hints") or {}).items()},
        )
        execution = await self.runtime.exec(spec)
        served = _Served(id=uuid.uuid4().hex, tenant=spec.tenant, execution=execution)
        served.pump = asyncio.create_task(self._pump(served))
        self._executions[served.id] = served
        return self._ok(served.id)

    async def _pump(self, served: _Served) -> None:
        """The child's pipes into numbered frames, then its exit."""
        ex = served.execution

        async def drain(stream: Any, data_kind: int, eof_kind: int) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.read(READ_CHUNK)
                if not chunk:
                    break
                await served.put(data_kind, chunk)
            await served.put(eof_kind)

        await asyncio.gather(
            drain(ex.stdout, wire.STDOUT, wire.STDOUT_EOF),
            drain(ex.stderr, wire.STDERR, wire.STDERR_EOF),
        )
        if ex.stderr is None:
            await served.put(wire.STDERR_EOF)
        code = await ex.wait()
        served.exited_at = time.monotonic()
        await served.put(wire.EXIT, wire.dumps({"code": code}))

    def _served(self, request: Request) -> _Served:
        served = self._executions.get(request.path_params["id"])
        if served is None:
            raise FileNotFoundError(f"no execution {request.path_params['id']}")
        return served

    async def output(self, request: Request) -> Response:
        served = self._served(request)
        after = int(request.query_params.get("after", "0"))
        if served.reader_lock.locked():
            raise _BadRequest("the execution's output is already being read")

        async def frames() -> AsyncIterator[bytes]:
            async with served.reader_lock:
                for seq, kind, payload in list(served.sent):
                    if seq > after:
                        yield _encode(seq, kind, payload)
                        if kind == wire.EXIT:
                            return
                if served.exit_sent:
                    return
                while True:
                    item = await served.queue.get()
                    served.sent.append(item)
                    seq, kind, payload = item
                    if kind == wire.EXIT:
                        served.exit_sent = True
                    yield _encode(seq, kind, payload)
                    if kind == wire.EXIT:
                        return

        return StreamingResponse(frames(), media_type="application/octet-stream")

    async def stdin(self, request: Request) -> Response:
        served = self._served(request)
        writer = served.execution.stdin
        if writer is None:
            raise _BadRequest("the execution has no stdin pipe")
        data = await request.body()
        async with served.stdin_lock:
            writer.write(data)
            await writer.drain()
        return self._ok()

    async def stdin_close(self, request: Request) -> Response:
        served = self._served(request)
        writer = served.execution.stdin
        if writer is not None and not writer.is_closing():
            async with served.stdin_lock:
                writer.close()
        return self._ok()

    async def signal(self, request: Request) -> Response:
        served = self._served(request)
        b = await self._json(request)
        return self._ok(served.execution.signal(int(b["sig"]), group=bool(b.get("group", True))))

    async def forget(self, request: Request) -> Response:
        served = self._executions.pop(request.path_params["id"], None)
        if served is not None and served.execution.returncode is None:
            # Let go of a running execution: nobody can read it any more, so
            # it must not run on unobserved.
            served.execution.signal(9, group=True)
        return self._ok()

    async def _reap_forever(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for key, served in list(self._executions.items()):
                if served.exited_at is not None and now - served.exited_at > REAP_AFTER_EXIT_S:
                    self._executions.pop(key, None)


def paths_from_templates(templates: dict[str, Any], tenant: TenantId) -> UserPaths:
    """`UserPaths` for `tenant` from `/v1/info`'s templates — the client's half
    of `info`, here so both halves of the template rule are in one file."""
    from pathlib import Path

    if tenant is None:
        fields = templates["install"]
    else:
        if not _TENANT_RE.match(tenant):
            raise ValueError(f"not a tenant id: {tenant!r}")
        fields = {
            k: v.replace(wire.TENANT_PLACEHOLDER, tenant) for k, v in templates["tenant"].items()
        }
    return UserPaths(**{f: Path(fields[f]) for f in wire.PATH_FIELDS})
