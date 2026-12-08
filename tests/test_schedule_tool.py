"""An agent's own schedules, through `/api/v1/schedules` with its session's
bearer — the surface `octox schedule` drives (schedule-tool.md §4; octo-cli.md
§8.2).

What a session's bearer changes, and is tested here: the agent is *derived*
from the session (a session names no other agent, so it cannot act for one),
the recurrence is stated outright and validated rather than parsed out of
English, and the schedule write is the agent's `schedule` capability. Reads
span the account; writes reach this agent's schedules alone. Another agent is
asked to schedule something through `octox agents ask` (test_delegations.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from server.api_v1 import PREFIX
from server.routers import schedules as schedules_mod
from server.session_manager import session_manager
from tests.test_api_v1 import world  # noqa: F401  (fixture)

URL = f"{PREFIX}/schedules"


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _me(world) -> tuple:  # noqa: F811
    vera = world["vera"]
    return world["c"], _as(vera["session_token"]), vera


async def _other_agents_schedule(world) -> str:  # noqa: F811
    """A schedule owned by a different agent of the same account — the thing
    this session may read and must not touch. Made by the person."""
    r = await world["c"].post(
        URL, headers=_as(world["vera"]["token"]),
        json={"agent": "vera-bare", "name": "theirs", "prompt": "not yours", "interval_seconds": 600},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


# --- create ---------------------------------------------------------------- #


async def test_create_cron_schedule_in_this_session(world):  # noqa: F811
    c, h, vera = _me(world)
    resp = await c.post(
        URL, headers=h,
        json={
            "prompt": "check the build and report failures",
            "name": "Morning build check",
            "cron": "0 9 * * 1-5",
            "timezone": "America/Los_Angeles",
            "in_session": True,
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["cron"] == "0 9 * * 1-5"
    assert data["timezone"] == "America/Los_Angeles"
    assert data["recurrence_label"] == "Weekdays at 09:00"
    assert data["interval_seconds"] is None
    assert data["enabled"] is True
    # Derived, not passed: the schedule belongs to this session's agent...
    assert data["agent_id"] == vera["agent"]["id"]
    # ...and with `in_session` its fires land back in this conversation.
    assert data["origin_session_id"] == vera["session"].id
    # Registered with the runner, so it has a next fire time.
    assert data["next_run_at"]


async def test_from_a_session_the_fires_land_in_it_by_default(world):  # noqa: F811
    """`in_session` unset: a session's schedule fires back into the
    conversation it was set up in (schedule-tool.md §5)."""
    c, h, vera = _me(world)
    resp = await c.post(URL, headers=h, json={"prompt": "poll the queue", "interval_seconds": 900})
    assert resp.status_code == 201
    data = resp.json()
    assert data["interval_seconds"] == 900
    assert data["recurrence_label"] == "Every 15m"
    assert data["origin_session_id"] == vera["session"].id
    # The name falls back to the first line of the prompt.
    assert data["name"] == "poll the queue"


async def test_create_interval_schedule_outside_this_session(world):  # noqa: F811
    c, h, _ = _me(world)
    resp = await c.post(
        URL, headers=h, json={"prompt": "poll the queue", "interval_seconds": 900, "in_session": False}
    )
    assert resp.status_code == 201
    # `in_session: false` gives each fire a fresh session instead.
    assert resp.json()["origin_session_id"] is None


async def test_a_person_gets_a_fresh_session_per_fire_unless_they_name_one(world):  # noqa: F811
    c, vera = world["c"], world["vera"]
    h = _as(vera["token"])
    fresh = await c.post(
        URL, headers=h, json={"agent": "vera-agent", "prompt": "p", "interval_seconds": 900}
    )
    assert fresh.status_code == 201 and fresh.json()["origin_session_id"] is None
    named = await c.post(
        URL, headers=h,
        json={"agent": "vera-agent", "prompt": "p", "interval_seconds": 900, "session": vera["session"].id},
    )
    assert named.status_code == 201 and named.json()["origin_session_id"] == vera["session"].id


async def test_create_one_time_schedule(world):  # noqa: F811
    c, h, _ = _me(world)
    when = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    resp = await c.post(URL, headers=h, json={"prompt": "remind me about the release", "run_at": when})
    assert resp.status_code == 201
    data = resp.json()
    assert data["run_at"] and data["cron"] is None and data["interval_seconds"] is None
    assert data["recurrence_label"].startswith("Once on ")


async def test_create_rejects_two_recurrences(world):  # noqa: F811
    c, h, _ = _me(world)
    resp = await c.post(URL, headers=h, json={"prompt": "x", "cron": "0 9 * * *", "interval_seconds": 600})
    assert resp.status_code == 422
    assert "exactly one" in resp.json()["detail"]


async def test_create_rejects_no_recurrence(world):  # noqa: F811
    c, h, _ = _me(world)
    assert (await c.post(URL, headers=h, json={"prompt": "x"})).status_code == 422


async def test_create_rejects_a_too_short_interval(world):  # noqa: F811
    """The floor is our message, not a pydantic constraint dump — the caller
    is a model that has to know what to pass instead."""
    c, h, _ = _me(world)
    resp = await c.post(URL, headers=h, json={"prompt": "x", "interval_seconds": 5})
    assert resp.status_code == 422
    assert "60" in resp.json()["detail"]


async def test_create_rejects_an_unknown_timezone(world):  # noqa: F811
    c, h, _ = _me(world)
    resp = await c.post(URL, headers=h, json={"prompt": "x", "cron": "0 9 * * *", "timezone": "PST"})
    assert resp.status_code == 422
    assert "IANA" in resp.json()["detail"]


async def test_create_into_an_unknown_session_is_404(world):  # noqa: F811
    c, h, _ = _me(world)
    resp = await c.post(URL, headers=h, json={"prompt": "x", "interval_seconds": 600, "session": "nope"})
    assert resp.status_code == 404


async def test_an_agent_schedules_only_itself(world):  # noqa: F811
    """Naming another agent — even one of the same account — is refused: an
    agent schedules itself, and asks another agent to schedule for it."""
    c, h, _ = _me(world)
    r = await c.post(URL, headers=h, json={"agent": "vera-bare", "prompt": "x", "interval_seconds": 600})
    assert r.status_code == 404
    assert (await c.get(URL, headers=_as(world["vera"]["token"]))).json()["items"] == []


async def test_without_the_schedule_capability_nothing_is_written(world):  # noqa: F811
    c = world["c"]
    r = await c.post(
        URL, headers=_as(world["vera"]["bare_token"]), json={"prompt": "x", "interval_seconds": 600}
    )
    assert r.status_code == 403
    assert "schedules:write" in r.json()["detail"]
    # Reading stays open to it.
    assert (await c.get(URL, headers=_as(world["vera"]["bare_token"]))).status_code == 200


# --- list ------------------------------------------------------------------ #


async def test_list_spans_the_account_and_filters_by_agent(world):  # noqa: F811
    c, h, vera = _me(world)
    mine = (await c.post(URL, headers=h, json={"prompt": "mine", "interval_seconds": 600})).json()["id"]
    theirs = await _other_agents_schedule(world)

    everything = (await c.get(URL, headers=h)).json()["items"]
    assert {r["id"] for r in everything} == {mine, theirs}
    own = (await c.get(URL, headers=h, params={"agent": vera["agent"]["id"]})).json()["items"]
    assert [r["id"] for r in own] == [mine]
    # Another account's agent is not there at all.
    archers = (await c.get(URL, headers=_as(world["archer"]["session_token"]))).json()["items"]
    assert archers == []


# --- update ---------------------------------------------------------------- #


async def _made(world, **body) -> str:  # noqa: F811
    c, h, _ = _me(world)
    r = await c.post(URL, headers=h, json={"prompt": "x", **body})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_pause_and_resume(world):  # noqa: F811
    c, h, _ = _me(world)
    sched_id = await _made(world, interval_seconds=600)

    paused = await c.patch(f"{URL}/{sched_id}", headers=h, json={"enabled": False})
    assert paused.status_code == 200
    assert paused.json()["enabled"] is False
    # A paused schedule has no job, so no next fire.
    assert paused.json()["next_run_at"] is None

    resumed = await c.patch(f"{URL}/{sched_id}", headers=h, json={"enabled": True})
    assert resumed.json()["enabled"] is True
    assert resumed.json()["next_run_at"]


async def test_switching_recurrence_clears_the_old_one(world):  # noqa: F811
    """The bug this guards: an interval schedule given a cron would keep its
    interval column and fire on whichever the runner read first."""
    c, h, _ = _me(world)
    sched_id = await _made(world, interval_seconds=600)

    resp = await c.patch(
        f"{URL}/{sched_id}", headers=h, json={"cron": "0 7 * * *", "timezone": "Asia/Shanghai"}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["cron"] == "0 7 * * *"
    assert data["interval_seconds"] is None
    assert data["timezone"] == "Asia/Shanghai"
    assert data["recurrence_label"] == "Every day at 07:00"

    # And it survives a reload — the columns really were rewritten.
    row = (await c.get(f"{URL}/{sched_id}", headers=h)).json()
    assert row["interval_seconds"] is None and row["cron"] == "0 7 * * *"


async def test_timezone_alone_moves_an_existing_cron(world):  # noqa: F811
    c, h, _ = _me(world)
    sched_id = await _made(world, cron="0 9 * * *", timezone="America/Los_Angeles")
    resp = await c.patch(f"{URL}/{sched_id}", headers=h, json={"timezone": "Asia/Shanghai"})
    assert resp.status_code == 200
    assert resp.json()["cron"] == "0 9 * * *"
    assert resp.json()["timezone"] == "Asia/Shanghai"


async def test_update_rejects_two_recurrences(world):  # noqa: F811
    c, h, _ = _me(world)
    sched_id = await _made(world, interval_seconds=600)
    resp = await c.patch(f"{URL}/{sched_id}", headers=h, json={"cron": "0 9 * * *", "interval_seconds": 900})
    assert resp.status_code == 422


async def test_cannot_touch_another_agents_schedule(world):  # noqa: F811
    c, h, _ = _me(world)
    theirs = await _other_agents_schedule(world)

    assert (await c.patch(f"{URL}/{theirs}", headers=h, json={"enabled": False})).status_code == 404
    assert (await c.delete(f"{URL}/{theirs}", headers=h)).status_code == 404
    # Still there, still running.
    row = (await c.get(f"{URL}/{theirs}", headers=h)).json()
    assert row["enabled"] is True and row["next_run_at"]


# --- delete ---------------------------------------------------------------- #


async def test_delete(world):  # noqa: F811
    c, h, _ = _me(world)
    sched_id = await _made(world, interval_seconds=600)
    assert (await c.delete(f"{URL}/{sched_id}", headers=h)).status_code == 204
    assert (await c.get(URL, headers=h)).json()["items"] == []
    # Gone from the runner too, not just the table.
    assert schedules_mod._runner.next_run_at(sched_id) is None


async def test_auth_required(world):  # noqa: F811
    c = world["c"]
    assert (await c.get(URL)).status_code == 401
    assert (await c.post(URL, json={"prompt": "x", "interval_seconds": 600})).status_code == 401


# --- the change reaches open clients --------------------------------------- #


async def test_every_mutation_broadcasts(world, monkeypatch):  # noqa: F811
    """A schedule an agent sets for itself has to show up in the UI without a
    reload — the browser only refetches when it is told the list moved."""
    seen: list[dict] = []

    async def capture(payload, **kwargs):
        seen.append({**payload, "user_id": kwargs.get("user_id")})

    monkeypatch.setattr(session_manager, "_broadcast", capture)

    c, h, vera = _me(world)
    sched_id = await _made(world, interval_seconds=600)
    await c.patch(f"{URL}/{sched_id}", headers=h, json={"enabled": False})
    await c.delete(f"{URL}/{sched_id}", headers=h)

    changed = [p for p in seen if p.get("type") == "schedules_changed"]
    assert len(changed) == 3
    # To the owner's browsers alone.
    assert {p["user_id"] for p in changed} == {vera["user"]["id"]}
