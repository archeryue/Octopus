"""Real-CLI tests for `octox notify` (docs/plans/agent-notify.md).

The feature rests on a model's judgement inside a schedule's run: told by the
run's marker that it may notify, a reminder that is due gets `octox notify`;
told that notifications are off, the same reminder is left in the
conversation. And asked "remind me…", an Agent sets its schedule with
`--notify`. Only a real turn settles either, so these drive one, through the
scheduler's own fire path.

Auto-skipped when the CLI isn't installed and signed in. A real FastAPI serves
`/api/v1` on an ephemeral port, because `octox` in the turn's shell calls it.
"""

from __future__ import annotations

import pytest

from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from tests.test_schedule_octo_real import _bootstrap, _turn

pytestmark = pytest.mark.real

REMINDER = (
    "Remind the user that today is pick-up day at the gun shop: they must "
    "bring the scope and the scope rings, or the trip is wasted."
)


async def _told(db) -> list[tuple]:
    cursor = await db.conn.execute("SELECT session_id, schedule_id, title FROM agent_notifications")
    return [tuple(r) for r in await cursor.fetchall()]


async def _fire(db, agent_id: str, *, notify: bool) -> tuple[str, str]:
    from server.routers import schedules as schedules_routes

    row = await schedules_routes.create_schedule_for_agent(
        agent_id,
        "Pick-up day",
        REMINDER,
        session_manager=session_manager,
        user_id=None,
        cron="0 8 * * *",
        tz="America/Los_Angeles",
        notify=notify,
    )
    runner: ScheduleRunner = schedules_routes._get_runner()
    await runner._fire(row["id"], agent_id, REMINDER)
    run = next(r for r in await db.load_schedules(user_id=None) if r["id"] == row["id"])
    return row["id"], run["last_run_session_id"]


async def _engine_agent(db, backend: str) -> dict:
    if backend == "claude-code":
        agent = await db.get_system_agent(user_id=None)
        assert agent is not None
        return agent
    from server.agent_manager import AgentManager

    return await AgentManager(db).create_agent(name="Codexy", backend=backend, user_id=None)


@pytest.mark.parametrize(
    "backend",
    [pytest.param("claude-code", marks=pytest.mark.real_claude), pytest.param("codex", marks=pytest.mark.real_codex)],
)
@pytest.mark.asyncio
async def test_real_a_reminder_rings_only_while_its_schedule_may(tmp_path, monkeypatch, backend):
    db, _wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await _engine_agent(db, backend)
        schedule_id, run = await _fire(db, agent["id"], notify=True)
        told = await _told(db)
        assert [(s, sch) for s, sch, _ in told] == [(run, schedule_id)], told
        assert told[0][2].strip(), "a notification says something"

        _off, run_off = await _fire(db, agent["id"], notify=False)
        assert [t for t in await _told(db) if t[0] == run_off] == [], (
            "a schedule whose notifications are off rang anyway"
        )
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_remind_me_sets_a_schedule_that_may_notify(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        assert agent is not None
        session = await session_manager.create_session(agent_id=agent["id"], name="remind", working_dir=wd)
        await _turn(
            session.id,
            "Remind me every day at 7am Pacific to weigh myself. Set it up with "
            "`octox`; don't touch the system crontab.",
        )
        rows = await db.load_schedules(user_id=None)
        assert len(rows) == 1, rows
        assert rows[0]["notify"] is True, "a reminder that may not notify is no reminder"
    finally:
        await teardown()
