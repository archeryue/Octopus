"""A runtime that cannot be reached, as each caller a user waits on says it
(runtime-providers.md §13).

`LocalRuntime` is never offline, so these run a provider that is LocalRuntime
until told it is gone: from then on `ensure` and `exec` raise
`RuntimeOffline` with a reason, as a remote provider whose box is unreachable
does. Every case checks the provider's own reason reaches whoever is waiting,
and that nothing pretended the work had happened.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from server.database import Database
from server.runtime import (
    ExecSpec,
    LocalRuntime,
    ManagedRuntime,
    RuntimeOffline,
    set_runtime,
)

REASON = "the box in us-east-2 is not answering"
TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class _Unreachable(LocalRuntime):
    """LocalRuntime, until `gone` is set."""

    name = "unreachable"

    def __init__(self) -> None:
        super().__init__()
        self.gone = False
        self.execs = 0

    async def ensure(self, tenant):
        if self.gone:
            raise RuntimeOffline(REASON)

    async def exec(self, spec: ExecSpec):
        if self.gone:
            raise RuntimeOffline(REASON)
        self.execs += 1
        return await super().exec(spec)


@pytest.fixture
async def provider() -> AsyncIterator[_Unreachable]:
    p = _Unreachable()
    previous = set_runtime(ManagedRuntime(p, release_grace=3600))
    try:
        yield p
    finally:
        await p.close()
        set_runtime(previous)


@pytest.fixture
async def manager(provider):
    from server.session_manager import SessionManager

    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    try:
        yield mgr
    finally:
        await mgr.stop_all_held_processes()
        await db.close()


async def _session(mgr, tmp_path):
    agent = await mgr.db.get_system_agent(user_id=None)
    return await mgr.create_session(agent["id"], "S", str(tmp_path))


# ------------------------------------------------------------------ a turn


async def test_a_turn_on_an_offline_runtime_is_refused_before_anything_is_written(
    manager, provider, tmp_path
):
    session = await _session(manager, tmp_path)
    spawned: list[str] = []

    def factory(*_a, **_k):
        spawned.append("run")
        raise AssertionError("no CLI may be started for a turn that cannot run")

    manager._make_run = factory  # type: ignore[method-assign]
    broadcasts: list[dict] = []

    async def capture(msg):
        broadcasts.append(msg)

    manager.on_broadcast("offline-test", capture)
    provider.gone = True
    events = [e async for e in manager.send_message(session.id, "hello")]

    assert [e["type"] for e in events] == ["error"]
    assert events[0]["code"] == "runtime_offline"
    assert REASON in events[0]["message"]
    assert "seq" not in events[0], "an offline refusal is never persisted"
    assert any(b.get("code") == "runtime_offline" for b in broadcasts)
    assert spawned == []
    # The prompt went nowhere, and the history says so: once the runtime is
    # back, there is no user message for a turn that never ran.
    provider.gone = False
    assert await manager.db.load_messages(session.id) == []
    assert session.status.value == "idle"


async def test_a_runtime_lost_mid_turn_ends_the_turn_with_its_reason(
    manager, provider, tmp_path
):
    from tests.fake_run import FakeRunBase

    session = await _session(manager, tmp_path)

    class GoesAway(FakeRunBase):
        name = "goes-away"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            pass

        def stream(self):
            async def _gen():
                provider.gone = True
                raise RuntimeOffline(REASON)
                yield  # pragma: no cover — makes this an async generator

            return _gen()

        async def stop(self):
            pass

    manager._make_run = lambda *_a, **_k: GoesAway()  # type: ignore[method-assign]
    events = [e async for e in manager.send_message(session.id, "hello")]

    assert events[0]["type"] == "user_message"
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "runtime_offline"
    assert REASON in events[-1]["message"]
    assert "seq" not in events[-1]
    assert session.status.value == "idle"


# --------------------------------------------------------------- REST


async def test_a_route_that_needs_the_runtime_answers_503_with_the_reason(
    provider, tmp_path
):
    from server.main import app
    from server.session_manager import session_manager

    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    try:
        (tmp_path / "notes.txt").write_text("hi")
        session = await _session(session_manager, tmp_path)
        provider.gone = True
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get(
                f"/api/sessions/{session.id}/files/meta",
                params={"path": "notes.txt"},
                headers=HEADERS,
            )
        assert r.status_code == 503
        body = r.json()
        assert body["code"] == "runtime_offline"
        assert REASON in body["detail"]
    finally:
        provider.gone = False
        await session_manager.stop_all_held_processes()
        session_manager.sessions.clear()
        await db.close()


# ---------------------------------------------------------- a one-shot


async def test_a_oneshot_on_an_offline_runtime_says_so(provider):
    from server.harness import (
        Harness,
        HarnessOneshotError,
        OneShotContext,
        RuntimeProfile,
    )
    from tests.test_harness_core import _stream_profile

    def build_oneshot_argv(ctx):
        return ([sys.executable, "-c", "print('{}')"], {})

    profile = RuntimeProfile(**{**_stream_profile().__dict__, "build_oneshot_argv": build_oneshot_argv})
    provider.gone = True
    with pytest.raises(HarnessOneshotError) as ei:
        await Harness(profile).run_oneshot(OneShotContext(prompt="x"))
    assert ei.value.code == "runtime_offline"
    assert REASON in str(ei.value)
    assert provider.execs == 0


async def test_schedule_parsing_names_the_runtime_not_the_ai(provider, monkeypatch):
    from server import schedule_ai
    from server.harness import HarnessOneshotError

    async def offline_run(_ctx):
        raise HarnessOneshotError("runtime_offline", REASON)

    with pytest.raises(schedule_ai.ScheduleParseError) as ei:
        await schedule_ai.parse_schedule_text(
            "every morning check the build", runner=offline_run, user_id=None
        )
    assert "can't be reached" in str(ei.value)
    assert REASON in str(ei.value)


# --------------------------------------------------------------- bg task


async def test_a_bg_task_on_an_offline_runtime_fails_at_once_with_the_reason(
    provider, tmp_path
):
    from server.bg_tasks import BgTaskError, BgTaskManager

    db = Database(":memory:")
    await db.initialize()
    mgr = BgTaskManager()

    async def _noop(_m):
        pass

    mgr.bind(db=db, deliver_cb=_noop, broadcast_cb=_noop)
    await mgr.start()
    try:
        provider.gone = True
        with pytest.raises(BgTaskError) as ei:
            await mgr.start_task(session_id="s1", command="echo hi", working_dir=str(tmp_path))
        assert str(ei.value) == f"the workspace runtime is offline: {REASON}"
        assert await db.list_bg_tasks_for_session("s1") == [], "a task that never ran has no row"
    finally:
        await mgr.shutdown()
        await db.close()


# ------------------------------------------------------ app backend


async def test_an_app_backend_on_an_offline_runtime_is_failed_with_the_reason(
    provider, tmp_path
):
    from server.app_backends import ABSENT, FAILED, BackendSupervisor

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    start = app_dir / "start.sh"
    start.write_text("#!/bin/sh\nexit 0\n")
    start.chmod(0o755)

    sup = BackendSupervisor()
    try:
        provider.gone = True
        st = await sup.ensure_running("app1", str(app_dir))
        assert st.state == FAILED
        assert REASON in (st.error or "")
        assert provider.execs == 0
        # Described while offline, it is not claimed to have a backend it
        # cannot look for; starting it is what says why.
        assert (await sup.describe("app2", str(app_dir), None))["state"] == ABSENT
    finally:
        provider.gone = False
        await sup.shutdown()
