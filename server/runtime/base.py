"""The Runtime protocol: where a tenant's work executes (runtime-providers.md).

Octopus assumed one thing about execution everywhere: a child process runs on
this box, in a directory this process can `open()`. This module names that
assumption as an interface so a second implementation has somewhere to exist.
`LocalRuntime` (`local.py`) is the default and is exactly today's behaviour;
other providers live outside this repository and are held to the conformance
suite, which is the contract — this file is its vocabulary.

The protocol is versioned surface: a provider ships on its own release
cadence, so a breaking change here needs a new `PROTOCOL_VERSION`, not a
commit. `runtime-2.0` (runtime-providers.md §12) made every operation one a
network can carry — `confine` became async, a runtime can be offline, and a
tenant's files and session history are reached through the runtime rather
than with `Path` on the server's disk.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from ..workspace import UserPaths

PROTOCOL_VERSION = "runtime-2.0"

# Whose work this is: an account id, or None for the install itself — the
# pre-accounts era, where nothing has an owner yet (multi-tenancy.md §9).
TenantId = str | None

# Where the child's stdin comes from.
#   devnull — EOF at once (a one-shot must not block reading, `codex exec`)
#   pipe    — the caller writes it (the streaming turn's bidirectional stdin)
#   inherit — whatever this process's stdin is. Kept only because two call
#             sites have always spawned that way; under systemd it is
#             /dev/null, and a remote provider may treat it as `devnull`.
StdinMode = Literal["devnull", "pipe", "inherit"]

# Where the child's stderr goes: its own pipe, or merged into stdout (a log
# pump that wants one ordered stream: install.sh, start.sh, `codex login`).
StderrMode = Literal["pipe", "stdout"]

# The environment a child starts from, before `ExecSpec.env` (§4). The runtime
# supplies it from the machine the work runs on; neither carries an `OCTOPUS_*`
# variable from the server's environment.
#   agent   — the shell an agent works in: a model CLI and everything it runs,
#             `bg_run`, `git`, `codex login`. LocalRuntime: the operator's
#             environment minus `OCTOPUS_*` (`child_env.agent_env`).
#   minimal — code the operator did not write (an Application's install.sh /
#             start.sh): PATH, HOME and LANG only.
BaseEnv = Literal["agent", "minimal"]


class RuntimeOffline(Exception):
    """The tenant's runtime cannot be reached or started (runtime-providers.md
    §13). Raised by `ensure` — and by any operation, since a runtime can go
    away between two calls. Nothing was done: a caller surfaces `reason` and
    does not retry on its own, because whether and when the runtime comes back
    is the provider's to say."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


FileKind = Literal["file", "dir", "other"]


@dataclass(frozen=True)
class FileStat:
    """What `stat` reports: symlinks followed, as `os.stat` does. `mode` is
    the permission bits (`st_mode & 0o7777`) — what says whether a script the
    runtime would run is executable."""

    kind: FileKind
    size: int
    mtime: float
    mode: int = 0

    @property
    def executable(self) -> bool:
        return self.kind == "file" and bool(self.mode & 0o111)


@dataclass(frozen=True)
class DirEntry:
    name: str
    kind: FileKind
    size: int
    mtime: float


@dataclass(frozen=True)
class HistoryRow:
    """One row of a session's history (runtime-providers.md §14): what the
    chat view renders, in the order it happened. `seq` is unique within the
    session and assigned by the server; every other field is the server's to
    interpret and the runtime's to keep verbatim. `content` and `tool_input`
    are any JSON value."""

    seq: int
    role: str
    type: str
    content: Any = None
    tool_name: str | None = None
    tool_input: Any = None
    tool_use_id: str | None = None
    is_error: bool | None = None
    session_id_ref: str | None = None
    cost: float | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    git_head: str | None = None
    git_status_clean: bool | None = None
    created_at: str | None = None


@dataclass(frozen=True)
class ExecSpec:
    """One process to start in a tenant's runtime."""

    tenant: TenantId
    argv: Sequence[str]
    # What Octopus adds to the child's environment, laid over the runtime's
    # base (`env` wins). Never the server's own environment: for any provider
    # but LocalRuntime that is the operator's — the install token, the
    # master-key path, every secret the service was started with
    # (runtime-providers.md §4). Octopus's own variables reach a child only
    # here, named by the caller.
    env: Mapping[str, str]
    # Which base `env` is laid over; see `BaseEnv`.
    base: BaseEnv = "agent"
    cwd: str | None = None
    stdin: StdinMode = "devnull"
    stderr: StderrMode = "pipe"
    # Own process group (session leader), so the whole tree the child spawns
    # can be signalled as a unit — and, for a detached task, survives its
    # caller. False only where the child must stay in ours (`git`).
    process_group: bool = True
    # Max bytes in one stdout line before the reader raises (asyncio's
    # `limit`); None keeps asyncio's default.
    line_limit: int | None = None
    # Free-form provider hints; LocalRuntime ignores them.
    hints: Mapping[str, str] = field(default_factory=dict)


class AsyncWriter(Protocol):
    def write(self, data: bytes) -> None: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...
    def is_closing(self) -> bool: ...


class AsyncReader(Protocol):
    """A line-oriented stream: `readline()`/`read()`, and `async for line`."""

    async def readline(self) -> bytes: ...
    async def read(self, n: int = -1) -> bytes: ...
    def __aiter__(self) -> AsyncReader: ...
    async def __anext__(self) -> bytes: ...


