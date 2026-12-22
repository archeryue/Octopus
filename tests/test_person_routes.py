"""Who may use the person's own routes (octo-cli.md §8.11, `server/person_routes.py`).

Archer, 2026-12-13: everything the person can do in Octopus, an Agent should be
able to do too — except signing in. An Agent with 'Act for you in Octopus'
calls the web app's routes through `octox api`, as its person; every other
agent bearer is refused there, which closes what was open before: any Agent
could change any Agent's capabilities, its own included.

The sweep runs the gate itself over every route the app has, so a route added
later is judged without anyone remembering to list it.
"""
# ruff: noqa: F811  (`client` is a fixture, used by name)

from __future__ import annotations

import io
import zipfile

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from server import person_routes
from server.agent_manager import AgentManager
from server.applications import application_manager
from server.capabilities import (
    ACT_FOR_YOU,
    CAPABILITIES,
    DEFAULT_CAPABILITIES,
)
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
    monkeypatch.setattr(settings, "skills_dir", str(tmp_path / "skills"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(application_manager)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        mgr = AgentManager(db)
        actor = await mgr.create_agent(name="Actor", capabilities=["bg", ACT_FOR_YOU], user_id=None)
        # An Agent its person switched `act_for_you` off for: since every
        # capability is on by default (octo-cli.md §8.14), the gate holds for
        # the ones a person turned it off on.
        plain = await mgr.create_agent(
            name="Plain", user_id=None,
            capabilities=[c for c in DEFAULT_CAPABILITIES if c != ACT_FOR_YOU],
        )
        doctor = await mgr.create_agent(name="Doctor", user_id=None)
        s1 = await session_manager.create_session(agent_id=actor["id"], name="act", working_dir=str(tmp_path))
        s2 = await session_manager.create_session(agent_id=plain["id"], name="plain", working_dir=str(tmp_path))
        c.db, c.actor, c.plain, c.doctor, c.tmp = db, actor, plain, doctor, tmp_path  # type: ignore[attr-defined]
        c.actor_bearer = mint(s1.id, None, None)  # type: ignore[attr-defined]
        c.plain_bearer = mint(s2.id, None, None)  # type: ignore[attr-defined]
        c.installation_bearer = mint(s2.id, "inst-1", None)  # type: ignore[attr-defined]
        yield c
    application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


# ---------------------------------------------------------------- the capability


def test_acting_for_the_person_is_every_agents_until_switched_off():
    """On by default (Archer, 2026-12-22; octo-cli.md §8.14); what stays the
    person's alone is held by `PERSON_ONLY`, not by a capability."""
    assert ACT_FOR_YOU in CAPABILITIES and ACT_FOR_YOU in DEFAULT_CAPABILITIES


@pytest.mark.asyncio
async def test_octo_acts_for_its_person_once(client):
    octo = await client.db.get_system_agent(user_id=None)
    assert ACT_FOR_YOU in octo["capabilities"]


# ---------------------------------------------------------------- the sweep


def _person_routes() -> list[tuple[str, str]]:
    out = []
    for route in app.router.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/") and not route.path.startswith("/api/v1/"):
            out.extend((m, route.path) for m in sorted(route.methods - {"HEAD", "OPTIONS"}))
    return out


def _request(method: str, template: str, bearer: str) -> Request:
    path = template
    for part in template.split("/"):
        if part.startswith("{") and part.endswith("}"):
            path = path.replace(part, "x1", 1)
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {bearer}".encode())],
            "app": app,
        }
    )


@pytest.mark.asyncio
async def test_every_person_route_is_judged_for_every_bearer(client):
    routes = _person_routes()
    assert len(routes) > 100
    for method, template in routes:
        own = person_routes.person_only(method, template)
        # A turn without the capability: never.
        refused = await person_routes.guard(_request(method, template, client.plain_bearer))
        assert refused is not None and refused.status_code == 403, (method, template)
        # Acting for its person: all but what is the person's alone.
        refused = await person_routes.guard(_request(method, template, client.actor_bearer))
        assert (refused is not None) == (own is not None), (method, template)
        # A connector's tools: their own few routes.
        refused = await person_routes.guard(_request(method, template, client.installation_bearer))
        assert (refused is None) == ((method, template) in person_routes.INSTALLATION_ROUTES), (method, template)
        # The person: the gate never judges them.
        assert await person_routes.guard(_request(method, template, "changeme")) is None, (method, template)


def test_every_listed_route_exists():
    """A typo in the lists would leave a route open or a connector broken."""
    routes = set(_person_routes())
    for entry in person_routes.PERSON_ONLY:
        if entry.path.endswith("/{rest}"):
            prefix = entry.path[: -len("{rest}")]
            assert any(p.startswith(prefix) for _m, p in routes), entry
        else:
            assert (entry.method, entry.path) in routes, entry
    for pair in person_routes.INSTALLATION_ROUTES:
        assert pair in routes, pair


