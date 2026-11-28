"""Passive mode — a process serving a copy of the data (deploy-pipeline.md §7.2).

The pre-release check runs the new build on a snapshot of the live database,
and bak.endlex.ai runs the previous build on a copy. Both hold `master.key`
and the stored connector tokens it decrypts, and the copy holds enabled
schedules — so a passive process must start nothing that acts on the world.

Each component the lifespan would start is replaced by a recorder, and the
same lifespan is run passive and not: the active run proves each recorder
would have seen its component start, so the passive run's silence means
something.
"""

from __future__ import annotations

from typing import Any

import pytest

import server.main as main
from server.agent_manager import AgentManager
from server.app_backends import BackendSupervisor
from server.config import settings
from server.database import Database
from server.instance import TurnsRefused, instance
from server.main import app
from server.routers.ws import handle_client_message
from server.session_manager import SessionManager, session_manager
from tests.app_lifespan import running

COMPONENTS = (
    "scheduler",
    "notifiers",
    "bg_tasks",
    "app_backend_reaper",
    "research_recovery",
    "tunnel",
    "metrics_sampler",
    "session_reaper",
)


@pytest.fixture
def started(monkeypatch) -> list[str]:
    """Replace everything the lifespan starts with a recorder."""
    seen: list[str] = []

    async def schedule_initialize(self) -> None:
        seen.append("scheduler")

    async def notifiers_load(*_a: Any, **_k: Any) -> None:
        seen.append("notifiers")

    async def bg_start(*_a: Any, **_k: Any) -> None:
        seen.append("bg_tasks")

    def backend_reaper(*_a: Any, **_k: Any) -> None:
        seen.append("app_backend_reaper")

    async def research_recover(*_a: Any, **_k: Any) -> int:
        seen.append("research_recovery")
        return 0

    class Tunnel:
        def __init__(self, port: int) -> None:
            seen.append("tunnel")

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    def sampler(*_a: Any, **_k: Any) -> Any:
        # Recorded when the lifespan calls it, not when the task first runs:
        # a lifespan that exits at once cancels the task before that.
        seen.append("metrics_sampler")
        return _noop_async()

    def session_reaper(*_a: Any, **_k: Any) -> None:
        seen.append("session_reaper")

    monkeypatch.setattr(main.ScheduleRunner, "initialize", schedule_initialize)
    monkeypatch.setattr(main.ScheduleRunner, "shutdown", _noop_async)
    monkeypatch.setattr(main.notifier_manager, "load", notifiers_load)
    monkeypatch.setattr(main.bg_task_manager, "start", bg_start)
    monkeypatch.setattr(main.backend_supervisor, "start_reaper", backend_reaper)
    monkeypatch.setattr(main.research_manager, "recover_interrupted", research_recover)
    monkeypatch.setattr(main, "CloudflareTunnel", Tunnel)
    monkeypatch.setattr(main.metrics_sampler, "run", sampler)
    monkeypatch.setattr(main.session_manager, "start_reaper", session_reaper)
    return seen


async def _noop_async(*_a: Any, **_k: Any) -> None:
    return None


async def test_active_starts_every_component(tmp_path, monkeypatch, started):
    """The control: each recorder fires when the instance is not passive."""
    async with running(tmp_path, monkeypatch, enable_tunnel=True):
        pass
    assert sorted(set(started)) == sorted(COMPONENTS)


async def test_passive_starts_none_of_them(tmp_path, monkeypatch, started):
    async with running(tmp_path, monkeypatch, passive=True, enable_tunnel=True) as client:
        health = await client.get("/health")
    assert started == []
    assert health.status_code == 200
    assert health.json()["passive"] is True