@runtime_checkable
class Execution(Protocol):
    """A running process, as a caller may touch it.

    No pid: a pid is meaningless outside the runtime's pid namespace, and every
    use Octopus had for one was "signal this process and its children" —
    `signal(group=True)`. No timeout: callers wrap `wait()`/`communicate()` in
    `asyncio.wait_for`, which is their policy, not the runtime's.
    """

    @property
    def stdin(self) -> AsyncWriter | None:
        """Present when spawned with `stdin="pipe"`."""
        ...

    @property
    def stdout(self) -> AsyncReader | None: ...

    @property
    def stderr(self) -> AsyncReader | None:
        """None when merged into stdout (`stderr="stdout"`)."""
        ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...

    async def communicate(self) -> tuple[bytes, bytes]:
        """Read stdout and stderr to EOF concurrently, then wait — the shape
        that cannot deadlock on a full pipe. stderr is b"" when merged."""
        ...

    def signal(self, sig: int, *, group: bool = True) -> bool:
        """Send `sig` to the process — and, with `group`, its whole process
        group. Best-effort and synchronous: it returns once the signal is on
        its way (a remote provider queues it), swallows the race where the
        process has already exited, and returns True only when a group signal
        was sent."""
        ...


@dataclass(frozen=True)
class Exposed:
    """A port a child in the runtime may bind, and how the server reaches it."""

    port: int  # what the child binds, inside the runtime
    dial: str  # `host:port` the server connects to, from where it runs


class Runtime(Protocol):
    """Where a tenant's work runs. One per account, created on demand.

    `ensure` / `release` are the server's decisions, made from facts it
    already has (runtime-providers.md §3): `ensure` before every `exec`,
    `release` once the tenant has nothing left running. Both idempotent.

    Every operation may raise `RuntimeOffline`. Every path is absolute and
    names a place in the tenant's runtime as the runtime sees it — what
    `paths()`, `confine()` and `home()` hand out.
    """

    name: str

    # The provider's own lifetime, once per server process: `start` before the
    # first call of anything else (a remote provider connects and learns its
    # layout here), `close` after the last.
    async def start(self) -> None: ...
    async def close(self) -> None: ...

    async def ensure(self, tenant: TenantId) -> None: ...
    async def release(self, tenant: TenantId) -> None: ...

    # Execution — one primitive for every shape Octopus spawns.
    async def exec(self, spec: ExecSpec) -> Execution: ...

    # Network, server → runtime: a port for an Application backend (§6).
    async def expose(self, tenant: TenantId) -> Exposed: ...

    # Network, runtime → server: the base URL work inside this tenant's
    # runtime uses to reach this server — MCP tools, the agent API (§7).
    def callback_base(self, tenant: TenantId) -> str: ...

    # Paths — the tenant's directories as the runtime sees them (§8, §9).
    # `paths` is a pure function of the tenant (a layout, not a lookup), so it
    # stays synchronous; `confine` resolves symlinks on the runtime's disk.
    def paths(self, tenant: TenantId) -> UserPaths: ...
    async def confine(
        self,
        requested: str | None,
        tenant: TenantId,
        *,
        extra_roots: list[str] | None = None,
    ) -> str: ...

    # Files (§12) — on the runtime's disk. Errors are the builtin OSError
    # subclasses (`FileNotFoundError`, `NotADirectoryError`,
    # `IsADirectoryError`, `FileExistsError`, `PermissionError`); a relative
    # path is a `ValueError`.
    async def home(self, tenant: TenantId) -> str: ...
    async def getenv(self, tenant: TenantId, name: str) -> str | None: ...
    async def stat(self, tenant: TenantId, path: str) -> FileStat | None: ...
    # `os.path.realpath` on the runtime's disk: symlinks followed, `..`
    # collapsed, and a tail that does not exist yet kept as written — the
    # spelling every containment check compares, because a check made against
    # the server's disk says nothing about the runtime's.
    async def realpath(self, tenant: TenantId, path: str) -> str: ...
    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes: ...
    async def write_file(
        self, tenant: TenantId, path: str, data: bytes, *, mode: int | None = None
    ) -> None: ...
    # Appended, creating the file (and its parents) if absent — a log's shape,
    # which `write_file`'s whole-file replace cannot serve line by line.
    async def append_file(self, tenant: TenantId, path: str, data: bytes) -> None: ...
    async def list_dir(self, tenant: TenantId, path: str) -> list[DirEntry]: ...
    async def glob(self, tenant: TenantId, root: str, pattern: str) -> list[str]: ...
    async def make_dirs(self, tenant: TenantId, path: str) -> None: ...
    async def remove(
        self, tenant: TenantId, path: str, *, recursive: bool = False
    ) -> bool: ...
    async def copy(self, tenant: TenantId, src: str, dst: str) -> None: ...
    async def rename(self, tenant: TenantId, src: str, dst: str) -> None: ...

    # Session history (§14) — the tenant's transcripts, kept in its runtime.
    async def history_append(
        self, tenant: TenantId, session_id: str, rows: Sequence[HistoryRow]
    ) -> None: ...
    async def history_read(
        self,
        tenant: TenantId,
        session_id: str,
        *,
        max_seq: int | None = None,
        limit: int = 0,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[HistoryRow]: ...
    async def history_count(self, tenant: TenantId, session_id: str) -> int: ...
    async def history_last(
        self, tenant: TenantId
    ) -> dict[str, HistoryRow]: ...
    async def history_copy(
        self, tenant: TenantId, src: str, dst: str, *, max_seq: int
    ) -> int: ...
    async def history_set_attachments(
        self,
        tenant: TenantId,
        session_id: str,
        seq: int,
        attachments: list[dict[str, Any]],
    ) -> None: ...
    async def history_delete(
        self, tenant: TenantId, session_id: str, *, from_seq: int | None = None
    ) -> None: ...
    async def history_sessions(self, tenant: TenantId) -> list[str]: ...
    async def history_flush(self, tenant: TenantId) -> None: ...
