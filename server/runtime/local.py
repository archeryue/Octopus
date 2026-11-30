"""LocalRuntime — a tenant's work runs as a child process on this box.

The default provider, and byte-for-byte the behaviour Octopus had before the
interface existed (runtime-providers.md §1): every spawn site's flags map onto
`ExecSpec` one to one, the streams handed back are asyncio's own, and the
process-group signalling is the code `harness/run.py` always used. It isolates
nothing — accounts share this box at isolation level A (multi-tenancy.md §2).
"""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..child_env import agent_env
from ..config import settings
from ..workspace import UserPaths, confine, paths_for
from .base import BaseEnv, DirEntry, ExecSpec, Exposed, FileStat, HistoryRow, TenantId
from .local_files import LocalFiles
from .local_history import LocalHistory

_STDIN = {
    "devnull": asyncio.subprocess.DEVNULL,
    "pipe": asyncio.subprocess.PIPE,
    "inherit": None,
}
_STDERR = {
    "pipe": asyncio.subprocess.PIPE,
    "stdout": asyncio.subprocess.STDOUT,
}


# The `minimal` base's variables, and what each falls back to when the server
# was started without it (a bare systemd unit has no LANG).
_MINIMAL_DEFAULTS = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
}


def base_env(base: BaseEnv) -> dict[str, str]:
    """The environment a child on this box starts from (runtime-providers.md
    §4): this machine's — the server's — minus everything `OCTOPUS_*`."""
    if base == "agent":
        return agent_env(os.environ)
    if base == "minimal":
        return {k: os.environ.get(k, d) for k, d in _MINIMAL_DEFAULTS.items()}
    raise ValueError(f"unknown base environment {base!r}")


