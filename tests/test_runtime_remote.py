"""The runtime-2.0 wire protocol, end to end (runtime-providers.md §15).

`octopus runtime serve` — the reference server, wrapping a LocalRuntime — runs
as a separate process, and `RemoteRuntime` is held to the *whole* conformance
suite through it. A case that passes against LocalRuntime and fails here is a
protocol bug: the network is the only thing between the two.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from server.runtime import ExecSpec, ManagedRuntime, RuntimeOffline
from server.runtime.conformance import CASES, ConformanceTarget
from server.runtime.remote import RemoteRuntime
from server.workspace import WorkspaceError

ROOT = Path(__file__).resolve().parent.parent
TENANT = "conformance-tenant"
TOKEN = "runtime-test-token"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Served:
    def __init__(self, url: str, callback_port: int, state: Path, proc: subprocess.Popen) -> None:
        self.url = url
        self.callback_port = callback_port
        self.state = state
        self.proc = proc


@pytest.fixture(scope="module")
def served(tmp_path_factory) -> _Served:
    """One reference server for the module: a process of its own, with its
    own state directory and none of this process's `OCTOPUS_*`."""
    state = tmp_path_factory.mktemp("runtime-server")
    port, callback_port = _free_port(), _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("OCTOPUS_")}
    env.update(
        OCTOPUS_DATA_DIR=str(state),
        OCTOPUS_AGENTS_DIR=str(state / "agents"),
        # The far side's own idea of where the Octopus server is: the
        # callback base it hands out, which `serve_callback` answers on.
        OCTOPUS_PORT=str(callback_port),
        OCTOPUS_RUNTIME_TOKEN=TOKEN,
        OCTOPUS_AUTH_TOKEN="unused-by-a-runtime-server",
        PYTHONPATH=os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH")) if p),
    )
    log = (state / "server.log").open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "server.cli", "runtime", "serve", "--port", str(port)],
        cwd=state, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{url}/v1/info", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200:
                break
        except httpx.TransportError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            raise AssertionError((state / "server.log").read_text())
        time.sleep(0.1)
    try:
        yield _Served(url, callback_port, state, proc)
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def _callback_server(port: int):
    @contextlib.asynccontextmanager
    async def serve(body: bytes) -> AsyncIterator[None]:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request = await reader.readline()
            while (await reader.readline()) not in (b"\r\n", b""):
                pass
            ok = b" /conformance " in request
            payload = body if ok else b""
            writer.write(
                b"HTTP/1.1 " + (b"200 OK" if ok else b"404 Not Found")
                + b"\r\nContent-Length: " + str(len(payload)).encode()
                + b"\r\nConnection: close\r\n\r\n" + payload
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", port)
        try:
            yield
        finally:
            server.close()
            await server.wait_closed()

    return serve


@pytest.fixture(params=["bare", "managed"])
async def target(request, served):
    remote = RemoteRuntime(served.url, TOKEN)
    runtime = remote if request.param == "bare" else ManagedRuntime(remote)
    await runtime.start()
    try:
        yield ConformanceTarget(
            runtime=runtime,
            tenant=TENANT,
            python=sys.executable,
            serve_callback=_callback_server(served.callback_port),
        )
    finally:
        await remote.close()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
async def test_remote_runtime_conforms(case, target):
    await target.runtime.ensure(target.tenant)
    await case(target)


# ------------------------------------------------- what the wire adds


async def _remote(served) -> RemoteRuntime:
    rt = RemoteRuntime(served.url, TOKEN)
    await rt.start()
    return rt


async def test_the_layout_comes_from_the_server(served):
    rt = await _remote(served)
    try:
        assert str(rt.paths(TENANT).workspace) == str(
            served.state / "users" / TENANT / "workspace"
        )
        assert rt.callback_base(TENANT) == f"http://127.0.0.1:{served.callback_port}"
        with pytest.raises(ValueError):
            rt.paths("../escape")
    finally:
        await rt.close()


async def test_a_wrong_token_is_offline_not_a_crash(served):
    rt = RemoteRuntime(served.url, "not-the-token")
    with pytest.raises(RuntimeOffline, match="refused"):
        await rt.start()
    await rt.close()


async def test_an_unreachable_runtime_is_offline(served):
    rt = RemoteRuntime(f"http://127.0.0.1:{_free_port()}", TOKEN)
    with pytest.raises(RuntimeOffline, match="unreachable"):
        await rt.start()
    await rt.close()


async def test_a_server_speaking_another_version_is_refused(served, monkeypatch):
    from server.runtime import wire

    monkeypatch.setattr(wire, "PROTOCOL_VERSION", "runtime-9.0")
    rt = RemoteRuntime(served.url, TOKEN)
    with pytest.raises(RuntimeError, match="speaks 'runtime-2.0'"):
        await rt.start()
    await rt.close()


async def test_a_runtime_whose_layout_lacks_a_path_is_refused(served, monkeypatch):
    """A runtime built before a layout field existed (`antigravity_home`,
    say) is refused when it connects, naming the field — not left to fail
    at the first file op that needs it."""
    import json

    real = RemoteRuntime._request

    async def older(self, method, path, **kw):
        answer = await real(self, method, path, **kw)
        if path == "/v1/info":
            info = json.loads(answer)
            for part in info["paths"].values():
                part.pop("antigravity_home")
            return json.dumps(info).encode()
        return answer

    # The reference server is a process of its own, so the older layout is
    # made on this side of the wire.
    monkeypatch.setattr(RemoteRuntime, "_request", older)
    rt = RemoteRuntime(served.url, TOKEN)
    with pytest.raises(RuntimeError, match="lays out no antigravity_home"):
        await rt.start()
    await rt.close()


async def test_a_tenant_id_cannot_name_a_path(served):
    rt = await _remote(served)
    try:
        with pytest.raises(ValueError):
            await rt.make_dirs("../../etc", "/tmp/x")
    finally:
        await rt.close()


async def test_confinement_refusals_cross_as_workspace_errors(served):
    rt = await _remote(served)
    try:
        await rt.make_dirs(TENANT, str(rt.paths(TENANT).workspace))
        with pytest.raises(WorkspaceError):
            await rt.confine("/", TENANT)
    finally:
        await rt.close()


async def test_history_appends_are_written_behind_and_read_back_in_order(served):
    from server.runtime import HistoryRow

    rt = await _remote(served)
    sid = f"s-{uuid.uuid4().hex[:6]}"
    try:
        for seq in range(5):
            await rt.history_append(TENANT, sid, [HistoryRow(seq=seq, role="user", type="text", content=str(seq))])
        # Not yet sent (under the batch size), yet a read sees them all.
        assert rt._history.rows.get(TENANT)
        rows = await rt.history_read(TENANT, sid)
        assert [r.content for r in rows] == ["0", "1", "2", "3", "4"]
        assert not rt._history.rows.get(TENANT)
        # And a timer flush happens without a reader.
        await rt.history_append(TENANT, sid, [HistoryRow(seq=5, role="user", type="text")])
        await asyncio.sleep(1.0)
        assert not rt._history.rows.get(TENANT)
    finally:
        await rt.close()


async def test_history_appends_survive_the_runtime_going_away(served):
    """A flush that fails keeps its rows: the next call raises, nothing is
    dropped, and once the runtime is back they arrive."""
    from server.runtime import HistoryRow

    rt = await _remote(served)
    sid = f"s-{uuid.uuid4().hex[:6]}"
    real = rt.url
    try:
        await rt.history_append(TENANT, sid, [HistoryRow(seq=0, role="user", type="text", content="kept")])
        rt._history.timer.pop(TENANT).cancel()
        await rt._http.aclose()
        rt._http = None
        rt.url = f"http://127.0.0.1:{_free_port()}"
        with pytest.raises(RuntimeOffline):
            await rt.history_count(TENANT, sid)
        assert rt._history.rows[TENANT]
        await rt._http.aclose()
        rt._http = None
        rt.url = real
        assert await rt.history_count(TENANT, sid) == 1
    finally:
        await rt.close()


async def test_a_reader_that_stops_reading_stops_the_child(served):
    """Backpressure end to end: output nobody reads is not buffered without
    bound — the child blocks, as on a full pipe, and resumes when read."""
    rt = await _remote(served)
    try:
        code = "import sys\nfor i in range(200000): sys.stdout.write('x' * 99 + '\\n')\nprint('done')"
        ex = await rt.exec(ExecSpec(tenant=TENANT, argv=[sys.executable, "-c", code], env={}))
        await asyncio.sleep(2.0)
        assert ex.returncode is None, "20 MB went somewhere without being read"
        assert len(ex.stdout._buf) < 8 * 1024 * 1024
        out, _ = await asyncio.wait_for(ex.communicate(), 60)
        assert out.endswith(b"done\n")
        assert await ex.wait() == 0
    finally:
        await rt.close()


async def test_a_dropped_output_stream_is_reattached_without_loss(served):
    rt = await _remote(served)
    try:
        code = (
            "import time\n"
            "for i in range(6):\n"
            "    print(i, flush=True); time.sleep(0.3)\n"
        )
        ex = await rt.exec(ExecSpec(tenant=TENANT, argv=[sys.executable, "-c", code], env={}))
        assert (await ex.stdout.readline()).strip() == b"0"
        # Drop the connection the stream is on.
        await rt._http.aclose()
        rt._http = None
        out, _ = await asyncio.wait_for(ex.communicate(), 30)
        assert out.split() == [b"1", b"2", b"3", b"4", b"5"]
        assert await ex.wait() == 0
    finally:
        await rt.close()


async def test_the_provider_is_selected_by_name(served, monkeypatch):
    from server.config import settings
    from server.runtime import load_provider

    monkeypatch.setattr(settings, "runtime_url", served.url)
    monkeypatch.setattr(settings, "runtime_token", TOKEN)
    provider = load_provider("remote")
    assert isinstance(provider, RemoteRuntime)
    await provider.start()
    try:
        assert await provider.home(TENANT)
    finally:
        await provider.close()
