"""`/api/v1` — the interface layer `octox` stands on (docs/plans/octo-cli.md §7).

What has to hold, in the order the plan states it: every route names its
scope; a bearer is exactly one of three callers and nothing else gets in; a
session reads its account and writes only to itself; no account sees
another's; the lists page without skipping; and the monitor reads replace the
database and journald for the one who operates the box.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from server import crypto, deps
from server.agent_manager import AgentManager
from server.api_v1 import PREFIX
from server.api_v1.caller import SCOPES
from server.bg_tasks import bg_task_manager
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.monitor.logbuffer import LogBuffer, log_buffer
from server.monitor.store import MetricsStore
from server.routers import agents as agents_router
from server.routers import auth as auth_router
from server.routers import schedules as schedules_router
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from server.users import UserManager
from server.workspace import paths_for


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def world(tmp_path, monkeypatch):
    """Two accounts — Archer an admin, Vera not — each with an agent that has
    every tool and one with none, a live session under each, the schedule
    runner, the bg manager, and a metrics file."""
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    crypto._MASTER_CACHE.clear()

    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    auth_router.set_db(db)
    agents_router.set_manager(AgentManager(db))
    users = UserManager(db)
    deps.set_user_manager(users)
    deps.forget_accounts_exist()
    runner = ScheduleRunner(session_manager, db)
    await runner.initialize()
    schedules_router._db = db
    schedules_router._runner = runner
    bg_task_manager.__init__()
    # A finished task's result is delivered as a new turn; here it is only
    # recorded, so no model CLI starts (that delivery is test_bg_tasks.py's).
    delivered: list[tuple] = []

    async def deliver(*args, **kwargs):
        delivered.append((args, kwargs))

    bg_task_manager.bind(db=db, deliver_cb=deliver, broadcast_cb=session_manager._broadcast)
    await bg_task_manager.start()

    metrics = MetricsStore(settings.metrics_db_path)
    await metrics.initialize()
    await metrics.stop()

    mgr = AgentManager(db)
    out = {"db": db, "runner": runner, "users": users}
    for name, admin in (("archer", True), ("vera", False)):
        user = await users.create_user(
            username=name, password=f"{name}-password-1", is_admin=admin
        )
        agent = await mgr.create_agent(
            name=f"{name}-agent",
            user_id=user["id"],
            capabilities=["bg", "ask", "schedule"],
        )
        bare = await mgr.create_agent(name=f"{name}-bare", user_id=user["id"], capabilities=["ask"])
        workspace = str(paths_for(user["id"]).ensure().workspace)
        session = await session_manager.create_session(agent["id"], f"{name}'s work", workspace)
        bare_session = await session_manager.create_session(bare["id"], f"{name}'s bare", workspace)
        out[name] = {
            "user": user,
            "token": await users.issue_token(user["id"]),
            "agent": agent,
            "bare": bare,
            "session": session,
            "bare_session": bare_session,
            "session_token": mint(session.id, None, user["id"]),
            "bare_token": mint(bare_session.id, None, user["id"]),
        }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        out["c"] = c
        yield out

    await bg_task_manager.shutdown()
    await runner.shutdown()
    await db.close()
    session_manager.sessions.clear()
    deps.forget_accounts_exist()


# --------------------------------------------------------------- structure


def _v1_routes() -> list[APIRoute]:
    return [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith(PREFIX)]


def _scopes_of(route: APIRoute) -> set[str]:
    found: set[str] = set()

    def walk(dependant) -> None:
        scope = getattr(dependant.call, "octo_scope", None)
        if scope:
            found.add(scope)
        for sub in dependant.dependencies:
            walk(sub)

    walk(route.dependant)
    return found


def test_every_v1_route_names_exactly_one_scope():
    """A route added without `require(...)` would answer anyone with a valid
    bearer — the one mistake this surface exists to make impossible."""
    unscoped, ambiguous = [], []
    for route in _v1_routes():
        if route.path == f"{PREFIX}/whoami":
            continue
        scopes = _scopes_of(route)
        if not scopes:
            unscoped.append(f"{route.methods} {route.path}")
        elif len(scopes) > 1:
            ambiguous.append(f"{route.methods} {route.path}: {scopes}")
        assert scopes <= set(SCOPES)
    assert not unscoped, f"routes with no scope: {unscoped}"
    assert not ambiguous, f"routes with several scopes: {ambiguous}"


def test_no_v1_model_shadows_an_existing_schema_name():
    """Two models with one name make OpenAPI qualify both
    (`server__models__X`), which renames a schema the SPA's generated
    `contracts.ts` already uses — the v1 name has to be its own."""
    names = app.openapi()["components"]["schemas"]
    assert not [n for n in names if n.startswith("server__")]


def test_writes_need_a_write_scope():
    for route in _v1_routes():
        if route.methods & {"POST", "PATCH", "PUT", "DELETE"}:
            (scope,) = _scopes_of(route)
            assert scope.endswith(":write"), f"{route.methods} {route.path} writes under {scope}"


def test_whoami_still_needs_a_caller():
    route = next(r for r in _v1_routes() if r.path == f"{PREFIX}/whoami")
    names = {d.call.__name__ for d in route.dependant.dependencies}
    assert "current_caller" in names


# --------------------------------------------------------------- who is calling


async def test_no_bearer_and_a_wrong_one_are_401(world):
    c = world["c"]
    assert (await c.get(f"{PREFIX}/whoami")).status_code == 401
    assert (await c.get(f"{PREFIX}/whoami", headers=_as("nonsense"))).status_code == 401


async def test_a_person_has_every_scope_but_monitor_is_an_admins(world):
    c = world["c"]
    archer = (await c.get(f"{PREFIX}/whoami", headers=_as(world["archer"]["token"]))).json()
    vera = (await c.get(f"{PREFIX}/whoami", headers=_as(world["vera"]["token"]))).json()
    assert archer["kind"] == vera["kind"] == "person"
    assert archer["username"] == "archer" and archer["is_admin"] is True
    assert set(archer["scopes"]) == set(SCOPES)
    assert set(vera["scopes"]) == set(SCOPES) - {"monitor:read"}
    assert archer["server"]["release"]


_READS = {
    "agents:read", "sessions:read", "schedules:read", "bg:read", "ledger:read",
    "delegations:read", "artifacts:read", "apps:read", "skills:read", "channels:read",
    "person:read", "usage:read",
}


async def test_a_session_bearer_is_that_session_with_scopes_from_its_agents_capabilities(world):
    """Every session reads its account; it writes only through what its
    agent may do (octo-cli.md §8.2) — Vera's agent has bg, ask and schedule,
    her bare one only ask."""
    c = world["c"]
    me = (await c.get(f"{PREFIX}/whoami", headers=_as(world["vera"]["session_token"]))).json()
    assert me["kind"] == "session"
    assert me["session_id"] == world["vera"]["session"].id
    assert me["agent_id"] == world["vera"]["agent"]["id"]
    assert me["user_id"] == world["vera"]["user"]["id"]
    assert set(me["scopes"]) == _READS | {"schedules:write", "bg:write", "questions:write"}
    bare = (await c.get(f"{PREFIX}/whoami", headers=_as(world["vera"]["bare_token"]))).json()
    assert set(bare["scopes"]) == _READS | {"questions:write"}
    admin = (await c.get(f"{PREFIX}/whoami", headers=_as(world["archer"]["session_token"]))).json()
    assert "monitor:read" in admin["scopes"]


async def test_each_capability_grants_exactly_its_write_scope(world):
    """Turned on alone, each capability adds its one scope and nothing else,
    and the change reaches the session's live bearer without a new one."""
    from server.capabilities import CAPABILITIES, CAPABILITY_SCOPES

    c, vera = world["c"], world["vera"]
    for cap in CAPABILITIES:
        await world["db"].update_agent(vera["bare"]["id"], capabilities=[cap])
        got = (await c.get(f"{PREFIX}/whoami", headers=_as(vera["bare_token"]))).json()
        assert set(got["scopes"]) == _READS | {CAPABILITY_SCOPES[cap]}, cap
    await world["db"].update_agent(vera["bare"]["id"], capabilities=[])
    got = (await c.get(f"{PREFIX}/whoami", headers=_as(vera["bare_token"]))).json()
    assert set(got["scopes"]) == _READS
    assert set(CAPABILITY_SCOPES) == set(CAPABILITIES)
    assert len(set(CAPABILITY_SCOPES.values())) == len(CAPABILITIES)


