"""Draining for a release (deploy-pipeline.md §7.3).

EndlexAPI drains the live install, waits for `active` to reach 0, then
replaces the process. Four things have to hold for that to be safe:

* only the deploy token reaches `/api/admin/*`;
* `active` counts everything in flight, so 0 really means "nothing would be
  cut off";
* a drain refuses new work and lets the work in flight finish — refusing a
  continuation (a bg result, a delegation reply) would drop it, not finish it;
* a schedule that comes due meanwhile is owed, not lost — including a one-time
  schedule, which an ordinary restart deletes as missed.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.agent_manager import AgentManager
from server.app_agent import AppAgentError, app_agent_manager
from server.bg_tasks import bg_task_manager
from server.config import settings
from server.database import Database
from server.delegations import delegation_manager
from server.instance import instance
from server.main import app
from server.research import research_manager
from server.routers.ws import handle_client_message
from server.scheduler import ScheduleRunner
from server.session_manager import SessionManager, session_manager
from tests.app_lifespan import running

TOKEN = "deploy-7f3a9c"


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "deploy-token"
    path.write_text(TOKEN + "\n")
    monkeypatch.setattr(settings, "deploy_token_file", str(path))
    return path


def _auth(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _session(tmp_path) -> Any:
    agent = await AgentManager(app.state.db).create_agent(
        name=f"Worker {uuid.uuid4().hex[:6]}", user_id=None
    )
    return await session_manager.create_session(agent["id"], working_dir=str(tmp_path))


# ------------------------------------------------------------------ the token


async def test_no_token_configured_means_nobody_can_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "deploy_token_file", "")
    async with running(tmp_path, monkeypatch) as client:
        resp = await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
    assert resp.status_code == 503
    assert instance.draining is False


async def test_a_configured_but_missing_file_is_the_same(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "deploy_token_file", str(tmp_path / "absent"))
    async with running(tmp_path, monkeypatch) as client:
        resp = await client.get("/api/admin/activity", headers=_auth())
    assert resp.status_code == 503


@pytest.mark.parametrize(
    "headers",
    [{}, _auth("wrong"), {"Authorization": f"Bearer {settings.auth_token}"}],
    ids=["none", "wrong", "the install token"],
)
async def test_only_the_deploy_token_is_admitted(tmp_path, monkeypatch, token_file, headers):
    async with running(tmp_path, monkeypatch) as client:
        drain = await client.post("/api/admin/drain", json={"on": True}, headers=headers)
        activity = await client.get("/api/admin/activity", headers=headers)
    assert drain.status_code == 401
    assert activity.status_code == 401
    assert instance.draining is False


async def test_a_replaced_token_file_takes_effect_without_a_restart(
    tmp_path, monkeypatch, token_file
):
    async with running(tmp_path, monkeypatch) as client:
        assert (await client.get("/api/admin/activity", headers=_auth())).status_code == 200
        token_file.write_text("rotated-token")
        assert (await client.get("/api/admin/activity", headers=_auth())).status_code == 401
        resp = await client.get("/api/admin/activity", headers=_auth("rotated-token"))
    assert resp.status_code == 200


# --------------------------------------------------------------- the activity


async def test_an_idle_install_reports_nothing_active(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        body = (await client.get("/api/admin/activity", headers=_auth())).json()
    assert body["active"] == 0
    assert body["draining"] is False
    assert body == {**body, "turns": [], "bg_tasks": [], "research": [], "delegations": []}


async def test_active_counts_everything_in_flight(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        queued = await _session(tmp_path)
        direct = await _session(tmp_path)
        # A turn driven by start_message: it holds `_active_task`.
        never = asyncio.get_running_loop().create_future()
        queued._active_task = asyncio.ensure_future(never)
        queued._turn_started_monotonic = 0.0
        # A schedule's fire into a fresh session drives send_message directly.
        direct._turn_running = True
        monkeypatch.setattr(bg_task_manager, "in_flight", lambda: [{"id": "bg1"}])
        monkeypatch.setattr(research_manager, "in_flight", lambda: [{"id": "r1"}])
        monkeypatch.setattr(
            delegation_manager, "in_flight", lambda: [{"delegation_id": "d1"}, {"delegation_id": "d2"}]
        )
        try:
            body = (await client.get("/api/admin/activity", headers=_auth())).json()
        finally:
            queued._active_task.cancel()
            direct._turn_running = False
    assert {t["session_id"] for t in body["turns"]} == {queued.id, direct.id}
    assert body["active"] == 2 + 1 + 1 + 2


async def test_schedules_due_soon_are_listed_but_not_counted(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        db = app.state.db
        agent = await db.get_system_agent(user_id=None)
        await db.save_schedule(
            schedule_id="soon", agent_id=agent["id"], name="soon", prompt="p",
            interval_seconds=300, created_at=datetime.now(UTC).isoformat(),
        )
        runner = app.state.schedule_runner
        runner._add_job((await db.load_schedules(user_id=None))[0])
        body = (await client.get("/api/admin/activity", headers=_auth())).json()
    assert [d["schedule_id"] for d in body["schedules_due"]] == ["soon"]
    assert body["active"] == 0


# ---------------------------------------------------------------- the drain


async def test_drain_is_idempotent_and_reported(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        first = await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        again = await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        health = (await client.get("/health")).json()
        off = await client.post("/api/admin/drain", json={"on": False}, headers=_auth())
    assert first.status_code == 200 and first.json()["draining"] is True
    assert again.json()["since"] == first.json()["since"]
    assert health["draining"] is True
    assert off.json() == {"draining": False, "since": None}


async def test_every_signed_in_browser_is_told(tmp_path, monkeypatch, token_file):
    """`server_state` names no session, so owner routing would deliver it to
    nobody once accounts exist; it goes to every subscriber."""
    async with running(tmp_path, monkeypatch) as client:
        frames: dict[str, list[dict]] = {"vera": [], "archer": [], "internal": []}
        for key, user in (("vera", "u-vera"), ("archer", "u-archer"), ("internal", None)):
            async def cb(msg: dict, key: str = key) -> None:
                frames[key].append(msg)

            session_manager.on_broadcast(f"test-{key}", cb, user)
        try:
            await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        finally:
            for key in frames:
                session_manager.remove_broadcast(f"test-{key}")
    for key, got in frames.items():
        assert [f["draining"] for f in got if f["type"] == "server_state"] == [True], key


async def test_a_drain_refuses_new_work_and_lets_the_work_in_flight_finish(
    tmp_path, monkeypatch, token_file
):
    started: list[str] = []

    async def drive(session_id: str, queued: Any) -> None:
        started.append(queued.prompt)

    async with running(tmp_path, monkeypatch) as client:
        session = await _session(tmp_path)
        monkeypatch.setattr(session_manager, "_drive_messages", drive)
        await client.post("/api/admin/drain", json={"on": True}, headers=_auth())

        frames: list[dict] = []

        async def send(frame: dict) -> None:
            frames.append(frame)

        # A person typing: new work, refused with a message they can act on.
        await handle_client_message(
            session_manager, None,
            {"type": "send_message", "session_id": session.id, "content": "hi"}, send,
        )
        # A bg result into the same session: the next step of work in flight.
        await session_manager.start_message(session.id, "[bg-task-result] done")
        await asyncio.sleep(0)
    assert [f["message"] for f in frames] == [
        "Octopus is updating. Your message was not sent — try again in a minute."
    ]
    assert started == ["[bg-task-result] done"]


async def test_a_drain_refuses_an_application_build_before_writing_anything(
    tmp_path, monkeypatch, token_file
):
    async with running(tmp_path, monkeypatch) as client:
        agent = await AgentManager(app.state.db).create_agent(name="Builder", user_id=None)
        await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        resp = await client.post(
            "/api/applications",
            json={"name": "Notes", "description": "a notes app", "agent_id": agent["id"]},
            headers={"Authorization": f"Bearer {settings.auth_token}"},
        )
        rows = await app.state.db.load_applications(user_id=None)
    assert resp.status_code == 503
    # What the install ships (bundled apps, made at startup) is there; what
    # the refused request asked for is not.
    assert [r["name"] for r in rows if not r.get("bundled")] == []


async def test_a_drain_refuses_an_application_asking_an_agent(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        with pytest.raises(AppAgentError) as refused:
            await app_agent_manager.begin_turn({"id": "app1"}, message="hello")
    assert refused.value.status_code == 503


async def test_research_during_a_drain_only_from_inside_a_running_turn(
    tmp_path, monkeypatch, token_file
):
    launched: list[str] = []

    async def start(session_id: str, question: str, user_id: Any) -> dict:
        launched.append(session_id)
        return {"id": "r1"}

    monkeypatch.setattr(research_manager, "start", start)
    headers = {"Authorization": f"Bearer {settings.auth_token}"}
    async with running(tmp_path, monkeypatch) as client:
        idle = await _session(tmp_path)
        busy = await _session(tmp_path)
        busy._turn_running = True
        await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        try:
            refused = await client.post(
                f"/api/sessions/{idle.id}/research", json={"question": "q"}, headers=headers
            )
            allowed = await client.post(
                f"/api/sessions/{busy.id}/research", json={"question": "q"}, headers=headers
            )
        finally:
            busy._turn_running = False
    assert refused.status_code == 503
    assert allowed.status_code == 201
    assert launched == [busy.id]


async def test_ending_a_drain_runs_the_fires_it_held_back(tmp_path, monkeypatch, token_file):
    async with running(tmp_path, monkeypatch) as client:
        runner = app.state.schedule_runner
        calls: list[bool] = []

        async def fire_deferred() -> int:
            calls.append(True)
            return 0

        monkeypatch.setattr(runner, "fire_deferred", fire_deferred)
        await client.post("/api/admin/drain", json={"on": True}, headers=_auth())
        assert calls == []
        await client.post("/api/admin/drain", json={"on": False}, headers=_auth())
    assert calls == [True]


# ------------------------------------------------------------ owed schedule fires


@pytest.fixture
async def scheduler_db():
    db = Database(":memory:")
    await db.initialize()
    mgr = SessionManager()
    await mgr.initialize(db)
    try:
        yield mgr, db
    finally:
        await db.close()


async def _schedule(db: Database, schedule_id: str, **recurrence: Any) -> dict:
    agent = await db.get_system_agent(user_id=None)
    await db.save_schedule(
        schedule_id=schedule_id, agent_id=agent["id"], name=schedule_id, prompt="do it",
        created_at="2026-01-01T00:00:00+00:00", **recurrence,
    )
    return agent


async def _deferred(db: Database) -> list[str]:
    return await db.load_deferred_schedule_ids()


async def test_a_fire_during_a_drain_is_owed_not_run(scheduler_db, monkeypatch):
    mgr, db = scheduler_db
    agent = await _schedule(db, "every-minute", interval_seconds=60)
    runner = ScheduleRunner(mgr, db)

    async def must_not_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a turn started during the drain")

    monkeypatch.setattr(mgr, "create_session", must_not_run)
    monkeypatch.setattr(mgr, "start_message", must_not_run)
    instance.draining_since = "2026-11-28T00:00:00+00:00"
    await runner._fire("every-minute", agent["id"], "do it")
    assert await _deferred(db) == ["every-minute"]


async def test_a_one_time_schedule_due_during_a_drain_survives_the_restart(
    scheduler_db, monkeypatch
):
    """An ordinary restart deletes a one-time schedule whose time has passed —
    it was missed. One the drain held back was not missed; it is owed."""
    mgr, db = scheduler_db
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    agent = await _schedule(db, "once", run_at=past)
    instance.draining_since = past
    await ScheduleRunner(mgr, db)._fire("once", agent["id"], "do it", None, past)
    instance.reset()

    fired: list[tuple] = []
    next_process = ScheduleRunner(mgr, db)

    async def fire(*args: Any) -> None:
        fired.append(args)

    monkeypatch.setattr(next_process, "_fire", fire)
    await next_process.initialize()
    try:
        for _ in range(50):
            if fired:
                break
            await asyncio.sleep(0.02)
    finally:
        await next_process.shutdown()
    assert [r["id"] for r in await db.load_schedules(user_id=None)] == ["once"]
    assert fired == [("once", agent["id"], "do it", None, past)]
    assert await _deferred(db) == []


async def test_a_missed_one_time_schedule_is_still_deleted(scheduler_db):
    """The old rule stands for a schedule nobody deferred."""
    mgr, db = scheduler_db
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await _schedule(db, "missed", run_at=past)
    runner = ScheduleRunner(mgr, db)
    await runner.initialize()
    await runner.shutdown()
    assert await db.load_schedules(user_id=None) == []


async def test_an_owed_fire_is_cleared_before_it_runs(scheduler_db, monkeypatch):
    """A fire that crashes must not be owed again on every restart."""
    mgr, db = scheduler_db
    agent = await _schedule(db, "crashy", interval_seconds=3600)
    await db.update_schedule("crashy", deferred_fire_at="2026-11-28T00:00:00+00:00")
    runner = ScheduleRunner(mgr, db)
    seen_owed: list[list[str]] = []

    async def fire(*_a: Any) -> None:
        seen_owed.append(await _deferred(db))
        raise RuntimeError("the turn blew up")

    monkeypatch.setattr(runner, "_fire", fire)
    with pytest.raises(RuntimeError):
        await runner._fire_owed("crashy")
    assert seen_owed == [[]]
    assert agent  # the schedule stays registered as before


async def test_a_disabled_schedule_is_not_fired_for_what_it_was_owed(scheduler_db, monkeypatch):
    mgr, db = scheduler_db
    await _schedule(db, "off", interval_seconds=3600)
    await db.update_schedule("off", enabled=False, deferred_fire_at="2026-11-28T00:00:00+00:00")
    runner = ScheduleRunner(mgr, db)

    async def fire(*_a: Any) -> None:
        raise AssertionError("a disabled schedule fired")

    monkeypatch.setattr(runner, "_fire", fire)
    await runner._fire_owed("off")
    assert await _deferred(db) == []
