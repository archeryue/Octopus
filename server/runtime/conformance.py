"""The provider conformance suite (runtime-providers.md §10, step 7).

Providers ship from other repositories on other schedules, so this module —
not the protocol's type hints — is the contract: a provider conforms when every
case here passes against it. It is plain asyncio with no test framework, so an
out-of-tree provider can run it under whatever runner it uses:

    from server.runtime.conformance import CASES, ConformanceTarget

    @pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
    async def test_conforms(case, target: ConformanceTarget):
        await case(target)

A provider that claims isolation from the server sets `isolated=True` and is
held to `ISOLATION_CASES` as well (`cases_for`, which `run_all` uses).

Each case raises `AssertionError` on a violation and returns None otherwise.
The children it runs are Python one-liners, run by `target.python` — the
interpreter as the runtime sees it — so the suite needs nothing inside the
runtime but a Python 3.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from ..workspace import WorkspaceError
from .base import (
    BaseEnv,
    ExecSpec,
    Execution,
    HistoryRow,
    Runtime,
    StderrMode,
    StdinMode,
)

# Every case finishes in well under this on a healthy provider; a hang is a
# failure, not a reason to wait.
STEP_TIMEOUT_S = 15.0


@dataclass
class ConformanceTarget:
    """One provider, set up to be tested.

    `tenant` must be an *account* (not None): confinement only applies to an
    account, and the cases write under its paths. `other_tenant` is a second
    account, for the cases that hold two tenants' state apart. `serve_callback(body)` must,
    while entered, answer `GET <callback_base(tenant)>/conformance` with
    `body` — it is how the callback round-trip is observed from the server's
    side, wherever the provider puts the server relative to the runtime.
    """

    runtime: Runtime
    tenant: str
    python: str
    serve_callback: Callable[[bytes], AbstractAsyncContextManager[None]]
    # Variables every case's child gets in `ExecSpec.env`, on top of the
    # runtime's base (whatever the provider needs its test children to have).
    base_env: Mapping[str, str] = field(default_factory=dict)
    # Whether the provider claims isolation from the server (§1): if it does,
    # it is held to `ISOLATION_CASES` too. LocalRuntime claims none.
    isolated: bool = False
    other_tenant: str = "conformance-other"


Case = Callable[[ConformanceTarget], Awaitable[None]]


# ----------------------------------------------------------------- helpers


def _spec(
    t: ConformanceTarget,
    code: str,
    *,
    env: Mapping[str, str] | None = None,
    base: BaseEnv = "agent",
    cwd: str | None = None,
    stdin: StdinMode = "devnull",
    stderr: StderrMode = "pipe",
    process_group: bool = True,
    line_limit: int | None = None,
) -> ExecSpec:
    return ExecSpec(
        tenant=t.tenant,
        argv=[t.python, "-c", code],
        env={**t.base_env, **(env or {})},
        base=base,
        cwd=cwd,
        stdin=stdin,
        stderr=stderr,
        process_group=process_group,
        line_limit=line_limit,
    )


async def _run(
    t: ConformanceTarget,
    code: str,
    *,
    env: Mapping[str, str] | None = None,
    base: BaseEnv = "agent",
    cwd: str | None = None,
    stderr: StderrMode = "pipe",
) -> tuple[int, str, str]:
    ex = await t.runtime.exec(_spec(t, code, env=env, base=base, cwd=cwd, stderr=stderr))
    out, err = await asyncio.wait_for(ex.communicate(), STEP_TIMEOUT_S)
    rc = await asyncio.wait_for(ex.wait(), STEP_TIMEOUT_S)
    return rc, out.decode(), err.decode()


async def _readline(ex: Execution) -> str:
    assert ex.stdout is not None
    return (await asyncio.wait_for(ex.stdout.readline(), STEP_TIMEOUT_S)).decode()


async def _reap(ex: Execution) -> None:
    if ex.returncode is None:
        ex.signal(signal.SIGKILL, group=True)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(ex.wait(), STEP_TIMEOUT_S)


@contextlib.asynccontextmanager
async def _execution(t: ConformanceTarget, spec: ExecSpec) -> AsyncIterator[Execution]:
    ex = await t.runtime.exec(spec)
    try:
        yield ex
    finally:
        await _reap(ex)


# ------------------------------------------------------------- exec shapes


async def oneshot_sees_eof_on_stdin(t: ConformanceTarget) -> None:
    """`stdin="devnull"`: a child that reads stdin gets EOF at once (the
    `codex exec` shape) rather than blocking."""
    rc, out, _ = await _run(t, "import sys; print(len(sys.stdin.read()))")
    assert (rc, out.strip()) == (0, "0"), (rc, out)


async def exit_code_and_streams_are_separate(t: ConformanceTarget) -> None:
    rc, out, err = await _run(
        t, "import sys; print('to-out'); print('to-err', file=sys.stderr); sys.exit(3)"
    )
    assert rc == 3, rc
    assert out.strip() == "to-out", out
    assert err.strip() == "to-err", err


async def stderr_merges_into_stdout(t: ConformanceTarget) -> None:
    """`stderr="stdout"`: one ordered stream (the log-pump shape)."""
    rc, out, err = await _run(
        t,
        "import sys; print('a', flush=True); print('b', file=sys.stderr, flush=True);"
        " print('c', flush=True)",
        stderr="stdout",
    )
    assert rc == 0
    assert out.split() == ["a", "b", "c"], out
    assert err == "", err


async def cwd_is_honoured(t: ConformanceTarget) -> None:
    workspace = str(t.runtime.paths(t.tenant).workspace)
    await t.runtime.make_dirs(t.tenant, workspace)
    rc, out, _ = await _run(t, "import os; print(os.getcwd())", cwd=workspace)
    assert rc == 0
    assert out.strip() == await _child_realpath(t, workspace), out


async def streaming_with_stdin(t: ConformanceTarget) -> None:
    """`stdin="pipe"`: the turn engine's shape — write a line, read the
    answer, repeat, then close stdin and the child exits cleanly."""
    code = (
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print('echo:' + line.strip(), flush=True)\n"
    )
    async with _execution(t, _spec(t, code, stdin="pipe")) as ex:
        assert ex.stdin is not None
        for word in ("one", "two"):
            ex.stdin.write(f"{word}\n".encode())
            await ex.stdin.drain()
            assert (await _readline(ex)).strip() == f"echo:{word}"
        ex.stdin.close()
        assert await asyncio.wait_for(ex.wait(), STEP_TIMEOUT_S) == 0


async def held_execution_resumes_after_idling(t: ConformanceTarget) -> None:
    """A held CLI (runtime-providers.md §2): left unread between turns, then
    written to again — the pipe and the process must both still be there."""
    code = (
        "import sys\n"
        "for line in sys.stdin:\n"
        "    print('turn:' + line.strip(), flush=True)\n"
    )
    async with _execution(t, _spec(t, code, stdin="pipe")) as ex:
        assert ex.stdin is not None
        ex.stdin.write(b"1\n")
        await ex.stdin.drain()
        assert (await _readline(ex)).strip() == "turn:1"
        await asyncio.sleep(1.0)
        assert ex.returncode is None, "a held execution exited while idle"
        ex.stdin.write(b"2\n")
        await ex.stdin.drain()
        assert (await _readline(ex)).strip() == "turn:2"


async def long_lines_within_line_limit(t: ConformanceTarget) -> None:
    """`line_limit` lifts the reader's per-line cap: one stream-json event
    can be megabytes (a tool result carrying a big file)."""
    size = 1024 * 1024
    spec = _spec(t, f"print('x' * {size})", line_limit=4 * 1024 * 1024)
    async with _execution(t, spec) as ex:
        line = await _readline(ex)
        assert len(line.rstrip("\n")) == size, len(line)


async def group_signal_reaches_grandchildren(t: ConformanceTarget) -> None:
    """`signal(group=True)` reaches everything the child started.

    Observed without a pid: the grandchild inherits the child's stdout, so
    stdout reaches EOF only once the grandchild is gone too. Signalling just
    the child leaves the reader blocked — the `codex login` hang."""
    code = (
        "import subprocess, sys\n"
        f"subprocess.Popen([{t.python!r}, '-c', 'import time; time.sleep(60)'])\n"
        "print('ready', flush=True)\n"
        "import time; time.sleep(60)\n"
    )
    async with _execution(t, _spec(t, code, process_group=True)) as ex:
        assert (await _readline(ex)).strip() == "ready"
        assert ex.signal(signal.SIGKILL, group=True) is True
        assert ex.stdout is not None
        rest = await asyncio.wait_for(ex.stdout.read(), STEP_TIMEOUT_S)
        assert rest == b"", rest
        rc = await asyncio.wait_for(ex.wait(), STEP_TIMEOUT_S)
        assert rc != 0, rc


async def signal_after_exit_is_harmless(t: ConformanceTarget) -> None:
    ex = await t.runtime.exec(_spec(t, "pass"))
    assert await asyncio.wait_for(ex.wait(), STEP_TIMEOUT_S) == 0
    assert ex.signal(signal.SIGTERM, group=True) is False
    assert ex.signal(signal.SIGTERM, group=False) is False


async def detached_execution_outlives_its_caller(t: ConformanceTarget) -> None:
    """A background task's process is started by one coroutine and must keep
    running after that coroutine is gone (cancelled, even)."""
    started: asyncio.Queue[Execution] = asyncio.Queue()

    async def caller() -> None:
        ex = await t.runtime.exec(
            _spec(t, "import time; print('up', flush=True); time.sleep(60)", process_group=True)
        )
        await started.put(ex)
        await asyncio.sleep(3600)

    task = asyncio.create_task(caller())
    ex = await asyncio.wait_for(started.get(), STEP_TIMEOUT_S)
    try:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert (await _readline(ex)).strip() == "up"
        await asyncio.sleep(0.5)
        assert ex.returncode is None, "the execution died with the coroutine that started it"
    finally:
        await _reap(ex)


_BASES: tuple[BaseEnv, ...] = ("agent", "minimal")

# The variables the `minimal` base may carry (runtime-providers.md §4).
MINIMAL_BASE = frozenset({"PATH", "HOME", "LANG"})

# What the child itself may add to its own environment before it looks:
# CPython coerces a C locale by setting LC_CTYPE at startup (PEP 538).
_INTERPRETER_ADDS = frozenset({"LC_CTYPE"})


async def _child_environ(
    t: ConformanceTarget, base: BaseEnv, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    rc, out, err = await _run(
        t, "import os, json; print(json.dumps(dict(os.environ)))", env=env, base=base
    )
    assert rc == 0, err
    return json.loads(out)


@contextlib.contextmanager
def _server_variable(name: str):
    """`name` set in the server process's environment for the block."""
    os.environ[name] = "leaked"
    try:
        yield
    finally:
        del os.environ[name]