async def test_a_connector_installations_bearer_does_not_open_v1(world):
    token = mint(world["vera"]["session"].id, "inst-1", world["vera"]["user"]["id"])
    r = await world["c"].get(f"{PREFIX}/whoami", headers=_as(token))
    assert r.status_code == 401
    assert "connector" in r.json()["detail"]


async def test_an_expired_session_bearer_is_refused(world, monkeypatch):
    monkeypatch.setattr(settings, "mcp_scope_ttl_seconds", -1)
    token = mint(world["vera"]["session"].id, None, world["vera"]["user"]["id"])
    assert (await world["c"].get(f"{PREFIX}/whoami", headers=_as(token))).status_code == 401


async def test_a_session_bearer_stops_when_its_session_is_archived(world):
    """The revocation §4 asked for: the session ended, so its bearer did."""
    c, vera = world["c"], world["vera"]
    assert (await c.get(f"{PREFIX}/whoami", headers=_as(vera["session_token"]))).status_code == 200
    await session_manager.archive_session(vera["session"].id, replace=False)
    r = await c.get(f"{PREFIX}/whoami", headers=_as(vera["session_token"]))
    assert r.status_code == 401
    assert "no longer live" in r.json()["detail"]


async def test_a_disabled_accounts_bearers_stop(world):
    c, vera = world["c"], world["vera"]
    await world["users"].set_disabled(vera["user"]["id"], True)
    assert (await c.get(f"{PREFIX}/whoami", headers=_as(vera["token"]))).status_code == 401
    assert (await c.get(f"{PREFIX}/whoami", headers=_as(vera["session_token"]))).status_code == 401


