"""Links into Applications (docs/plans/apps-in-the-conversation.md §4, §9).

  * `normalize_target` — what a link may point at: a page inside the app,
    never another site, an absolute path, a climb out of the directory, or the
    app's own server prefixes.
  * `octopus.json` — read leniently, live, through the runtime.
  * The routes: the manifest the panel asks for, and the session-scoped pair
    behind `mcp__apps__list` / `open`, including that one account's agent can
    neither see nor link another account's apps.
  * The MCP surface itself, with httpx mocked (as `test_schedule_mcp.py`).
"""

from __future__ import annotations

import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.app_manifest import (
    MAX_MANIFEST_BYTES,
    InvalidTarget,
    normalize_target,
    parse_manifest,
    read_manifest,
)
from server.applications import application_manager as singleton_application_manager
from server.config import settings
from server.database import Database
from server.main import app
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


# --------------------------------------------------------------- targets


@pytest.mark.parametrize(
    "target",
    ["", "#/note/inbox%2Ftoday.md", "?q=octopus", "notes/a.html#top", "page.html?x=http://y"],
)
def test_a_page_inside_the_app_is_a_target(target):
    assert normalize_target(target) == target


def test_surrounding_space_is_not_part_of_a_target():
    assert normalize_target("  #/a  ") == "#/a"


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/",
        "//evil.example/x",
        "/api/sessions",
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<b>x</b>",
        "mailto:a@b.c",
        "http:relative-looking",
        "../other-app/index.html",
        "a/../../x",
        "%2e%2e/other-app/",
        "api/state",
        "agent/chat",
        "api",
        "a\\b",
        "a\nb",
    ],
)
def test_anything_else_is_refused_saying_why(target):
    with pytest.raises(InvalidTarget) as e:
        normalize_target(target)
    assert str(e.value)


# -------------------------------------------------------------- manifest


def test_a_manifest_keeps_its_good_links_and_drops_the_bad():
    m = parse_manifest(
        {
            "links": [
                {"target": "#/note/{path}", "describe": "A note"},
                {"target": "https://elsewhere/"},
                {"nope": 1},
                "#/bare-string",
                {"target": "#/search/{query}", "describe": 7},
            ],
            "navigate": "hash",
        }
    )
    assert [(link.target, link.describe) for link in m.links] == [
        ("#/note/{path}", "A note"),
        ("#/search/{query}", ""),
    ]
    assert m.navigate == "hash"


@pytest.mark.parametrize("raw", [[], "x", None, {"navigate": "teleport"}])
def test_a_manifest_that_is_not_one_is_the_empty_one(raw):
    m = parse_manifest(raw)
    assert (m.links, m.navigate) == ([], None)


@pytest.mark.asyncio
async def test_read_manifest_from_the_app_dir(tmp_path):
    (tmp_path / "octopus.json").write_text(
        json.dumps({"links": [{"target": "#/a/{id}"}], "navigate": "message"})
    )
    m = await read_manifest(None, str(tmp_path))
    assert [link.target for link in m.links] == ["#/a/{id}"]
    assert m.navigate == "message"


@pytest.mark.asyncio
async def test_a_missing_broken_or_oversized_manifest_is_empty(tmp_path):
    assert (await read_manifest(None, str(tmp_path))).links == []
    (tmp_path / "octopus.json").write_text("{not json")
    assert (await read_manifest(None, str(tmp_path))).links == []
    (tmp_path / "octopus.json").write_text(
        json.dumps({"links": [{"target": "#/x"}], "pad": "x" * MAX_MANIFEST_BYTES})
    )
    assert (await read_manifest(None, str(tmp_path))).links == []


@pytest.mark.asyncio
async def test_a_manifest_symlinked_out_of_the_app_is_not_read(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"links": [{"target": "#/leak"}]}))
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    os.symlink(outside, app_dir / "octopus.json")
    assert (await read_manifest(None, str(app_dir))).links == []


# ---------------------------------------------------------------- routes


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        agents = (await c.get("/api/agents", headers=HEADERS)).json()
        c.agent_id = agents[0]["id"]  # type: ignore[attr-defined]
        r = await c.post(
            "/api/sessions", json={"name": "talk", "working_dir": "/tmp"}, headers=HEADERS
        )
        assert r.status_code in (200, 201), r.text
        c.sid = r.json()["id"]  # type: ignore[attr-defined]
        yield c
    singleton_application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