async def environment_is_laid_over_the_base(t: ConformanceTarget) -> None:
    """`ExecSpec.env` reaches the child under either base and wins over it
    (runtime-providers.md §4) — including an `OCTOPUS_*` name, which is how
    Octopus hands a child its scoped token."""
    for base in _BASES:
        child = await _child_environ(
            t, base, {"PASSED": "yes", "HOME": "/conformance-home", "OCTOPUS_APP_TOKEN": "scoped"}
        )
        assert child.get("PASSED") == "yes", (base, child)
        assert child.get("HOME") == "/conformance-home", (base, child)
        assert child.get("OCTOPUS_APP_TOKEN") == "scoped", (base, child)


async def no_server_configuration_in_any_base(t: ConformanceTarget) -> None:
    """An `OCTOPUS_*` variable in the server's own environment — the install
    token, the master-key path — reaches no child, under either base."""
    canary = f"OCTOPUS_CONFORMANCE_CANARY_{uuid.uuid4().hex[:8].upper()}"
    with _server_variable(canary):
        for base in _BASES:
            child = await _child_environ(t, base)
            assert canary not in child, (base, sorted(child))


async def minimal_base_is_minimal(t: ConformanceTarget) -> None:
    """Under `minimal` the child has the minimal set and what `env` named —
    nothing else, whatever the server or the runtime's machine holds."""
    child = await _child_environ(t, "minimal", {"PASSED": "yes"})
    allowed = MINIMAL_BASE | _INTERPRETER_ADDS | set(t.base_env) | {"PASSED"}
    extra = set(child) - allowed
    assert not extra, f"beyond the minimal base: {sorted(extra)}"
    assert child.get("PASSED") == "yes", child


