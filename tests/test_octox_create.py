"""`octox agents create` and `octox apps create` (octo-cli.md §8.10): an Agent
makes a new Agent or a new application in its person's account (Archer,
2026-12-13: a command line that cannot do either is too weak). Each is a
capability, on until its person switches it off (§8.14); a made Agent can do no more than its maker; an
app is registered only from the asking session's own working directory."""
# ruff: noqa: F811  (`client` is a fixture, used by name)

from __future__ import annotations

import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.applications import application_manager
from server.capabilities import CAPABILITIES, DEFAULT_CAPABILITIES
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_app_links import _octo_capture, run_octo  # noqa: F401  (fixture)

HEADERS = {"Authorization": "Bearer changeme"}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(application_manager)
    started: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        started.append((session_id, prompt))

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    work = tmp_path / "work"
    work.mkdir()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        maker = await AgentManager(db).create_agent(
            name="Maker", capabilities=["bg", "ask", "create_agents", "create_apps"], user_id=None
        )
        # Every capability is on by default (octo-cli.md §8.14); this one's
        # person switched the making ones off.
        plain = await AgentManager(db).create_agent(
            name="Plain",
            capabilities=[k for k in CAPABILITIES if k not in ("create_agents", "create_apps")],
            user_id=None,
        )
        s1 = await session_manager.create_session(agent_id=maker["id"], name="make", working_dir=str(work))
        s2 = await session_manager.create_session(agent_id=plain["id"], name="plain", working_dir=str(work))
        c.db, c.maker, c.plain, c.work, c.started = db, maker, plain, work, started  # type: ignore[attr-defined]
        c.maker_bearer = mint(s1.id, None, None)  # type: ignore[attr-defined]
        c.plain_bearer = mint(s2.id, None, None)  # type: ignore[attr-defined]
        yield c
    application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


# ---------------------------------------------------------------- capabilities


def test_making_agents_and_apps_are_capabilities_on_until_switched_off():
    assert "create_agents" in CAPABILITIES and "create_apps" in CAPABILITIES
    assert "create_agents" in DEFAULT_CAPABILITIES and "create_apps" in DEFAULT_CAPABILITIES


@pytest.mark.asyncio
async def test_octo_may_make_both_once(client):
    octo = await client.db.get_system_agent(user_id=None)
    assert {"create_agents", "create_apps"} <= set(octo["capabilities"])
    # An existing Octo is given them once, and keeps them away if its person
    # takes them.
    await client.db.conn.execute(
        "UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg"]), octo["id"])
    )
    await client.db.conn.execute("DELETE FROM schema_migrations WHERE version = 'migrate:octo_creates'")
    await client.db.conn.commit()
    await client.db._migrate_octo_creates()
    assert (await client.db.get_system_agent(user_id=None))["capabilities"] == ["bg", "create_agents", "create_apps"]
    await client.db.conn.execute(
        "UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg"]), octo["id"])
    )
    await client.db.conn.commit()
    await client.db._migrate_octo_creates()
    assert (await client.db.get_system_agent(user_id=None))["capabilities"] == ["bg"]


@pytest.mark.asyncio
async def test_without_the_capability_neither_is_made(client):
    c = client
    code, _, err = await run_octo(c, c.plain_bearer, "agents", "create", "Nope")
    assert code == 4, err
    (c.work / "site").mkdir()
    (c.work / "site" / "index.html").write_text("<h1>hi</h1>")
    code, _, err = await run_octo(c, c.plain_bearer, "apps", "create", "Nope", "--description", "x", "--from", "site")
    assert code == 4, err


# ---------------------------------------------------------------- agents


@pytest.mark.asyncio
async def test_an_agent_makes_an_agent_that_can_do_no_more_than_itself(client, tmp_path):
    c = client
    prompt = tmp_path / "prompt.md"
    prompt.write_text("You keep the family's calendar.")
    code, out, err = await run_octo(
        c, c.maker_bearer, "agents", "create", "Calendar",
        "--description", "The family calendar", "--instructions-file", str(prompt), "--avatar", "📅",
    )
    assert code == 0, err
    made = out["agent"]
    assert made["name"] == "Calendar" and made["description"] == "The family calendar"
    assert made["system_prompt"] == "You keep the family's calendar." and made["avatar"] == "📅"
    # A new Agent's capabilities: every one by default, cut to its maker's.
    assert made["capabilities"] == ["bg", "ask", "create_agents", "create_apps"]
    assert made["backend"] == c.maker["backend"]
    assert "card" in out["note"] and "undo" in out["note"]
    # It is the account's, listed with the rest.
    names = [a["name"] for a in (await c.get("/api/agents", headers=HEADERS)).json()]
    assert "Calendar" in names
    # Asking for more than the maker has is refused, saying what.
    code, _, err = await run_octo(c, c.maker_bearer, "agents", "create", "Scheduler", "--capability", "schedule")
    assert code == 4 and "schedule" in err
    # Within what it has, it may grant the making ones too.
    code, out, _ = await run_octo(c, c.maker_bearer, "agents", "create", "Builder", "--capability", "create_apps")
    assert code == 0 and out["agent"]["capabilities"] == ["create_apps"]
    # A name is one per account.
    code, _, err = await run_octo(c, c.maker_bearer, "agents", "create", "Calendar")
    assert code != 0