def test_what_stays_the_persons_alone():
    """Signing in, secrets, accounts, letting an app in, answers and Confirms."""
    must = [
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/password"),
        ("POST", "/api/auth/invites"),
        ("POST", "/api/credentials"),
        ("POST", "/api/credentials/oauth/start"),
        ("GET", "/api/connectors/{installation_id}/token"),
        ("GET", "/api/connectors/{installation_id}/fields"),
        ("POST", "/api/connectors/mcp"),
        ("POST", "/api/sessions/{session_id}/questions/{question_id}/answer"),
        ("POST", "/api/channels"),
        ("POST", "/api/oauth/requests/{request_id}/allow"),
        ("PUT", "/api/views/{view_id}/trust"),
    ]
    for method, path in must:
        assert person_routes.person_only(method, path) is not None, (method, path)
    # And what an Agent acting for its person does do.
    for method, path in [
        ("PATCH", "/api/agents/{agent_id}"),
        ("POST", "/api/agents/{agent_id}/skills/import/upload"),
        ("POST", "/api/applications/{app_id}/archive"),
        ("PUT", "/api/connectors/{installation_id}/mcp/tools"),
        ("GET", "/api/credentials"),
        ("DELETE", "/api/channels/{channel_id}"),
    ]:
        assert person_routes.person_only(method, path) is None, (method, path)


# ---------------------------------------------------------------- end to end


@pytest.mark.asyncio
async def test_the_hole_is_closed_an_agent_cannot_change_an_agent(client):
    """What any Agent could do before: give itself, or any other, capabilities."""
    c = client
    resp = await c.patch(
        f"/api/agents/{c.plain['id']}",
        json={"capabilities": ["bg", ACT_FOR_YOU]},
        headers={"Authorization": f"Bearer {c.plain_bearer}"},
    )
    assert resp.status_code == 403 and "Act for you in Octopus" in resp.json()["detail"]
    code, _out, err = await run_octo(
        c, c.plain_bearer, "api", "patch", f"/api/agents/{c.doctor['id']}", "--json", '{"capabilities": ["bg"]}'
    )
    assert code == 4 and "Act for you in Octopus" in err
    assert (await c.db.get_agent(c.plain["id"], None))["capabilities"] == [
        cap for cap in DEFAULT_CAPABILITIES if cap != ACT_FOR_YOU
    ]
    # Reading which routes there are is open to any session; calling one is not.
    code, _out, err = await run_octo(c, c.plain_bearer, "api", "routes")
    assert code == 0, err
    # A connector's tools reach their own routes only.
    resp = await c.get("/api/agents", headers={"Authorization": f"Bearer {c.installation_bearer}"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_an_agent_acting_for_its_person_does_what_they_can(client):
    c = client
    code, out, err = await run_octo(c, c.actor_bearer, "api", "routes", "--grep", "/api/agents/{agent_id}")
    assert code == 0, err
    listed = {(r["method"], r["path"]) for r in out["routes"]}
    assert ("PATCH", "/api/agents/{agent_id}") in listed
    assert all(not p.startswith("/api/auth/") for _m, p in listed)
    assert any(e["path"].startswith("/api/auth/") for e in out["person_only"])
    assert "tell them what you did" in out["note"]

    # A route is found by what it sets, not only by its path: a real model
    # asked to turn a capability on searched for "capab" (2026-12-13).
    code, out, err = await run_octo(c, c.actor_bearer, "api", "routes", "--grep", "capab")
    assert code == 0, err
    found = {(r["method"], r["path"]): r["body"] for r in out["routes"]}
    assert "capabilities" in found[("PATCH", "/api/agents/{agent_id}")]

    # Change another Agent's capabilities, as the person would on its page.
    code, out, err = await run_octo(
        c, c.actor_bearer, "api", "patch", f"/api/agents/{c.doctor['id']}", "--json", '{"capabilities": ["bg", "skills"]}'
    )
    assert code == 0, err
    assert out["capabilities"] == ["bg", "skills"]

    # Bring a skill into another Agent's skills from a zip, as its Import does.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("SKILL.md", "---\nname: triage\ndescription: Sort what comes in.\n---\n\nSort it.\n")
    zipped = c.tmp / "triage.zip"
    zipped.write_bytes(buf.getvalue())
    base = f"/api/agents/{c.doctor['id']}/skills"
    code, draft, err = await run_octo(c, c.actor_bearer, "api", "post", f"{base}/import/upload", "--file", f"file={zipped}")
    assert code == 0, err
    code, skill, err = await run_octo(c, c.actor_bearer, "api", "post", f"{base}/import/{draft['draft']}")
    assert code == 0, err
    assert skill["name"] == "triage" and skill["origin"] == "import"
    resp = await c.get(base, headers=HEADERS)
    assert [s["name"] for s in resp.json()["skills"]] == ["triage"]

    # What is the person's alone stays theirs, and says so.
    code, _out, err = await run_octo(c, c.actor_bearer, "api", "post", "/api/credentials", "--json", '{"label": "x"}')
    assert code == 4 and "person's own" in err
    # Which sign-ins there are is not a secret: `test_what_stays_the_persons_alone`
    # and the sweep hold the gate to letting GET /api/credentials through.


@pytest.mark.asyncio
async def test_octox_api_takes_only_the_persons_routes(client):
    c = client
    code, _out, err = await run_octo(c, c.actor_bearer, "api", "get", "/api/v1/agents")
    assert code == 2 and "octox's own commands" in err
    code, _out, err = await run_octo(c, c.actor_bearer, "api", "get", "/health")
    assert code == 2
    code, _out, err = await run_octo(
        c, c.actor_bearer, "api", "post", "/api/agents", "--json", "{}", "--json-file", "/x"
    )
    assert code == 2 and "one body" in err