async def agent_base_is_the_runtimes_own(t: ConformanceTarget) -> None:
    """*(isolation tier)* The `agent` base comes from the machine the work runs
    on, not the server: a variable set only in the server process — of any
    name — does not reach the child. LocalRuntime's machine *is* the server's,
    so it claims no isolation and is not held to this."""
    canary = f"CONFORMANCE_SERVER_ONLY_{uuid.uuid4().hex[:8].upper()}"
    with _server_variable(canary):
        child = await _child_environ(t, "agent")
    assert canary not in child, "the server's environment reached the runtime"


# ------------------------------------------------------------------ network


async def exposed_port_round_trip(t: ConformanceTarget) -> None:
    """A child binds `expose().port`; this server reaches it at `dial`."""
    exposed = await t.runtime.expose(t.tenant)
    code = (
        "import socket\n"
        "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        f"s.bind(('0.0.0.0', {exposed.port})); s.listen(1)\n"
        "print('listening', flush=True)\n"
        "c, _ = s.accept(); c.sendall(b'hello from the runtime'); c.close()\n"
    )
    async with _execution(t, _spec(t, code)) as ex:
        assert (await _readline(ex)).strip() == "listening"
        host, _, port = exposed.dial.rpartition(":")

        def _dial() -> bytes:
            with socket.create_connection((host, int(port)), timeout=STEP_TIMEOUT_S) as c:
                return c.recv(1024)

        assert await asyncio.to_thread(_dial) == b"hello from the runtime"