async def _create(c, name: str, manifest: dict | None = None) -> dict:
    r = await c.post(
        "/api/applications",
        json={"name": name, "description": f"{name}, for notes", "agent_id": c.agent_id},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    row = r.json()
    if manifest is not None:
        with open(os.path.join(row["app_dir"], "octopus.json"), "w") as f:
            json.dump(manifest, f)
    return row


SAPPHIRE = {"links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}], "navigate": "hash"}


@pytest.mark.asyncio
async def test_the_panel_reads_an_apps_manifest(client):
    row = await _create(client, "Sapphire", SAPPHIRE)
    r = await client.get(f"/api/applications/{row['id']}/manifest", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {
        "links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}],
        "navigate": "hash",
        "tools": [],
    }
    plain = await _create(client, "Plain")
    assert (await client.get(f"/api/applications/{plain['id']}/manifest", headers=HEADERS)).json() == {
        "links": [],
        "navigate": None,
        "tools": [],
    }
    assert (await client.get("/api/applications/nope/manifest", headers=HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_an_agent_lists_the_live_apps_with_their_pages(client):
    sapphire = await _create(client, "Sapphire", SAPPHIRE)
    plain = await _create(client, "Plain")
    gone = await _create(client, "Gone")
    await client.post(f"/api/applications/{gone['id']}/archive", headers=HEADERS)

    r = await client.get(f"/api/sessions/{client.sid}/apps", headers=HEADERS)
    assert r.status_code == 200
    by_name = {a["name"]: a for a in r.json()}
    assert set(by_name) == {"Sapphire", "Plain"}
    assert by_name["Sapphire"]["id"] == sapphire["id"]
    assert by_name["Sapphire"]["links"] == SAPPHIRE["links"]
    assert by_name["Sapphire"]["description"] == "Sapphire, for notes"
    assert by_name["Plain"]["links"] == []
    assert by_name["Plain"]["status"] == plain["status"]


@pytest.mark.asyncio
async def test_open_answers_a_validated_link(client):
    row = await _create(client, "Sapphire", SAPPHIRE)
    url = f"/api/sessions/{client.sid}/apps/open"

    by_id = await client.post(url, json={"app": row["id"]}, headers=HEADERS)
    assert by_id.json() == {"app": row["id"], "target": "", "title": "Sapphire", "subtitle": None}

    by_name = await client.post(
        url,
        json={"app": " sapphire ", "target": " #/note/inbox%2Ftoday.md ", "title": "Today"},
        headers=HEADERS,
    )
    assert by_name.json() == {
        "app": row["id"],
        "target": "#/note/inbox%2Ftoday.md",
        "title": "Today",
        "subtitle": "Sapphire",
    }


@pytest.mark.asyncio
async def test_open_refuses_what_it_cannot_link_and_says_what_exists(client):
    await _create(client, "Sapphire")
    gone = await _create(client, "Gone")
    await client.post(f"/api/applications/{gone['id']}/archive", headers=HEADERS)
    url = f"/api/sessions/{client.sid}/apps/open"

    missing = await client.post(url, json={"app": "Notion"}, headers=HEADERS)
    assert missing.status_code == 404
    assert "'Sapphire'" in missing.json()["detail"]
    assert "Gone" not in missing.json()["detail"]
    archived = await client.post(url, json={"app": gone["id"]}, headers=HEADERS)
    assert archived.status_code == 404

    bad = await client.post(url, json={"app": "Sapphire", "target": "https://x/"}, headers=HEADERS)
    assert bad.status_code == 422
    assert "relative to the app" in bad.json()["detail"]

    no_session = await client.post(
        "/api/sessions/nope/apps/open", json={"app": "Sapphire"}, headers=HEADERS
    )
    assert no_session.status_code == 404


@pytest.mark.asyncio
async def test_an_agent_cannot_see_or_link_another_accounts_apps(two_accounts, tmp_path, monkeypatch):  # noqa: F811
    ctx = two_accounts
    c, db = ctx["client"], ctx["db"]
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    archers = await singleton_application_manager.create_application(
        name="Archer's notes",
        description="private",
        agent_id=ctx["archer"]["agent"]["id"],
        user_id=ctx["archer"]["user"]["id"],
    )
    vera = {"Authorization": f"Bearer {ctx['vera']['token']}"}
    vera_sid = ctx["vera"]["session"].id
    archer_sid = ctx["archer"]["session"].id
    try:
        listed = await c.get(f"/api/sessions/{vera_sid}/apps", headers=vera)
        assert listed.status_code == 200
        # Only her own: the apps that ship with Octopus, none of Archer's.
        assert sorted(a["name"] for a in listed.json()) == ["AgentBoard", "Artifacts"]
        opened = await c.post(
            f"/api/sessions/{vera_sid}/apps/open", json={"app": archers["id"]}, headers=vera
        )
        assert opened.status_code == 404
        assert "Archer" not in opened.json()["detail"]
        # Nor through Archer's session, nor the manifest route.
        assert (await c.get(f"/api/sessions/{archer_sid}/apps", headers=vera)).status_code == 404
        assert (
            await c.get(f"/api/applications/{archers['id']}/manifest", headers=vera)
        ).status_code == 404
    finally:
        singleton_application_manager.shutdown()


# ------------------------------------------------------------ MCP surface


def _call(tool: str, **kwargs):
    from server.mcp_servers import apps as srv

    fn = getattr(srv, tool)
    try:
        return fn(**kwargs)
    except TypeError:
        return fn.fn(**kwargs)  # type: ignore[attr-defined]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s1")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")


class FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_list_describes_each_app_and_its_pages(env, monkeypatch):
    import httpx

    sent = {}

    def fake_get(url, headers=None, timeout=None):
        sent.update(url=url, headers=headers)
        return FakeResp(
            payload=[
                {"id": "a1", "name": "Sapphire", "description": "Notes vault\nmore", "status": "ready",
                 "links": [{"target": "#/note/{path}", "describe": "A note"}]},
                {"id": "a2", "name": "Board", "description": "", "status": "building", "links": []},
            ]
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    out = _call("list_apps")
    assert sent["url"] == "http://x/api/sessions/s1/apps"
    assert sent["headers"] == {"Authorization": "Bearer t"}
    assert "[a1] Sapphire\n    Notes vault\n    page: #/note/{path} — A note" in out
    assert "[a2] Board (building)" in out
    assert "front page only" in out


def test_list_with_no_apps_says_so(env, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: FakeResp(payload=[]))
    assert _call("list_apps") == "The user has no Applications yet."


def test_open_answers_the_link_as_json_for_the_card(env, monkeypatch):
    import httpx

    sent = {}
    link = {"app": "a1", "target": "#/note/x", "title": "X", "subtitle": "Sapphire"}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, body=json)
        return FakeResp(payload=link)

    monkeypatch.setattr(httpx, "post", fake_post)
    out = _call("open_app", app="Sapphire", target="#/note/x", title="X")
    assert sent["url"] == "http://x/api/sessions/s1/apps/open"
    assert sent["body"] == {"app": "Sapphire", "target": "#/note/x", "title": "X"}
    assert json.loads(out)["link"] == link


def test_open_relays_a_refusal_in_the_routes_words(env, monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **k: FakeResp(422, {"detail": "target must be relative to the app"}),
    )
    out = _call("open_app", app="Sapphire", target="https://x")
    assert out == "Error: couldn't open 'Sapphire': target must be relative to the app"


def test_open_needs_an_app(env):
    assert _call("open_app", app=" ").startswith("Error: `app` is required")


def test_without_a_session_nothing_is_called(monkeypatch):
    for var in ("OCTOPUS_API_BASE", "OCTOPUS_SESSION_ID", "OCTOPUS_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    from server.mcp_servers import _host

    assert _call("list_apps") == _host.NO_SCOPE
    assert _call("open_app", app="x") == _host.NO_SCOPE


@pytest.mark.asyncio
async def test_exposed_tool_names_are_the_short_forms():
    from server.mcp_servers.apps import mcp

    tools = await mcp.list_tools()
    assert {t.name for t in tools} == {"list", "open"}
    assert all((t.description or "").strip() for t in tools)