async def test_the_install_token_opens_nothing_once_accounts_exist(world):
    r = await world["c"].get(f"{PREFIX}/whoami", headers=_as(settings.auth_token))
    assert r.status_code == 401


async def test_before_accounts_the_install_token_is_the_operator(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    crypto._MASTER_CACHE.clear()
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    deps.set_user_manager(UserManager(db))
    deps.forget_accounts_exist()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            me = (await c.get(f"{PREFIX}/whoami", headers=_as(settings.auth_token))).json()
            assert me["kind"] == "operator" and me["user_id"] is None
            assert set(me["scopes"]) == set(SCOPES)
            agent = await AgentManager(db).create_agent(name="solo", user_id=None)
            s = await session_manager.create_session(agent["id"], "solo", str(tmp_path))
            session_me = (
                await c.get(f"{PREFIX}/whoami", headers=_as(mint(s.id, None, None)))
            ).json()
            assert session_me["kind"] == "session" and "monitor:read" in session_me["scopes"]
    finally:
        await db.close()
        session_manager.sessions.clear()
        deps.forget_accounts_exist()


# --------------------------------------------------------------- isolation


async def test_no_account_sees_anothers_rows(world):
    c, archer, vera = world["c"], world["archer"], world["vera"]
    for token in (vera["token"], vera["session_token"]):
        h = _as(token)
        sessions = (await c.get(f"{PREFIX}/sessions", headers=h)).json()["items"]
        assert {s["id"] for s in sessions} == {vera["session"].id, vera["bare_session"].id}
        agents = (await c.get(f"{PREFIX}/agents", headers=h)).json()["items"]
        assert all(a["name"].startswith("vera") or a["is_system"] for a in agents)
        assert (await c.get(f"{PREFIX}/sessions/{archer['session'].id}", headers=h)).status_code == 404
        assert (
            await c.get(f"{PREFIX}/sessions/{archer['session'].id}/messages", headers=h)
        ).status_code == 404
        assert (await c.get(f"{PREFIX}/agents/{archer['agent']['id']}", headers=h)).status_code == 404
        assert (await c.get(f"{PREFIX}/agents/archer-agent", headers=h)).status_code == 404
        assert (await c.get(f"{PREFIX}/bg", headers=h, params={"session": archer["session"].id})).status_code == 404


async def test_no_account_reaches_anothers_schedule_or_task(world):
    c, archer, vera = world["c"], world["archer"], world["vera"]
    made = await c.post(
        f"{PREFIX}/schedules",
        headers=_as(archer["token"]),
        json={"agent": "archer-agent", "prompt": "p", "interval_seconds": 3600},
    )
    assert made.status_code == 201
    sid = made.json()["id"]
    task = await c.post(
        f"{PREFIX}/bg", headers=_as(archer["token"]),
        json={"command": "true", "session": archer["session"].id},
    )
    assert task.status_code == 201
    tid = task.json()["id"]
    h = _as(vera["token"])
    assert (await c.get(f"{PREFIX}/schedules/{sid}", headers=h)).status_code == 404
    assert (await c.patch(f"{PREFIX}/schedules/{sid}", headers=h, json={"enabled": False})).status_code == 404
    assert (await c.delete(f"{PREFIX}/schedules/{sid}", headers=h)).status_code == 404
    assert (await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"agent": archer["agent"]["id"], "prompt": "p", "interval_seconds": 3600},
    )).status_code == 404
    assert (await c.get(f"{PREFIX}/bg/{tid}", headers=h)).status_code == 404
    assert (await c.post(f"{PREFIX}/bg/{tid}/cancel", headers=h)).status_code == 404
    assert (await c.post(
        f"{PREFIX}/bg", headers=h, json={"command": "true", "session": archer["session"].id},
    )).status_code == 404
    assert [s["id"] for s in (await c.get(f"{PREFIX}/schedules", headers=h)).json()["items"]] == []