async def test_passive_reports_how_old_its_data_is(tmp_path, monkeypatch, started):
    db = Database(str(tmp_path / "octopus.db"))
    await db.initialize()
    mgr = SessionManager()
    await mgr.initialize(db)
    agent = await db.get_system_agent(user_id=None)
    session = await mgr.create_session(agent["id"], working_dir=str(tmp_path))
    # The copy ends mid-turn — the person's message, no answer — as a copy of
    # a live install can.
    for seq, (role, kind, at) in enumerate([
        ("user", "text", "2026-11-20T09:00:00+00:00"),
        ("system", "result", "2026-11-20T09:01:00+00:00"),
        ("user", "text", "2026-11-20T09:30:00+00:00"),
    ]):
        await db.append_message(
            session_id=session.id, seq=seq, role=role, type=kind, content="x", created_at=at
        )
    await db.close()

    async with running(tmp_path, monkeypatch, passive=True) as client:
        body = (await client.get("/health")).json()
        rows = await app.state.db.load_messages(session.id)
    # The startup sweep wrote an "interrupted" row of its own, just now; "data
    # as of" is still the newest row the copy came with.
    assert rows[-1]["type"] == "error"
    assert body["data_as_of"] == "2026-11-20T09:30:00+00:00"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/agents"),
        ("POST", "/api/sessions"),
        ("PUT", "/api/schedules/x"),
        ("DELETE", "/api/sessions/x"),
        ("POST", "/api/auth/rotate"),
        ("POST", "/mcp/bg/"),
        ("POST", "/apps/x/api/anything"),
    ],
)
async def test_passive_refuses_every_write(tmp_path, monkeypatch, started, method, path):
    async with running(tmp_path, monkeypatch, passive=True) as client:
        resp = await client.request(
            method, path, headers={"Authorization": f"Bearer {settings.auth_token}"}
        )
    assert resp.status_code == 503
    assert "read-only copy" in resp.json()["detail"]


async def test_passive_still_lets_a_person_sign_in_to_look(tmp_path, monkeypatch, started):
    async with running(tmp_path, monkeypatch, passive=True) as client:
        resp = await client.post("/api/auth/login", json={"username": "x", "password": "y"})
        reads = await client.get(
            "/api/sessions", headers={"Authorization": f"Bearer {settings.auth_token}"}
        )
    assert resp.status_code != 503
    assert reads.status_code == 200


async def test_passive_refuses_a_turn_however_it_arrives(tmp_path, monkeypatch, started):
    async with running(tmp_path, monkeypatch, passive=True):
        agent = await AgentManager(app.state.db).create_agent(name="Reader", user_id=None)
        session = await session_manager.create_session(agent["id"], working_dir=str(tmp_path))
        # A person typing.
        frames: list[dict] = []

        async def send(frame: dict) -> None:
            frames.append(frame)

        await handle_client_message(
            session_manager, None,
            {"type": "send_message", "session_id": session.id, "content": "hello"}, send,
        )
        # An injection — a bg result, a delegation reply, a research report.
        with pytest.raises(TurnsRefused):
            await session_manager.start_message(session.id, "[bg-task-result] done")
        # A schedule's fire into a fresh session drives send_message directly.
        with pytest.raises(TurnsRefused):
            async for _ in session_manager.send_message(session.id, "[scheduled] go"):
                pass
    assert frames == [{
        "type": "error", "session_id": session.id,
        "message": "This is a read-only copy of Octopus; nothing runs here.",
    }]


async def test_passive_never_starts_an_application_backend(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    start = app_dir / "start.sh"
    start.write_text("#!/bin/sh\nexit 0\n")
    start.chmod(0o755)
    monkeypatch.setattr(settings, "passive", True)
    sup = BackendSupervisor()

    async def must_not_start(*_a: Any) -> None:
        raise AssertionError("a backend was started on a passive instance")

    monkeypatch.setattr(sup, "_start_locked", must_not_start)
    monkeypatch.setattr(sup, "install", must_not_start)
    st = await sup.ensure_running("app1", str(app_dir))
    assert st.state == "failed"
    assert "read-only copy" in (st.error or "")


def test_passive_is_reported_in_the_browsers_state_frame(monkeypatch):
    monkeypatch.setattr(settings, "passive", True)
    instance.data_as_of = "2026-11-28T09:30:00+00:00"
    state = instance.state()
    assert state["type"] == "server_state"
    assert state["passive"] is True
    assert state["data_as_of"] == "2026-11-28T09:30:00+00:00"