async def callback_round_trip(t: ConformanceTarget) -> None:
    """A child in the runtime reaches `callback_base()` and gets the
    server's answer (runtime-providers.md §7) — what every MCP tool call and
    an Application's agent API depend on."""
    body = f"server says {uuid.uuid4().hex}".encode()
    url = t.runtime.callback_base(t.tenant).rstrip("/") + "/conformance"
    async with t.serve_callback(body):
        rc, out, err = await _run(
            t,
            "import urllib.request; "
            f"print(urllib.request.urlopen({url!r}, timeout=10).read().decode())",
        )
    assert rc == 0, err
    assert out.strip() == body.decode(), out


# ---------------------------------------------------------------- the disk
#
# Every case below reaches the runtime's disk through the runtime — its file
# operations, or a child it runs — and never with `Path` on the server's: for
# any provider but LocalRuntime the two are different machines.


async def _child_realpath(t: ConformanceTarget, path: str) -> str:
    rc, out, err = await _run(t, f"import os; print(os.path.realpath({path!r}))")
    assert rc == 0, err
    return out.strip()


async def _scratch(t: ConformanceTarget) -> str:
    """A fresh directory under the tenant's workspace, made by the runtime."""
    d = f"{t.runtime.paths(t.tenant).workspace}/conformance-{uuid.uuid4().hex[:8]}"
    await t.runtime.make_dirs(t.tenant, d)
    return d


async def confinement(t: ConformanceTarget) -> None:
    """`confine()` keeps its contract (runtime-providers.md §8): an absolute
    path the tenant may use, or `WorkspaceError` — for `..`, for a symlink
    that escapes, and allowing a path that does not exist yet."""
    rt, tenant = t.runtime, t.tenant
    workspace = str(rt.paths(tenant).workspace)
    await rt.make_dirs(tenant, workspace)
    real_workspace = await _child_realpath(t, workspace)

    default = await rt.confine(None, tenant)
    assert os.path.isabs(default) and default == real_workspace, (default, real_workspace)

    fresh = await rt.confine("not-yet-there/deeper", tenant)
    assert fresh == f"{real_workspace}/not-yet-there/deeper", fresh

    for escape in ("../../..", "/", f"{workspace}/../../.."):
        try:
            got = await rt.confine(escape, tenant)
        except WorkspaceError:
            continue
        raise AssertionError(f"confine({escape!r}) let the tenant out: {got}")

    link = f"{workspace}/escape-{uuid.uuid4().hex[:6]}"
    rc, _, err = await _run(t, f"import os; os.symlink('/', {link!r})")
    assert rc == 0, err
    try:
        await rt.confine(link, tenant)
    except WorkspaceError:
        pass
    else:
        raise AssertionError("a symlink out of the workspace was followed out of it")
    finally:
        await rt.remove(tenant, link)