@pytest.mark.asyncio
async def test_a_new_agent_is_announced_to_the_browser(client):
    c = client
    heard: list[dict] = []

    async def listen(msg: dict) -> None:
        heard.append(msg)

    session_manager.on_broadcast("test-create", listen)
    try:
        code, out, _ = await run_octo(c, c.maker_bearer, "agents", "create", "Announced")
        assert code == 0
    finally:
        session_manager.remove_broadcast("test-create")
    assert any(m.get("type") == "agent_created" and m["agent"]["name"] == "Announced" for m in heard)


# ---------------------------------------------------------------- apps


@pytest.mark.asyncio
async def test_an_agent_registers_an_app_it_wrote(client):
    c = client
    site = c.work / "shape"
    (site / "assets").mkdir(parents=True)
    (site / "index.html").write_text("<!doctype html><title>Shape</title>")
    (site / "assets" / "app.js").write_text("console.log('shape')")
    code, out, err = await run_octo(
        c, c.maker_bearer, "apps", "create", "Shape", "--description", "Weight trend", "--from", "shape", "--icon", "📉",
    )
    assert code == 0, err
    application = out["application"]
    assert application["name"] == "Shape" and application["status"] == "ready" and application["icon"] == "📉"
    assert application["agent_id"] == c.maker["id"] and out["backend"] is False
    assert out["link"] == {"app": application["id"], "target": "", "title": "Shape"}
    # Copied, so the app does not change when the directory does.
    row = await c.db.get_application(application["id"], user_id=None)
    assert row["app_dir"] != str(site)
    assert open(os.path.join(row["app_dir"], "assets", "app.js")).read() == "console.log('shape')"
    # It is served, and has a build session for later changes, with no turn run.
    served = await c.get(f"/apps/{application['id']}/", headers=HEADERS)
    assert served.status_code == 200 and "Shape" in served.text
    assert row["session_id"] and c.started == []
    # It says so when it has a backend.
    (c.work / "board").mkdir()
    (c.work / "board" / "index.html").write_text("<h1>board</h1>")
    start = c.work / "board" / "start.sh"
    start.write_text("#!/bin/sh\nexec python3 -m http.server $PORT\n")
    start.chmod(0o755)
    code, out, _ = await run_octo(c, c.maker_bearer, "apps", "create", "Board", "--description", "b", "--from", "board")
    assert code == 0 and out["backend"] is True and "start.sh" in out["note"]


@pytest.mark.asyncio
async def test_an_app_is_made_only_from_the_sessions_own_work(client, tmp_path):
    c = client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "index.html").write_text("not yours")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "create", "Out", "--description", "x", "--from", str(outside))
    assert code == 4 and "outside" in err
    # A link inside that points out is followed, and refused the same way.
    os.symlink(outside, c.work / "sneaky")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "create", "Sneaky", "--description", "x", "--from", "sneaky")
    assert code == 4 and "outside" in err
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "create", "Missing", "--description", "x", "--from", "nope")
    assert code != 0
    # No entry page: made, and said to be one that cannot be opened.
    (c.work / "bare").mkdir()
    (c.work / "bare" / "notes.txt").write_text("x")
    code, out, _ = await run_octo(c, c.maker_bearer, "apps", "create", "Bare", "--description", "x", "--from", "bare")
    assert code == 0 and out["application"]["status"] == "failed" and "cannot be opened" in out["note"]


@pytest.mark.asyncio
async def test_an_app_built_from_a_brief_is_built_as_the_page_builds_one(client):
    c = client
    code, out, err = await run_octo(
        c, c.maker_bearer, "apps", "create", "Habits", "--description", "Track habits", "--brief", "A page of checkboxes",
    )
    assert code == 0, err
    assert out["application"]["status"] == "building"
    [(session_id, prompt)] = c.started
    assert "A page of checkboxes" in prompt
    row = await c.db.get_application(out["application"]["id"], user_id=None)
    assert row["session_id"] == session_id and row["agent_id"] == c.maker["id"]


@pytest.mark.asyncio
async def test_one_way_to_make_an_app_at_a_time(client):
    c = client
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "create", "Both", "--description", "x")
    assert code == 2 and "--from" in err
    (c.work / "x").mkdir()
    code, _, err = await run_octo(
        c, c.maker_bearer, "apps", "create", "Both", "--description", "x", "--from", "x", "--brief", "y"
    )
    assert code == 2