def terminate_process_group(proc: asyncio.subprocess.Process, sig: int) -> bool:
    """Signal the whole process group led by `proc` (so nested children die
    with it), falling back to the direct child if the group can't be resolved.
    Returns True if a group signal was sent. Idempotent / best-effort —
    swallows the races where the process already exited (turn-safety.md §2)."""
    if proc.returncode is not None:
        return False
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError):
        pgid = None
    if pgid is not None:
        try:
            os.killpg(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    try:
        proc.send_signal(sig)
    except (ProcessLookupError, PermissionError):
        pass
    return False


class LocalExecution:
    """An `asyncio.subprocess.Process`, as the `Execution` protocol.

    The streams are the process's own `StreamWriter`/`StreamReader`, so a
    caller reads and writes exactly what it did before. `pid` is local-only —
    not on the protocol — and exists for the diagnostics and tests that inspect
    a real local process; nothing that must work under another provider may
    rely on it.
    """

    def __init__(self, process: asyncio.subprocess.Process, spec: ExecSpec) -> None:
        self.process = process
        self.spec = spec
        self.stdin = process.stdin
        self.stdout = process.stdout
        self.stderr = process.stderr

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def returncode(self) -> int | None:
        return self.process.returncode

    async def wait(self) -> int:
        return await self.process.wait()

    async def communicate(self) -> tuple[bytes, bytes]:
        out, err = await self.process.communicate()
        return out or b"", err or b""

    def signal(self, sig: int, *, group: bool = True) -> bool:
        if group:
            return terminate_process_group(self.process, sig)
        if self.process.returncode is not None:
            return False
        try:
            self.process.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            pass
        return False

    def __repr__(self) -> str:
        return f"<LocalExecution pid={self.process.pid} rc={self.process.returncode}>"


def _free_port() -> int:
    """Ask the OS for an unused port, then hand the number to the child.

    There is an unavoidable gap between closing this socket and the child
    binding it. Binding in the parent and passing the fd would close that gap
    but would force every backend to accept an inherited descriptor — a much
    worse contract for a shell script. A collision here is rare, and shows up
    as a start failure with the child's own "address in use" in the log.

    Correct only because the server and the child share a network namespace —
    which is why allocation is the runtime's job (runtime-providers.md §6).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LocalRuntime:
    """Every tenant's work as a child of this process, on this box.

    Its files are this box's disk and its history one SQLite file per tenant
    (`UserPaths.history`). It is never offline: the box it would be reaching
    is the one it is running on."""

    name = "local"

    def __init__(self) -> None:
        self._files = LocalFiles()
        self._history = LocalHistory(lambda tenant: paths_for(tenant).history)

    async def start(self) -> None:
        """Nothing to connect to."""

    async def close(self) -> None:
        """Commit and close every tenant's history file."""
        await self._history.close()

    def close_now(self) -> None:
        """`close`, synchronously — for a test harness between tests, where
        the loop that last touched a file may already be gone. Files reopen
        on next use."""
        self._history.close_sync()

    async def ensure(self, tenant: TenantId) -> None:
        """The box is already there."""

    async def release(self, tenant: TenantId) -> None:
        """Nothing to put away."""

    async def exec(self, spec: ExecSpec) -> LocalExecution:
        kwargs: dict[str, Any] = {
            "stdin": _STDIN[spec.stdin],
            "stdout": asyncio.subprocess.PIPE,
            "stderr": _STDERR[spec.stderr],
            "env": {**base_env(spec.base), **spec.env},
            "start_new_session": spec.process_group,
        }
        if spec.cwd is not None:
            kwargs["cwd"] = spec.cwd
        if spec.line_limit is not None:
            kwargs["limit"] = spec.line_limit
        process = await asyncio.create_subprocess_exec(*spec.argv, **kwargs)
        return LocalExecution(process, spec)

    async def expose(self, tenant: TenantId) -> Exposed:
        port = _free_port()
        return Exposed(port=port, dial=f"127.0.0.1:{port}")

    def callback_base(self, tenant: TenantId) -> str:
        return f"http://127.0.0.1:{settings.port}"

    def paths(self, tenant: TenantId) -> UserPaths:
        return paths_for(tenant)

    async def confine(
        self,
        requested: str | None,
        tenant: TenantId,
        *,
        extra_roots: list[str] | None = None,
    ) -> str:
        return await asyncio.to_thread(
            confine, requested, user_id=tenant, extra_roots=extra_roots
        )

    # ------------------------------------------------------------- files

    async def home(self, tenant: TenantId) -> str:
        return base_env("agent").get("HOME") or str(Path.home())

    async def getenv(self, tenant: TenantId, name: str) -> str | None:
        return base_env("agent").get(name)

    async def stat(self, tenant: TenantId, path: str) -> FileStat | None:
        return await self._files.stat(path)

    async def realpath(self, tenant: TenantId, path: str) -> str:
        return await self._files.realpath(path)

    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes:
        return await self._files.read_file(path, offset=offset, length=length)

    async def write_file(
        self, tenant: TenantId, path: str, data: bytes, *, mode: int | None = None
    ) -> None:
        await self._files.write_file(path, data, mode=mode)

    async def append_file(self, tenant: TenantId, path: str, data: bytes) -> None:
        await self._files.append_file(path, data)

    async def list_dir(self, tenant: TenantId, path: str) -> list[DirEntry]:
        return await self._files.list_dir(path)

    async def glob(self, tenant: TenantId, root: str, pattern: str) -> list[str]:
        return await self._files.glob(root, pattern)

    async def make_dirs(self, tenant: TenantId, path: str) -> None:
        await self._files.make_dirs(path)

    async def remove(self, tenant: TenantId, path: str, *, recursive: bool = False) -> bool:
        return await self._files.remove(path, recursive=recursive)

    async def copy(self, tenant: TenantId, src: str, dst: str) -> None:
        await self._files.copy(src, dst)

    async def rename(self, tenant: TenantId, src: str, dst: str) -> None:
        await self._files.rename(src, dst)

    # ----------------------------------------------------------- history

    async def history_append(
        self, tenant: TenantId, session_id: str, rows: Sequence[HistoryRow]
    ) -> None:
        await self._history.append(tenant, session_id, rows)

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
        return await self._history.read(
            tenant, session_id, max_seq=max_seq, limit=limit, offset=offset,
            newest_first=newest_first,
        )

    async def history_count(self, tenant: TenantId, session_id: str) -> int:
        return await self._history.count(tenant, session_id)

    async def history_last(self, tenant: TenantId) -> dict[str, HistoryRow]:
        return await self._history.last(tenant)

    async def history_copy(self, tenant: TenantId, src: str, dst: str, *, max_seq: int) -> int:
        return await self._history.copy(tenant, src, dst, max_seq=max_seq)

    async def history_set_attachments(
        self, tenant: TenantId, session_id: str, seq: int, attachments: list[dict[str, Any]]
    ) -> None:
        await self._history.set_attachments(tenant, session_id, seq, attachments)

    async def history_delete(
        self, tenant: TenantId, session_id: str, *, from_seq: int | None = None
    ) -> None:
        await self._history.delete(tenant, session_id, from_seq=from_seq)

    async def history_sessions(self, tenant: TenantId) -> list[str]:
        return await self._history.sessions(tenant)

    async def history_flush(self, tenant: TenantId) -> None:
        await self._history.flush(tenant)
