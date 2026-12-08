"""Real-CLI tests for an agent scheduling itself with `octox schedule`
(schedule-tool.md §8, octo-cli.md §8).

The point of the feature is that a *model* can work the schedule API, so the
only test that really settles it runs a real turn: the agent is asked for
something recurring and has to reach for `octox schedule create` and get the
recurrence right, with nothing but its `octox` guide to go on.

Auto-skipped when the relevant binary isn't installed and signed in. A real
FastAPI is served on an ephemeral port carrying `/api/v1`, because `octox` in
the turn's shell makes a real HTTP call to `OCTO_API_BASE` — the runtime's
`callback_base`, `http://127.0.0.1:{settings.port}`.
"""

from __future__ import annotations

import glob
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from server import api_v1, deps
from server.config import settings
from server.database import Database
from server.schedule_ai import cron_trigger
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from tests.callback_api import start_callback_api

# Widen PATH so the CLIs resolve in a non-interactive pytest run.
for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")



pytestmark = pytest.mark.real


async def _bootstrap(tmp_path, monkeypatch):
    """In-memory DB, the SessionManager singleton bound to it (the routes
    resolve the singleton through a function-local import, so a private
    instance would leave the MCP shim talking to a different object graph),
    a live schedule runner, and the callback API."""
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()

    session_manager.sessions.clear()
    await session_manager.initialize(db)

    runner = ScheduleRunner(session_manager, db)
    await runner.initialize()

    from server.routers import schedules as schedules_routes

    monkeypatch.setattr(schedules_routes, "_db", db)
    monkeypatch.setattr(schedules_routes, "_runner", runner)

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)

    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await runner.shutdown()
        # Release the held CLI process; several of these left running is
        # enough to get the suite OOM-killed (inline-steering.md §7).
        await session_manager.stop_all_held_processes()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


async def _assert_ran_octo(db, session_id: str, noun: str, verb: str) -> None:
    """The turn did it through `octox`, as the harness read its shell call —
    the same `message.octo` the conversation's cards key on."""
    rows = [m for m in await db.load_messages(session_id) if m.get("type") == "tool_use"]
    calls = [m["octo"] for m in rows if m.get("octo")]
    assert any((c["noun"], c["verb"]) == (noun, verb) for c in calls), (
        f"no `octox {noun} {verb}` among the turn's octox calls: {calls}; "
        f"its tool calls: {[(m.get('tool_name'), m.get('tool_input')) for m in rows]}"
    )


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_schedules_a_weekday_morning_run(tmp_path, monkeypatch):
    """"Every weekday at 9am" has to come out as a crontab expression that
    actually fires on weekdays at 9 — the `octox` guide is the only place the
    model learns it."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        assert agent is not None
        session = await session_manager.create_session(
            agent_id=agent["id"], name="sched", working_dir=wd
        )

        await _turn(
            session.id,
            "Using the `octox` command, set yourself a recurring "
            "schedule that runs at 9am on weekdays only — Monday through "
            "Friday, never Saturday or Sunday — with the task 'check the "
            "build and report failures'. Name it 'Morning build check' and "
            "use the timezone America/Los_Angeles. Don't touch the system "
            "crontab. Reply with the schedule id when it's set.",
        )

        rows = await db.load_schedules(user_id=None)
        assert len(rows) == 1, f"expected one schedule, got {rows}"
        row = rows[0]
        assert row["agent_id"] == agent["id"]
        assert "build" in row["prompt"].lower()
        assert row["cron"], f"expected a cron recurrence, got {row}"
        assert row["timezone"] == "America/Los_Angeles"
        # Assert the behaviour, not the spelling: "1-5" and "1,2,3,4,5" are
        # both right, and both have to fire Mon-Fri at 09:00.
        zone = ZoneInfo(row["timezone"])
        # Through the same builder the runner uses, so this asserts what will
        # actually fire (schedule_ai.cron_trigger).
        trigger = cron_trigger(row["cron"], row["timezone"])
        fire = trigger.get_next_fire_time(None, datetime.now(zone))
        assert fire is not None
        assert (fire.hour, fire.minute) == (9, 0), fire
        assert fire.weekday() < 5, fire
        # Set up from a conversation, so the run lands back in it — the
        # default inside a session.
        assert row["origin_session_id"] == session.id
        await _assert_ran_octo(db, session.id, "schedule", "create")
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_finds_and_pauses_an_existing_schedule(tmp_path, monkeypatch):
    """"Stop the queue poll for now" means list, match by name, pause — and
    pause rather than delete, which is what the `octox` guide pushes toward."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        assert agent is not None
        session = await session_manager.create_session(
            agent_id=agent["id"], name="sched", working_dir=wd
        )

        from server.routers import schedules as schedules_routes

        seeded = await schedules_routes.create_schedule_for_agent(
            agent["id"],
            "Queue poll",
            "poll the job queue and report anything stuck",
            session_manager=session_manager,
            interval_seconds=900,
            recurrence_label="Every 15m",
            origin_session_id=session.id, user_id=None,
        )

        await _turn(
            session.id,
            "Stop my 'Queue poll' schedule for now — I want it back later, so "
            "don't delete it. Find it with `octox schedule list` and pause it "
            "with `octox schedule update`; don't use any other way.",
        )

        rows = await db.load_schedules(user_id=None)
        assert [r["id"] for r in rows] == [seeded["id"]], "the schedule was deleted"
        assert rows[0]["enabled"] is False, "the schedule is still running"
        await _assert_ran_octo(db, session.id, "schedule", "update")
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_schedules_an_interval_run(tmp_path, monkeypatch):
    """The same command, driven by the other harness — `octox` is the same on
    every CLI, and Codex learns it from the same guide."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        am = AgentManager(db)
        agent = await am.create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="sched", working_dir=wd, backend="codex"
        )

        await _turn(
            session.id,
            # Named outright: the claim under test is that the same command
            # works on the other harness, not that Codex picks it from a hint.
            "Run `octox schedule create` to set yourself a schedule that runs "
            "every 30 minutes with the task 'ping the status endpoint'. Don't "
            "touch the system crontab and don't use any other way.",
        )

        rows = await db.load_schedules(user_id=None)
        assert len(rows) == 1, f"expected one schedule, got {rows}"
        assert rows[0]["interval_seconds"] == 1800
        assert rows[0]["agent_id"] == agent["id"]
        assert rows[0]["origin_session_id"] == session.id
        await _assert_ran_octo(db, session.id, "schedule", "create")
    finally:
        await teardown()