# --------------------------------------------------------------- sessions


async def test_sessions_page_without_skipping_or_repeating(world):
    c, vera = world["c"], world["vera"]
    for i in range(5):
        await session_manager.create_session(
            vera["agent"]["id"], f"extra {i}", vera["session"].working_dir
        )
    seen: list[str] = []
    cursor = None
    while True:
        page = (await c.get(
            f"{PREFIX}/sessions", headers=_as(vera["token"]),
            params={"limit": 2, **({"cursor": cursor} if cursor else {})},
        )).json()
        assert len(page["items"]) <= 2
        seen += [s["id"] for s in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 7
    created = [s.created_at for s in session_manager.list_sessions(vera["user"]["id"])]
    assert len(created) == 7


async def test_sessions_filter_by_agent_name_and_origin(world):
    c, vera = world["c"], world["vera"]
    h = _as(vera["token"])
    by_name = (await c.get(f"{PREFIX}/sessions", headers=h, params={"agent": "vera-bare"})).json()
    assert [s["id"] for s in by_name["items"]] == [vera["bare_session"].id]
    assert (await c.get(f"{PREFIX}/sessions", headers=h, params={"agent": "nobody"})).status_code == 404
    none = (await c.get(f"{PREFIX}/sessions", headers=h, params={"origin": "schedule"})).json()
    assert none["items"] == []


async def test_a_malformed_cursor_is_a_422(world):
    r = await world["c"].get(
        f"{PREFIX}/sessions", headers=_as(world["vera"]["token"]), params={"cursor": "!!"}
    )
    assert r.status_code == 422


async def test_archived_sessions_are_listed_only_when_asked(world):
    c, vera = world["c"], world["vera"]
    await session_manager.archive_session(vera["bare_session"].id, replace=False)
    h = _as(vera["token"])
    live = {s["id"] for s in (await c.get(f"{PREFIX}/sessions", headers=h)).json()["items"]}
    assert vera["bare_session"].id not in live
    every = (await c.get(f"{PREFIX}/sessions", headers=h, params={"archived": True})).json()["items"]
    archived = next(s for s in every if s["id"] == vera["bare_session"].id)
    assert archived["archived"] is True
    shown = (await c.get(f"{PREFIX}/sessions/{vera['bare_session'].id}", headers=h)).json()
    assert shown["archived"] is True and shown["working_dir"]


async def _transcript(db, session_id: str, n: int) -> None:
    for seq in range(n):
        await db.append_message(
            session_id, seq, "assistant" if seq % 2 else "user", "text",
            content=f"message {seq}", created_at="2026-12-07T00:00:00+00:00",
        )


async def test_reading_a_transcript_by_tail_before_and_after(world):
    c, vera = world["c"], world["vera"]
    sid = vera["session"].id
    await _transcript(world["db"], sid, 10)
    h = _as(vera["session_token"])
    url = f"{PREFIX}/sessions/{sid}/messages"

    tail = (await c.get(url, headers=h, params={"tail": 3})).json()
    assert [m["seq"] for m in tail["items"]] == [7, 8, 9]
    assert tail["has_older"] and not tail["has_newer"]
    assert tail["items"][0]["text"] == "message 7"

    before = (await c.get(url, headers=h, params={"before": 7, "limit": 3})).json()
    assert [m["seq"] for m in before["items"]] == [4, 5, 6]
    assert before["has_older"] and before["has_newer"]

    after = (await c.get(url, headers=h, params={"after": 1, "limit": 3})).json()
    assert [m["seq"] for m in after["items"]] == [2, 3, 4]
    assert after["has_older"] and after["has_newer"]

    start = (await c.get(url, headers=h, params={"after": -1, "limit": 2})).json()
    assert [m["seq"] for m in start["items"]] == [0, 1] and not start["has_older"]

    assert (await c.get(url, headers=h, params={"before": 0})).json()["items"] == []
    both = await c.get(url, headers=h, params={"tail": 2, "after": 1})
    assert both.status_code == 422


async def test_long_text_and_tool_input_are_cut_unless_full(world):
    c, vera, db = world["c"], world["vera"], world["db"]
    sid = vera["session"].id
    await db.append_message(sid, 0, "assistant", "text", content="x" * 5000)
    await db.append_message(
        sid, 1, "assistant", "tool_use", tool_name="Bash",
        tool_input={"command": "y" * 3000}, tool_use_id="t1",
    )
    await db.append_message(
        sid, 2, "user", "tool_result", tool_use_id="t1",
        content=[{"type": "text", "text": "done"}, {"type": "image", "source": {}}],
    )
    url = f"{PREFIX}/sessions/{sid}/messages"
    h = _as(vera["token"])
    cut = (await c.get(url, headers=h)).json()["items"]
    assert len(cut[0]["text"]) == 2001 and cut[0]["truncated"]
    assert isinstance(cut[1]["tool_input"], str) and cut[1]["truncated"]
    assert cut[2]["text"] == "done\n[image]" and not cut[2]["truncated"]
    full = (await c.get(url, headers=h, params={"full": True})).json()["items"]
    assert len(full[0]["text"]) == 5000 and not full[0]["truncated"]
    assert full[1]["tool_input"] == {"command": "y" * 3000}


# --------------------------------------------------------------- schedules


async def test_a_session_schedules_its_own_agent_by_default(world):
    c, vera = world["c"], world["vera"]
    h = _as(vera["session_token"])
    r = await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"prompt": "check", "cron": "0 9 * * *", "timezone": "UTC", "in_session": True},
    )
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["agent_id"] == vera["agent"]["id"]
    assert row["origin_session_id"] == vera["session"].id
    assert row["next_run_at"]

    changed = await c.patch(f"{PREFIX}/schedules/{row['id']}", headers=h, json={"enabled": False})
    assert changed.status_code == 200 and changed.json()["enabled"] is False
    assert (await c.delete(f"{PREFIX}/schedules/{row['id']}", headers=h)).status_code == 204
    assert (await c.get(f"{PREFIX}/schedules/{row['id']}", headers=h)).status_code == 404


