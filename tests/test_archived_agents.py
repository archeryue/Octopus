"""An archived agent is out of use (multi-tenancy-gaps.md S7; sidebar-pins.md
§1): its schedules stop firing and it starts no conversation. Archiving kept
every job registered, so an agent the user had put away went on running — and
spending — out of sight; a deleted agent's job failed every tick until a
restart.
"""

from __future__ import annotations

import pytest

from server.routers import schedules as schedules_routes
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)


@pytest.fixture
async def runner(two_accounts, monkeypatch):  # noqa: F811
    ctx = two_accounts
    r = ScheduleRunner(session_manager, ctx["db"])
    await r.initialize()
    monkeypatch.setattr(schedules_routes, "_db", ctx["db"])
    monkeypatch.setattr(schedules_routes, "_runner", r)
    yield r
    await r.shutdown()


async def _spare_agent_with_schedule(ctx) -> tuple[str, str]:
    archer = ctx["archer"]
    agent = await ctx["client"].post("/api/agents", json={"name": "Spare"}, headers=_as(archer["token"]))
    assert agent.status_code == 201, agent.text
    aid = agent.json()["id"]
    sched = await ctx["client"].post(
        f"/api/agents/{aid}/schedules",
        json={"name": "tick", "prompt": "go", "interval_seconds": 3600},
        headers=_as(archer["token"]),
    )
    assert sched.status_code == 201, sched.text
    return aid, sched.json()["id"]


def _registered(runner, schedule_id: str) -> bool:
    return runner._scheduler.get_job(schedule_id) is not None


@pytest.mark.asyncio
async def test_archiving_unregisters_and_unarchiving_restores(two_accounts, runner):  # noqa: F811
    ctx = two_accounts
    headers = _as(ctx["archer"]["token"])
    aid, sid = await _spare_agent_with_schedule(ctx)
    assert _registered(runner, sid)

    assert (await ctx["client"].post(f"/api/agents/{aid}/archive", headers=headers)).status_code == 200
    assert not _registered(runner, sid), "an archived agent's schedule is still registered"
    assert any(r["id"] == sid for r in await ctx["db"].load_schedules(None)), "the row was deleted"

    assert (await ctx["client"].post(f"/api/agents/{aid}/unarchive", headers=headers)).status_code == 200
    assert _registered(runner, sid), "unarchiving did not bring the schedule back"


@pytest.mark.asyncio
async def test_a_restart_does_not_register_an_archived_agents_schedules(two_accounts, runner):  # noqa: F811
    ctx = two_accounts
    aid, sid = await _spare_agent_with_schedule(ctx)
    await ctx["client"].post(f"/api/agents/{aid}/archive", headers=_as(ctx["archer"]["token"]))

    fresh = ScheduleRunner(session_manager, ctx["db"])
    await fresh.initialize()
    try:
        assert not _registered(fresh, sid)
    finally:
        await fresh.shutdown()


@pytest.mark.asyncio
async def test_a_fire_that_races_the_archive_does_not_run(two_accounts, runner, monkeypatch):  # noqa: F811
    ctx = two_accounts
    aid, sid = await _spare_agent_with_schedule(ctx)
    await ctx["db"].archive_agent(aid)  # straight to the row, as a race would leave it
    started: list[str] = []

    async def create_session(agent_id, *a, **k):
        started.append(agent_id)
        raise ValueError("stop")

    monkeypatch.setattr(session_manager, "create_session", create_session)
    await runner._fire(sid, aid, "go")
    assert started == []
    assert not _registered(runner, sid)


@pytest.mark.asyncio
async def test_deleting_an_agent_unregisters_its_jobs(two_accounts, runner):  # noqa: F811
    ctx = two_accounts
    headers = _as(ctx["archer"]["token"])
    agent = await ctx["client"].post("/api/agents", json={"name": "Brief"}, headers=headers)
    aid = agent.json()["id"]
    sched = await ctx["client"].post(
        f"/api/agents/{aid}/schedules",
        json={"name": "t", "prompt": "go", "interval_seconds": 3600}, headers=headers,
    )
    sid = sched.json()["id"]
    assert (await ctx["client"].delete(f"/api/agents/{aid}", headers=headers)).status_code == 204
    assert not _registered(runner, sid), "a deleted agent's job is still registered"


@pytest.mark.asyncio
async def test_a_refused_delete_keeps_the_jobs(two_accounts, runner):  # noqa: F811
    """An agent with sessions cannot be deleted; its schedules must not be
    unregistered by the attempt."""
    ctx = two_accounts
    headers = _as(ctx["archer"]["token"])
    aid, sid = await _spare_agent_with_schedule(ctx)
    await session_manager.create_session(aid, "keeps it alive")
    resp = await ctx["client"].delete(f"/api/agents/{aid}", headers=headers)
    assert resp.status_code == 400
    assert _registered(runner, sid)


@pytest.mark.asyncio
async def test_an_archived_agent_starts_no_conversation(two_accounts):  # noqa: F811
    ctx = two_accounts
    aid = ctx["archer"]["agent"]["id"]
    await ctx["db"].archive_agent(aid)
    with pytest.raises(ValueError, match="archived"):
        await session_manager.create_session(aid, "new")