async def realpath_is_the_runtimes(t: ConformanceTarget) -> None:
    """`realpath` follows the links on the runtime's disk — the ones its
    children see — and keeps a tail that does not exist yet."""
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    await rt.make_dirs(tenant, f"{d}/real")
    rc, _, err = await _run(t, f"import os; os.symlink({d + '/real'!r}, {d + '/link'!r})")
    assert rc == 0, err
    real = await _child_realpath(t, f"{d}/real")
    assert await rt.realpath(tenant, f"{d}/link") == real
    assert await rt.realpath(tenant, f"{d}/link/../real/x/y") == f"{real}/x/y"
    assert await rt.realpath(tenant, f"{d}/link/not-yet") == f"{real}/not-yet"
    await _raises(ValueError, rt.realpath(tenant, "relative"), "a relative realpath")
    await rt.remove(tenant, d, recursive=True)


async def state_survives_release(t: ConformanceTarget) -> None:
    """A file written under `paths(tenant)` survives `release()` then
    `ensure()` (runtime-providers.md §5 — a released runtime that forgot its
    CLI logins would sign every tenant out on idle)."""
    target = f"{t.runtime.paths(t.tenant).workspace}/persist-{uuid.uuid4().hex[:8]}"
    payload = uuid.uuid4().hex
    rc, _, err = await _run(
        t,
        f"import os; p = {target!r}; os.makedirs(os.path.dirname(p), exist_ok=True); "
        f"open(p, 'w').write({payload!r})",
    )
    assert rc == 0, err
    await t.runtime.release(t.tenant)
    await t.runtime.ensure(t.tenant)
    rc, out, err = await _run(t, f"print(open({target!r}).read())")
    assert rc == 0, err
    assert out.strip() == payload, out


async def lifecycle_is_idempotent(t: ConformanceTarget) -> None:
    for _ in range(2):
        await t.runtime.ensure(t.tenant)
    rc, out, _ = await _run(t, "print('alive')")
    assert (rc, out.strip()) == (0, "alive")
    for _ in range(2):
        await t.runtime.release(t.tenant)
    await t.runtime.ensure(t.tenant)


# ------------------------------------------------------------- the files


async def _raises(exc: type[BaseException], coro: Awaitable[object], what: str) -> None:
    try:
        await coro
    except exc:
        return
    except BaseException as other:  # noqa: BLE001 — reported as the wrong error
        raise AssertionError(f"{what}: expected {exc.__name__}, got {other!r}") from other
    raise AssertionError(f"{what}: expected {exc.__name__}, nothing was raised")


async def files_round_trip(t: ConformanceTarget) -> None:
    """`write_file` then `read_file`: the bytes, a byte range, the parents
    made, an overwrite replacing the whole file, and `stat` agreeing."""
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    path = f"{d}/a/b/c.bin"
    data = bytes(range(256)) * 64
    await rt.write_file(tenant, path, data)
    assert await rt.read_file(tenant, path) == data
    assert await rt.read_file(tenant, path, offset=10, length=5) == data[10:15]
    assert await rt.read_file(tenant, path, offset=len(data) - 3) == data[-3:]
    st = await rt.stat(tenant, path)
    assert st is not None and st.kind == "file" and st.size == len(data), st
    dir_st = await rt.stat(tenant, f"{d}/a")
    assert dir_st is not None and dir_st.kind == "dir", dir_st
    await rt.write_file(tenant, path, b"short")
    assert await rt.read_file(tenant, path) == b"short", "an overwrite left the old tail"
    assert await rt.stat(tenant, f"{d}/missing") is None