async def test_a_session_writes_only_its_own_agents_schedules(world):
    c, vera = world["c"], world["vera"]
    theirs = await c.post(
        f"{PREFIX}/schedules", headers=_as(vera["token"]),
        json={"agent": "vera-bare", "prompt": "p", "interval_seconds": 600},
    )
    assert theirs.status_code == 201
    h = _as(vera["session_token"])
    # It can read it — reads span the account …
    assert (await c.get(f"{PREFIX}/schedules/{theirs.json()['id']}", headers=h)).status_code == 200
    # … and not change it, delete it, or make one for that agent.
    assert (await c.patch(
        f"{PREFIX}/schedules/{theirs.json()['id']}", headers=h, json={"enabled": False}
    )).status_code == 404
    assert (await c.delete(f"{PREFIX}/schedules/{theirs.json()['id']}", headers=h)).status_code == 404
    assert (await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"agent": "vera-bare", "prompt": "p", "interval_seconds": 600},
    )).status_code == 404
    # Nor point fires into a session that is not its own.
    assert (await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"prompt": "p", "interval_seconds": 600, "session": vera["bare_session"].id},
    )).status_code == 404


async def test_an_agent_without_the_schedule_tool_cannot_schedule_through_octo(world):
    r = await world["c"].post(
        f"{PREFIX}/schedules", headers=_as(world["vera"]["bare_token"]),
        json={"prompt": "p", "interval_seconds": 600},
    )
    assert r.status_code == 403
    assert "schedules:write" in r.json()["detail"]


async def test_schedule_input_errors_are_explained(world):
    c, h = world["c"], _as(world["vera"]["token"])
    no_agent = await c.post(f"{PREFIX}/schedules", headers=h, json={"prompt": "p", "interval_seconds": 600})
    assert no_agent.status_code == 422 and "agent" in no_agent.json()["detail"]
    two = await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"agent": "vera-agent", "prompt": "p", "interval_seconds": 600, "cron": "0 9 * * *"},
    )
    assert two.status_code == 422
    in_session = await c.post(
        f"{PREFIX}/schedules", headers=h,
        json={"agent": "vera-agent", "prompt": "p", "interval_seconds": 600, "in_session": True},
    )
    assert in_session.status_code == 422 and "in_session" in in_session.json()["detail"]


# --------------------------------------------------------------- bg


async def _finished(c, h, task_id: str) -> dict:
    for _ in range(200):
        shown = (await c.get(f"{PREFIX}/bg/{task_id}", headers=h)).json()
        if shown["status"] != "running":
            return shown
        await asyncio.sleep(0.05)
    raise AssertionError("task never finished")


async def test_a_bg_task_carries_its_sessions_octo_identity(world):
    """A command a task runs is the same caller as its session (§7.4): it has
    a bearer for that session, the server's address, and `octox` on PATH."""
    c, vera = world["c"], world["vera"]
    h = _as(vera["session_token"])
    r = await c.post(
        f"{PREFIX}/bg", headers=h,
        json={
            "command": 'printf "%s\\n%s\\n" "$OCTO_API_BASE" "$OCTO_TOKEN"; command -v octox',
            "description": "who am I",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["session_id"] == vera["session"].id
    shown = await _finished(c, h, r.json()["id"])
    base, token, octo = shown["stdout"].strip().splitlines()
    assert base.startswith("http://127.0.0.1:")
    me = (await c.get(f"{PREFIX}/whoami", headers=_as(token))).json()
    assert me["session_id"] == vera["session"].id
    assert octo.endswith("/server/octo/bin/octox")


async def test_a_session_runs_and_cancels_bg_only_in_itself(world):
    c, vera = world["c"], world["vera"]
    h = _as(vera["session_token"])
    other = await c.post(
        f"{PREFIX}/bg", headers=h, json={"command": "true", "session": vera["bare_session"].id}
    )
    assert other.status_code == 404
    by_person = await c.post(
        f"{PREFIX}/bg", headers=_as(vera["token"]),
        json={"command": "sleep 30", "session": vera["bare_session"].id},
    )
    assert by_person.status_code == 201
    tid = by_person.json()["id"]
    assert (await c.post(f"{PREFIX}/bg/{tid}/cancel", headers=h)).status_code == 404
    # Reading it is fine: reads span the account.
    assert (await c.get(f"{PREFIX}/bg/{tid}", headers=h)).status_code == 200
    cancel = await c.post(f"{PREFIX}/bg/{tid}/cancel", headers=_as(vera["token"]))
    assert cancel.json() == {"task_id": tid, "cancelled": True}


async def test_bg_needs_a_session_and_the_bg_tool(world):
    c, vera = world["c"], world["vera"]
    assert (await c.post(f"{PREFIX}/bg", headers=_as(vera["token"]), json={"command": "true"})).status_code == 422
    assert (await c.post(f"{PREFIX}/bg", headers=_as(vera["bare_token"]), json={"command": "true"})).status_code == 403


async def test_bg_output_is_its_end_unless_full(world):
    c, vera = world["c"], world["vera"]
    h = _as(vera["session_token"])
    r = await c.post(f"{PREFIX}/bg", headers=h, json={"command": "seq 1 3000"})
    shown = await _finished(c, h, r.json()["id"])
    assert shown["truncated"] and shown["stdout"].startswith("…") and shown["stdout"].endswith("3000\n")
    full = (await c.get(f"{PREFIX}/bg/{r.json()['id']}", headers=h, params={"full": True})).json()
    assert full["stdout"].startswith("1\n2\n")
    listed = (await c.get(f"{PREFIX}/bg", headers=h)).json()["items"]
    assert [t["id"] for t in listed] == [r.json()["id"]]
    assert "stdout" not in listed[0]


# --------------------------------------------------------------- monitor


def _metrics(rows: list[tuple], samples: list[tuple] = ()) -> None:
    conn = sqlite3.connect(settings.metrics_db_path)
    conn.executemany(
        "INSERT INTO events (ts, kind, session_id, agent_id, backend, duration_ms, ok, error_code, detail) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.executemany("INSERT INTO samples (ts, metric, value, labels) VALUES (?,?,?,?)", samples)
    conn.commit()
    conn.close()


def _http(route: str, ms: float, status: int = 200, long_poll: bool = False, ago: float = 60) -> tuple:
    detail = {"route": route, "method": "GET", **({"long_poll": True} if long_poll else {})}
    return (
        time.time() - ago, "http", None, None, None, ms,
        int(status < 500), str(status) if status >= 400 else None, json.dumps(detail),
    )


async def test_monitor_is_an_admins(world):
    c = world["c"]
    for token in (world["vera"]["token"], world["vera"]["session_token"]):
        r = await c.get(f"{PREFIX}/monitor/server", headers=_as(token))
        assert r.status_code == 403
    me = await c.get(f"{PREFIX}/monitor/server", headers=_as(world["archer"]["session_token"]))
    assert me.status_code == 200
    state = me.json()
    assert state["accounts"] is True and state["passive"] is False
    assert state["uptime_seconds"] >= 0 and state["release"]


async def test_events_filter_and_page(world):
    _metrics([
        _http("/api/sessions", 5),
        _http("/api/sessions/{session_id}", 7, status=404),
        _http("/mcp/bg/mcp", 3, status=400),
        _http("/api/sessions/{session_id}/questions/{question_id}/answer", 90000, long_poll=True),
        _http("/api/old", 5, ago=3 * 86400),
        (time.time() - 30, "turn", "s1", "a1", "claude-code", 20000, 1, None, None),
    ])
    c, h = world["c"], _as(world["archer"]["token"])
    url = f"{PREFIX}/monitor/events"
    every = (await c.get(url, headers=h)).json()["items"]
    assert len(every) == 5  # the 3-day-old one is outside 24h
    failed = (await c.get(url, headers=h, params={"failed": True, "exclude_route": "/mcp/*"})).json()["items"]
    assert [e["detail"]["route"] for e in failed] == ["/api/sessions/{session_id}"]
    assert failed[0]["error_code"] == "404" and failed[0]["ok"] is True
    no_lp = (await c.get(url, headers=h, params={"kind": "http", "long_poll": False})).json()["items"]
    assert all("long_poll" not in e["detail"] for e in no_lp) and len(no_lp) == 3
    turns = (await c.get(url, headers=h, params={"kind": "turn"})).json()["items"]
    assert turns[0]["backend"] == "claude-code" and turns[0]["detail"] is None
    week = (await c.get(url, headers=h, params={"window": "7d"})).json()["items"]
    assert len(week) == 6

    ids: list[int] = []
    cursor = None
    while True:
        page = (await c.get(url, headers=h, params={"limit": 2, **({"cursor": cursor} if cursor else {})})).json()
        ids += [e["id"] for e in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert ids == sorted(ids, reverse=True) and len(ids) == 5


async def test_samples_and_a_bad_window(world):
    now = time.time()
    _metrics([], [(now - 120, "server_pss_mb", 180.0, None), (now - 60, "server_pss_mb", 185.5, None),
                  (now - 60, "db_wal_mb", 4.0, json.dumps({"db": "app"}))])
    c, h = world["c"], _as(world["archer"]["token"])
    pss = (await c.get(f"{PREFIX}/monitor/samples", headers=h, params={"metric": "server_pss_mb"})).json()
    assert [s["value"] for s in pss["items"]] == [185.5, 180.0]
    wal = (await c.get(f"{PREFIX}/monitor/samples", headers=h, params={"metric": "db_wal_mb"})).json()
    assert wal["items"][0]["labels"] == {"db": "app"}
    bad = await c.get(f"{PREFIX}/monitor/samples", headers=h, params={"window": "24 h"})
    assert bad.status_code == 422 and "24h" in bad.json()["detail"]


async def test_the_latency_report_leaves_out_long_polls(world):
    _metrics([_http("/api/a", ms) for ms in (1, 2, 3, 4, 100)]
             + [_http("/api/q", 90000, long_poll=True)])
    c, h = world["c"], _as(world["archer"]["token"])
    rows = (await c.get(f"{PREFIX}/monitor/reports/latency", headers=h)).json()["rows"]
    overall = rows[0]
    assert overall["route"] == "(all)" and overall["n"] == 5 and overall["max_ms"] == 100
    assert {r["route"] for r in rows[1:]} == {"/api/a"}
    assert (await c.get(f"{PREFIX}/monitor/reports/nope", headers=h)).status_code == 404
    over = (await c.get(f"{PREFIX}/monitor/overview", headers=h)).json()
    assert over["window"] == "24h" and over["counts"][0]["kind"] == "http"


async def test_logs_are_the_servers_own_filtered(world, caplog):
    caplog.set_level(logging.INFO, logger="server.scheduler")
    log_buffer.clear()
    log = logging.getLogger("server.scheduler")
    log.info("job fired")
    log.warning("Run time of job was missed by 0:01:02")
    logging.getLogger("other").error("boom with Bearer abc.def.ghi")
    c, h = world["c"], _as(world["archer"]["token"])
    url = f"{PREFIX}/monitor/logs"
    warn = (await c.get(url, headers=h, params={"level": "warning"})).json()
    assert [r["level"] for r in warn["items"]] == ["WARNING", "ERROR"]
    assert "Bearer [redacted]" in warn["items"][1]["message"]
    missed = (await c.get(url, headers=h, params={"contains": "MISSED BY"})).json()["items"]
    assert len(missed) == 1 and missed[0]["logger"] == "server.scheduler"
    sched = (await c.get(url, headers=h, params={"logger": "server.scheduler"})).json()["items"]
    assert [r["message"] for r in sched][:1] == ["job fired"]
    after = (await c.get(url, headers=h, params={"after": sched[0]["seq"], "logger": "server.scheduler"})).json()
    assert [r["message"] for r in after["items"]] == ["Run time of job was missed by 0:01:02"]
    assert (await c.get(url, headers=h, params={"level": "loud"})).status_code == 422


def test_the_log_buffer_is_bounded_redacts_and_skips_the_access_log():
    buf = LogBuffer(capacity=3)
    root = logging.getLogger("buffer-test")
    root.addHandler(buf)
    root.setLevel(logging.INFO)
    try:
        for i in range(5):
            root.info("line %d", i)
        root.info("GET /api/x?token=s3cret&a=1 200")
        logging.getLogger("uvicorn.access").addHandler(buf)
        logging.getLogger("uvicorn.access").info("not kept")
    finally:
        root.removeHandler(buf)
        logging.getLogger("uvicorn.access").removeHandler(buf)
    records, more = buf.query()
    assert [r.message for r in records][:2] == ["line 3", "line 4"]
    assert "s3cret" not in records[-1].message and "token=[redacted]" in records[-1].message
    assert not more
    newest, more = buf.query(limit=1)
    assert len(newest) == 1 and more