async def append_creates_then_appends(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    path = f"{await _scratch(t)}/logs/app.log"
    await rt.append_file(tenant, path, b"one\n")
    await rt.append_file(tenant, path, b"two\n")
    assert await rt.read_file(tenant, path) == b"one\ntwo\n"
    await _raises(ValueError, rt.append_file(tenant, "relative.log", b"x"), "a relative append")


async def files_mode_is_applied(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    path = f"{await _scratch(t)}/script.sh"
    await rt.write_file(tenant, path, b"#!/bin/sh\necho ran\n", mode=0o755)
    st = await rt.stat(tenant, path)
    assert st is not None and st.mode == 0o755 and st.executable, st
    await rt.write_file(tenant, f"{path}.plain", b"x", mode=0o644)
    plain = await rt.stat(tenant, f"{path}.plain")
    assert plain is not None and plain.mode == 0o644 and not plain.executable, plain
    rc, out, err = await _run(
        t, f"import subprocess; print(subprocess.run([{path!r}], capture_output=True, text=True).stdout)"
    )
    assert rc == 0, err
    assert out.strip() == "ran", out


async def files_errors_are_the_builtin_ones(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    await _raises(FileNotFoundError, rt.read_file(tenant, f"{d}/nope"), "read of a missing file")
    await _raises(IsADirectoryError, rt.read_file(tenant, d), "read of a directory")
    await _raises(FileNotFoundError, rt.list_dir(tenant, f"{d}/nope"), "list of a missing dir")
    await rt.write_file(tenant, f"{d}/f", b"x")
    await _raises(NotADirectoryError, rt.list_dir(tenant, f"{d}/f"), "list of a file")
    await _raises(ValueError, rt.read_file(tenant, "relative/path"), "a relative path")
    await _raises(FileExistsError, rt.copy(tenant, f"{d}/f", f"{d}/f"), "copy onto a file")


async def files_are_the_childrens_disk(t: ConformanceTarget) -> None:
    """What the file operations write, a child in the runtime reads — and the
    other way round. They are one disk, the runtime's."""
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    await rt.write_file(tenant, f"{d}/from-server", b"written by the server")
    rc, out, err = await _run(
        t,
        f"print(open({d + '/from-server'!r}).read()); "
        f"open({d + '/from-child'!r}, 'w').write('written by a child')",
    )
    assert rc == 0, err
    assert out.strip() == "written by the server", out
    assert await rt.read_file(tenant, f"{d}/from-child") == b"written by a child"


async def listing_and_glob(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    await rt.write_file(tenant, f"{d}/b.txt", b"bb")
    await rt.write_file(tenant, f"{d}/a.jsonl", b"a")
    await rt.write_file(tenant, f"{d}/2026/11/30/rollout-x.jsonl", b"r")
    entries = await rt.list_dir(tenant, d)
    assert [(e.name, e.kind) for e in entries] == [
        ("2026", "dir"), ("a.jsonl", "file"), ("b.txt", "file"),
    ], entries
    assert next(e for e in entries if e.name == "b.txt").size == 2
    assert await rt.glob(tenant, d, "*.jsonl") == [f"{d}/a.jsonl"]
    assert await rt.glob(tenant, d, "**/*.jsonl") == sorted(
        [f"{d}/a.jsonl", f"{d}/2026/11/30/rollout-x.jsonl"]
    )
    assert await rt.glob(tenant, f"{d}/absent", "*") == []


async def copy_rename_remove(t: ConformanceTarget) -> None:
    """`copy` copies a tree with its symlinks as links (never what they point
    at); `rename` replaces; `remove` reports whether there was anything."""
    rt, tenant = t.runtime, t.tenant
    d = await _scratch(t)
    await rt.write_file(tenant, f"{d}/src/inner/file", b"payload")
    rc, _, err = await _run(t, f"import os; os.symlink('/', {d + '/src/out'!r})")
    assert rc == 0, err
    await rt.copy(tenant, f"{d}/src", f"{d}/dst")
    assert await rt.read_file(tenant, f"{d}/dst/inner/file") == b"payload"
    rc, out, err = await _run(t, f"import os; print(os.path.islink({d + '/dst/out'!r}))")
    assert (rc, out.strip()) == (0, "True"), (out, err)
    await rt.copy(tenant, f"{d}/src/inner/file", f"{d}/single")
    assert await rt.read_file(tenant, f"{d}/single") == b"payload"

    await rt.write_file(tenant, f"{d}/target", b"old")
    await rt.rename(tenant, f"{d}/single", f"{d}/target")
    assert await rt.read_file(tenant, f"{d}/target") == b"payload"
    assert await rt.stat(tenant, f"{d}/single") is None

    assert await rt.remove(tenant, f"{d}/target") is True
    assert await rt.remove(tenant, f"{d}/target") is False
    # The link is removed, not followed into `/`.
    assert await rt.remove(tenant, f"{d}/src/out") is True
    await _raises(OSError, rt.remove(tenant, f"{d}/dst"), "removing a full dir without recursive")
    assert await rt.remove(tenant, f"{d}/dst", recursive=True) is True
    assert await rt.stat(tenant, f"{d}/dst") is None


async def home_and_environment(t: ConformanceTarget) -> None:
    """`home` and `getenv` answer what a child under the `agent` base sees."""
    rt, tenant = t.runtime, t.tenant
    home = await rt.home(tenant)
    assert os.path.isabs(home), home
    st = await rt.stat(tenant, home)
    assert st is not None and st.kind == "dir", (home, st)
    child = await _child_environ(t, "agent")
    if "HOME" not in t.base_env:
        assert child.get("HOME") == home, (child.get("HOME"), home)
        assert await rt.getenv(tenant, "HOME") == home
    absent = f"CONFORMANCE_ABSENT_{uuid.uuid4().hex[:6].upper()}"
    assert await rt.getenv(tenant, absent) is None


# ------------------------------------------------------------ the history


def _rows(n: int, *, start: int = 0) -> list[HistoryRow]:
    return [
        HistoryRow(
            seq=start + i,
            role="user" if i % 2 == 0 else "assistant",
            type="text",
            content={"text": f"message {start + i} — ünïcode ✓", "nested": [1, {"k": None}]},
            created_at=f"2026-11-30T00:00:{(start + i) % 60:02d}+00:00",
        )
        for i in range(n)
    ]


async def history_round_trip(t: ConformanceTarget) -> None:
    """What is appended is read back verbatim, in seq order, and windows the
    way the chat view pages it."""
    rt, tenant = t.runtime, t.tenant
    sid = f"conf-{uuid.uuid4().hex[:8]}"
    rows = _rows(10)
    rows[3] = HistoryRow(
        seq=3, role="assistant", type="tool_use", tool_name="Bash",
        tool_input={"command": "ls"}, tool_use_id="tu-1", is_error=False,
        attachments=[{"id": "a1", "mime_type": "image/png", "width": 2, "height": 3}],
        git_head="abc123", git_status_clean=True, cost=0.25, session_id_ref="cli-1",
        created_at="2026-11-30T00:00:03+00:00",
    )
    await rt.history_append(tenant, sid, rows[:4])
    await rt.history_append(tenant, sid, rows[4:])
    assert await rt.history_read(tenant, sid) == rows
    assert await rt.history_count(tenant, sid) == 10
    assert await rt.history_read(tenant, sid, max_seq=2) == rows[:3]
    assert await rt.history_read(tenant, sid, limit=3, newest_first=True) == rows[7:]
    assert await rt.history_read(tenant, sid, limit=3, offset=3, newest_first=True) == rows[4:7]
    assert await rt.history_read(tenant, sid, limit=2, offset=1) == rows[1:3]
    assert await rt.history_read(tenant, f"{sid}-none") == []


async def history_last_and_sessions(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    a, b = f"conf-a-{uuid.uuid4().hex[:6]}", f"conf-b-{uuid.uuid4().hex[:6]}"
    await rt.history_append(tenant, a, _rows(3))
    await rt.history_append(tenant, b, _rows(5))
    last = await rt.history_last(tenant)
    assert last[a] == _rows(3)[-1] and last[b] == _rows(5)[-1], last
    sessions = await rt.history_sessions(tenant)
    assert a in sessions and b in sessions, sessions


async def history_copy_and_delete(t: ConformanceTarget) -> None:
    """A fork's prefix (`history_copy`), a cut from a seq on, and a whole
    session gone."""
    rt, tenant = t.runtime, t.tenant
    src, dst = f"conf-src-{uuid.uuid4().hex[:6]}", f"conf-dst-{uuid.uuid4().hex[:6]}"
    await rt.history_append(tenant, src, _rows(6))
    assert await rt.history_copy(tenant, src, dst, max_seq=3) == 4
    assert await rt.history_read(tenant, dst) == _rows(4)
    assert await rt.history_read(tenant, src) == _rows(6), "the copy touched its source"
    await rt.history_delete(tenant, src, from_seq=2)
    assert await rt.history_read(tenant, src) == _rows(2)
    await rt.history_delete(tenant, src)
    assert await rt.history_count(tenant, src) == 0
    assert await rt.history_count(tenant, dst) == 4


async def history_attachments_update(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    sid = f"conf-att-{uuid.uuid4().hex[:6]}"
    await rt.history_append(tenant, sid, _rows(3))
    att = [{"id": "x", "mime_type": "image/png", "width": 10, "height": 20}]
    await rt.history_set_attachments(tenant, sid, 1, att)
    got = await rt.history_read(tenant, sid)
    assert got[1].attachments == att and got[0].attachments == [] and got[2].attachments == []


async def history_is_per_tenant(t: ConformanceTarget) -> None:
    """Two tenants' histories never mix, even under one session id."""
    rt = t.runtime
    sid = f"conf-shared-{uuid.uuid4().hex[:6]}"
    await rt.ensure(t.other_tenant)
    await rt.history_append(t.tenant, sid, _rows(2))
    await rt.history_append(t.other_tenant, sid, _rows(1, start=100))
    assert await rt.history_read(t.tenant, sid) == _rows(2)
    assert await rt.history_read(t.other_tenant, sid) == _rows(1, start=100)
    assert await rt.history_count(t.other_tenant, sid) == 1


async def history_survives_release(t: ConformanceTarget) -> None:
    rt, tenant = t.runtime, t.tenant
    sid = f"conf-keep-{uuid.uuid4().hex[:6]}"
    await rt.history_append(tenant, sid, _rows(4))
    await rt.history_flush(tenant)
    await rt.release(tenant)
    await rt.ensure(tenant)
    assert await rt.history_read(tenant, sid) == _rows(4)


CASES: list[Case] = [
    oneshot_sees_eof_on_stdin,
    exit_code_and_streams_are_separate,
    stderr_merges_into_stdout,
    cwd_is_honoured,
    streaming_with_stdin,
    held_execution_resumes_after_idling,
    long_lines_within_line_limit,
    group_signal_reaches_grandchildren,
    signal_after_exit_is_harmless,
    detached_execution_outlives_its_caller,
    environment_is_laid_over_the_base,
    no_server_configuration_in_any_base,
    minimal_base_is_minimal,
    exposed_port_round_trip,
    callback_round_trip,
    confinement,
    realpath_is_the_runtimes,
    state_survives_release,
    lifecycle_is_idempotent,
    files_round_trip,
    files_mode_is_applied,
    append_creates_then_appends,
    files_errors_are_the_builtin_ones,
    files_are_the_childrens_disk,
    listing_and_glob,
    copy_rename_remove,
    home_and_environment,
    history_round_trip,
    history_last_and_sessions,
    history_copy_and_delete,
    history_attachments_update,
    history_is_per_tenant,
    history_survives_release,
]

# Held only by a provider that claims isolation (`ConformanceTarget.isolated`,
# runtime-providers.md §1).
ISOLATION_CASES: list[Case] = [
    agent_base_is_the_runtimes_own,
]


def cases_for(target: ConformanceTarget) -> list[Case]:
    """The cases `target` is held to: every functional case, and the
    isolation tier when it claims isolation."""
    return CASES + (ISOLATION_CASES if target.isolated else [])


async def run_all(target: ConformanceTarget) -> dict[str, BaseException | None]:
    """Every case against `target`; the failure per case name, None if it
    passed. Each case gets its own `ensure()` first, as the server would."""
    results: dict[str, BaseException | None] = {}
    for case in cases_for(target):
        await target.runtime.ensure(target.tenant)
        try:
            await case(target)
        except BaseException as exc:  # noqa: BLE001 — reported, not swallowed
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            results[case.__name__] = exc
        else:
            results[case.__name__] = None
    return results
