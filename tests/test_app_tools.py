"""App tools and live cards (docs/plans/app-tools-and-cards.md).

  * The manifest's `tools`: what a tool may be, read leniently.
  * Naming: `<app>__<tool>`, the qualified name `octox apps tools` shows,
    unique within an account and stable when another app is added (and still
    inside the 64 characters an MCP tool name had, for older transcripts).
  * The card vocabulary: closed, capped, targets inside the app, images the
    app's own files; a card's shape is fixed by its first version.
  * The call route (`POST /api/v1/apps/{app}/tools/{tool}`, what `octox apps
    call` runs) against a **real backend** in a real subprocess — a stub
    would prove the routing and none of the contract: arguments validated
    against the declared schema, the scoped token and card id delivered, a
    card written and returned, a bad card dropped while the text goes
    through, and every way a backend can fail said in words.
  * Updates: the version is the lock (409), the shape is fixed (422), the
    card is the app's alone (404), each write broadcast, and the snapshot.
  * `octox apps tools` / `call`: an app's tools listed and run from inside a
    turn, by the app's name, id or key and the tool's own or qualified name;
    running one is the `apps` capability, for the session's own conversation
    and only while it is live.
  * Tenant isolation: one account's agent can neither see, call nor update
    another's.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from server import app_tools
from server.agent_manager import AgentManager
from server.app_backends import backend_supervisor, script_env
from server.app_manifest import MAX_TOOLS, parse_manifest, parse_tool
from server.app_tools import (
    APP_KEY_MAX,
    MAX_CARD_BYTES,
    _unique_keys,
    app_key,
    app_tool_manager,
    card_shape,
    parse_card,
    shape_error,
)
from server.applications import app_scope_token
from server.applications import application_manager as singleton_application_manager
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.octo import cli
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_app_links import _as, _octo_capture, run_octo  # noqa: F401  (fixture)
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

SEARCH_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string", "minLength": 1}},
    "required": ["query"],
    "additionalProperties": False,
}


def _tool(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "description": f"The {name} tool.", "endpoint": "api/tools", **extra}


# ---------------------------------------------------------------- manifest


def test_a_tool_is_a_name_a_description_a_schema_and_an_endpoint():
    t = parse_tool(_tool("search_notes", input_schema=SEARCH_SCHEMA, endpoint="api/tools/search"))
    assert (t.name, t.endpoint) == ("search_notes", "api/tools/search")
    assert t.input_schema == SEARCH_SCHEMA
    # No schema is a tool that takes nothing.
    assert parse_tool(_tool("pull")).input_schema == {"type": "object", "properties": {}}


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ("search", "not an object"),
        (_tool("Search"), "name"),
        (_tool("9lives"), "name"),
        (_tool("x" * 33), "name"),
        ({**_tool("a"), "description": "  "}, "description"),
        ({**_tool("a"), "description": "x" * 1025}, "description"),
        (_tool("a", input_schema={"type": "array"}), '"type": "object"'),
        (_tool("a", input_schema={"type": "object", "properties": {"q": {"type": 7}}}), "valid JSON Schema"),
        (
            _tool("a", input_schema={"type": "object", "description": "x" * 9000}),
            "bytes",
        ),
        (_tool("a", endpoint="tools"), "under api/"),
        (_tool("a", endpoint="api/"), "under api/"),
        (_tool("a", endpoint="/api/tools"), "relative"),
        (_tool("a", endpoint="https://evil.example/api/x"), "relative"),
        (_tool("a", endpoint="api/../index.html"), "under api/"),
        (_tool("a", endpoint="api/%2e%2e/x"), "under api/"),
        (_tool("a", endpoint="api/tools?x=1"), "query"),
        ({k: v for k, v in _tool("a").items() if k != "endpoint"}, "endpoint"),
    ],
)
def test_a_tool_that_is_not_one_is_refused_saying_why(entry, why):
    with pytest.raises(ValueError) as e:
        parse_tool(entry)
    assert why in str(e.value)


def test_the_manifest_keeps_its_good_tools_once_each_up_to_the_cap():
    raw = {
        "tools": [_tool("a"), _tool("Bad"), _tool("a"), "nope"]
        + [_tool(f"t{i}") for i in range(MAX_TOOLS + 3)]
    }
    names = [t.name for t in parse_manifest(raw).tools]
    assert names[0] == "a"
    assert len(names) == MAX_TOOLS
    assert len(set(names)) == len(names)


def test_octopus_is_a_reserved_prefix_like_api_and_agent():
    from server.app_manifest import InvalidTarget, normalize_target

    with pytest.raises(InvalidTarget):
        normalize_target("octopus/cards/c_1")


# ------------------------------------------------------------------ naming


def test_an_apps_key_is_its_directory_slug_lowered_and_cut():
    assert app_key({"id": "1", "app_dir": "/a/My-Sapphire.App"}) == "my_sapphire_app"
    assert app_key({"id": "1", "app_dir": "/a/2048"}) == "app_2048"
    long = app_key({"id": "1", "app_dir": "/a/" + "very-long-application-name-indeed"})
    assert len(long) <= APP_KEY_MAX and not long.endswith("_")
    # 11 for `mcp__apps__`, the key, 2 for `__`, 32 for the longest tool name.
    assert len("mcp__apps__") + APP_KEY_MAX + 2 + 32 <= 64


def test_keys_are_unique_and_the_older_app_keeps_the_bare_one():
    rows = [
        {"id": "new", "app_dir": "/b/notes", "created_at": "2026-12-02"},
        {"id": "old", "app_dir": "/a/notes", "created_at": "2026-12-01"},
        {"id": "third", "app_dir": "/c/Notes", "created_at": "2026-12-03"},
    ]
    assert _unique_keys(rows) == {"old": "notes", "new": "notes_2", "third": "notes_3"}
    # Adding an app never renames an existing one's tools.
    assert _unique_keys(rows[:2]) == {"old": "notes", "new": "notes_2"}


# ------------------------------------------------------------------- cards


LIST_CARD = {
    "layout": "list",
    "title": "Notes matching octopus",
    "subtitle": "2 of 9",
    "status": {"label": "Done", "tone": "ok"},
    "items": [{"title": "Roadmap", "target": "#/note/roadmap.md"}, {"title": "Ideas"}],
    "actions": [{"label": "Summarize", "send": "Summarize these."}],
}


def test_a_card_is_the_closed_vocabulary():
    card = parse_card(LIST_CARD)
    assert card.items[0].target == "#/note/roadmap.md"
    assert card_shape(card) == {"layout": "list", "rows": 2, "fields": 0, "actions": True}


def test_an_item_may_send_instead_of_open():
    card = parse_card({"layout": "list", "title": "To-dos", "items": [
        {"title": "☐ Whole Foods", "send": "Mark done: Whole Foods"},
        {"title": "Roadmap", "target": "#/note/roadmap.md"},
        {"title": "inert"},
    ]})
    assert [(i.target, i.send) for i in card.items] == [
        (None, "Mark done: Whole Foods"), ("#/note/roadmap.md", None), (None, None)]
    assert card_shape(card)["rows"] == 3


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        ({"layout": "grid", "title": "x"}, "layout"),
        ({"layout": "list", "title": "x", "html": "<b>"}, "html"),
        ({"layout": "list", "title": "x" * 121}, "title"),
        ({"layout": "summary", "title": "x", "items": [{"title": "a"}]}, ""),
        ({"layout": "list", "title": "x", "items": [{"title": "a"}] * 6}, ""),
        ({"layout": "summary", "title": "x", "fields": [{"label": "a", "value": "b"}] * 7}, ""),
        ({"layout": "list", "title": "x", "items": [{"title": "a", "target": "https://evil.example/"}]}, "items.0.target"),
        ({"layout": "list", "title": "x", "actions": [{"label": "Go", "open": "../other/"}]}, "actions.0.open"),
        ({"layout": "list", "title": "x", "actions": [{"label": "Go"}]}, ""),
        ({"layout": "list", "title": "x", "actions": [{"label": "Go", "open": "#/a", "send": "x"}]}, ""),
        ({"layout": "list", "title": "x", "items": [{"title": "a", "target": "#/a", "send": "x"}]}, "not both"),
        ({"layout": "list", "title": "x", "items": [{"title": "a", "send": ""}]}, "items.0.send"),
        ({"layout": "list", "title": "x", "actions": [{"label": "a", "open": ""}] * 4}, ""),
        ({"layout": "media", "title": "x", "image": "https://tracker.example/p.gif"}, "image"),
        ({"layout": "media", "title": "x", "image": "thumb.png?u=1"}, "image"),
        ({"layout": "media", "title": "x", "image": "#/x"}, "image"),
        ({"layout": "progress", "title": "x", "progress": {"value": 1.5, "label": ""}}, "progress"),
        ({"layout": "list", "title": "x", "subtitle": "y" * 5000}, "bytes"),
    ],
)
def test_a_card_that_is_not_one_is_refused_saying_where(raw, why):
    with pytest.raises(ValueError) as e:
        parse_card(raw)
    assert why in str(e.value)


def test_the_whole_card_is_capped():
    items = [{"title": "t" * 200, "subtitle": "s" * 200, "target": "#/" + "x" * 1000}] * 5
    raw = {"layout": "list", "title": "x", "items": items}
    assert len(json.dumps(raw)) > MAX_CARD_BYTES
    with pytest.raises(ValueError, match="bytes"):
        parse_card(raw)


def test_a_card_keeps_its_shape():
    shape = card_shape(parse_card(LIST_CARD))
    fewer = parse_card({**LIST_CARD, "items": LIST_CARD["items"][:1]})
    assert shape_error(fewer, shape) is None  # a list may show fewer than it reserved
    more = parse_card({**LIST_CARD, "items": LIST_CARD["items"] * 2})
    assert "rows" in (shape_error(more, shape) or "")
    other = parse_card({"layout": "summary", "title": "x"})
    assert "layout" in (shape_error(other, shape) or "")
    bare = parse_card({k: v for k, v in LIST_CARD.items() if k != "actions"})
    assert "actions" in (shape_error(bare, shape) or "")
    summary = card_shape(parse_card({"layout": "summary", "title": "x", "fields": [{"label": "a", "value": "1"}]}))
    two = parse_card({"layout": "summary", "title": "x", "fields": [{"label": "a", "value": "1"}] * 2})
    assert "fields" in (shape_error(two, summary) or "")


# ------------------------------------------------------- a real backend

# The backend under test: a real HTTP server in a real subprocess, started by
# Octopus from the app's start.sh. One endpoint, which does what the tool's
# name says.
BACKEND = r'''
import json, os, time
from http.server import BaseHTTPRequestHandler, HTTPServer

LIST = {
    "layout": "list", "title": "Matches", "subtitle": "2 of 9",
    "items": [{"title": "Roadmap", "target": "#/note/roadmap.md"}, {"title": "Ideas"}],
    "actions": [{"label": "Summarize", "send": "Summarize these."}],
}

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        tool, args = req["tool"], req["arguments"]
        status, ctype, body = 200, "application/json", None
        if tool == "search":
            body = {"text": "found " + args["query"], "card": LIST}
        elif tool == "echo":
            body = {"text": json.dumps({
                "request": req,
                "token": self.headers.get("x-octopus-app-token"),
                "cards_api": os.environ.get("OCTOPUS_CARDS_API"),
            })}
        elif tool == "badcard":
            body = {"text": "made a thumbnail",
                    "card": {"layout": "media", "title": "x", "image": "https://evil.example/t.png"}}
        elif tool == "boom":
            status, body = 500, {"error": "kaput"}
        elif tool == "notjson":
            ctype, body = "text/plain", "hello"
        elif tool == "notext":
            body = {"card": LIST}
        elif tool == "slow":
            time.sleep(3)
            body = {"text": "late"}
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''

TOOLS = [
    _tool("search", input_schema=SEARCH_SCHEMA),
    _tool("echo", input_schema={"type": "object", "properties": {"n": {"type": "integer"}}}),
    _tool("badcard"),
    _tool("boom"),
    _tool("notjson"),
    _tool("notext"),
    _tool("slow"),
]


def _script(app_dir: str, name: str, body: str) -> None:
    path = Path(app_dir) / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _give_backend(app_dir: str) -> None:
    os.makedirs(app_dir + ".runtime", exist_ok=True)
    Path(app_dir + ".runtime", "serve.py").write_text(BACKEND)
    _script(app_dir, "start.sh", '#!/usr/bin/env bash\nexec python3 "$APP_RUNTIME_DIR/serve.py"\n')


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
    app_tool_manager.bind(db=db, session_mgr=session_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    frames: list[dict] = []

    async def capture(message: dict) -> None:
        frames.append(message)

    session_manager.on_broadcast("test-app-tools", capture)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        agents = (await c.get("/api/agents", headers=HEADERS)).json()
        c.agent_id = agents[0]["id"]  # type: ignore[attr-defined]
        r = await c.post("/api/sessions", json={"name": "talk", "working_dir": "/tmp"}, headers=HEADERS)
        assert r.status_code in (200, 201), r.text
        c.sid = r.json()["id"]  # type: ignore[attr-defined]
        # The session's own bearer, as `octox` inside its turns carries it.
        c.bearer = mint(c.sid, None, None)  # type: ignore[attr-defined]
        c.session = _as(c.bearer)  # type: ignore[attr-defined]
        c.db = db  # type: ignore[attr-defined]
        c.frames = frames  # type: ignore[attr-defined]
        try:
            yield c
        finally:
            await backend_supervisor.stop_all()
    session_manager.remove_broadcast("test-app-tools")
    singleton_application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


async def _create(c, name: str, *, tools: list | None = None, backend: bool = True) -> dict:
    r = await c.post(
        "/api/applications",
        json={"name": name, "description": f"{name}, for notes", "agent_id": c.agent_id},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    row = r.json()
    Path(row["app_dir"], "index.html").write_text("<html>ui</html>")
    Path(row["app_dir"], "octopus.json").write_text(json.dumps({"tools": TOOLS if tools is None else tools}))
    if backend:
        _give_backend(row["app_dir"])
    return row


async def _call(c, app_ref: str, tool: str, arguments: dict | None = None):
    """What `octox apps call` sends from inside the session's turn."""
    return await c.post(
        f"/api/v1/apps/{app_ref}/tools/{tool}",
        json={"arguments": arguments or {}},
        headers=c.session,
    )


def _card_frames(c) -> list[dict]:
    return [f for f in c.frames if f.get("type") == "app_card_updated"]


@pytest.mark.asyncio
async def test_an_agent_sees_each_apps_tools_under_its_full_name(client):
    notes = await _create(client, "Notes")
    await _create(client, "Static", backend=False)  # declares tools, nothing to run them
    gone = await _create(client, "Gone")
    await client.post(f"/api/applications/{gone['id']}/archive", headers=HEADERS)

    r = await client.get("/api/v1/apps", headers=client.session)
    assert r.status_code == 200
    by_name = {a["name"]: a for a in r.json()}
    assert "Gone" not in by_name
    assert by_name["Static"]["tools"] == []
    tools = {t["name"]: t for t in by_name["Notes"]["tools"]}
    assert set(tools) == {t["name"] for t in TOOLS}
    key = Path(notes["app_dir"]).name
    assert tools["search"]["qualified"] == f"{key}__search"
    assert tools["search"]["input_schema"] == SEARCH_SCHEMA
    # One app's, as `octox apps tools <app>` asks for them.
    one = await client.get("/api/v1/apps/Notes/tools", headers=client.session)
    assert one.status_code == 200
    assert [t["qualified"] for t in one.json()] == [f"{key}__{t['name']}" for t in TOOLS]
    assert (await client.get("/api/v1/apps/Static/tools", headers=client.session)).json() == []
    assert (await client.get("/api/v1/apps/Gone/tools", headers=client.session)).status_code == 404


@pytest.mark.asyncio
async def test_a_bundled_app_offers_no_tools():
    """It ships with Octopus and has no backend of its own to run one."""
    from server.app_tools import declared_tools

    assert await declared_tools({"id": "b1", "bundled": "artifacts", "user_id": None}) == []


@pytest.mark.asyncio
async def test_a_call_runs_on_the_backend_and_answers_text_and_a_card(client):
    notes = await _create(client, "Notes")
    r = await _call(client, "Notes", "search", {"query": "octopus"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["text"] == "found octopus"
    card = body["card"]
    assert card["app"] == notes["id"] and card["session_id"] == client.sid
    assert card["tool"] == "search" and card["state"] == "ready" and card["version"] == 1
    assert card["card"]["items"][0]["target"] == "#/note/roadmap.md"
    assert card["shape"] == {"layout": "list", "rows": 2, "fields": 0, "actions": True}

    # Written, broadcast to the session's viewers, and in the snapshot.
    frames = _card_frames(client)
    assert [f["card"]["id"] for f in frames] == [card["id"]]
    assert frames[0]["session_id"] == client.sid
    snap = (await client.get(f"/api/sessions/{client.sid}/cards", headers=HEADERS)).json()
    assert [(s["id"], s["version"]) for s in snap] == [(card["id"], 1)]

    # The same tool by its qualified name, the app by its id — or by its key,
    # the `<app>` of a qualified name.
    key = Path(notes["app_dir"]).name
    again = await _call(client, notes["id"], f"{key}__search", {"query": "x"})
    assert again.status_code == 200 and again.json()["text"] == "found x"
    by_key = await _call(client, key, "search", {"query": "y"})
    assert by_key.status_code == 200 and by_key.json()["text"] == "found y"


@pytest.mark.asyncio
async def test_the_backend_gets_the_arguments_the_card_id_and_its_token(client):
    notes = await _create(client, "Notes")
    r = await _call(client, "Notes", "echo", {"n": 3})
    assert r.status_code == 200, r.text
    said = json.loads(r.json()["text"])
    req = said["request"]
    assert req["tool"] == "echo" and req["arguments"] == {"n": 3}
    assert req["session_id"] == client.sid
    assert req["card_id"].startswith("c_") and len(req["card_id"]) == 14
    assert said["token"] == app_scope_token(notes["id"])
    assert said["cards_api"].endswith(f"/apps/{notes['id']}/octopus/cards")
    # Text alone: no card, and no row left behind for one.
    assert r.json()["card"] is None
    assert await client.db.get_app_card(req["card_id"]) is None


@pytest.mark.asyncio
async def test_arguments_are_checked_against_the_declared_schema(client):
    await _create(client, "Notes")
    for args, said in [({}, "query"), ({"query": ""}, "query"), ({"query": "a", "x": 1}, "x")]:
        r = await _call(client, "Notes", "search", args)
        assert r.status_code == 422
        assert "input_schema" in r.json()["detail"] and said in r.json()["detail"]
    assert await client.db.list_app_cards(client.sid) == []


@pytest.mark.asyncio
async def test_a_bad_card_is_dropped_and_the_text_still_goes_through(client):
    await _create(client, "Notes")
    r = await _call(client, "Notes", "badcard")
    assert r.status_code == 200
    assert r.json()["card"] is None
    assert r.json()["text"].startswith("made a thumbnail")
    assert "could not be shown" in r.json()["text"] and "image" in r.json()["text"]
    assert _card_frames(client) == []


@pytest.mark.asyncio
async def test_every_way_a_backend_fails_is_said_in_words(client, monkeypatch):
    await _create(client, "Notes")
    for tool, status, said in [
        ("boom", 502, "500"),
        ("notjson", 502, "isn't JSON"),
        ("notext", 502, '"text"'),
    ]:
        r = await _call(client, "Notes", tool)
        assert r.status_code == status, (tool, r.text)
        assert said in r.json()["detail"]
    monkeypatch.setattr(app_tools, "CALL_TIMEOUT", app_tools.httpx.Timeout(5.0, read=0.5))
    slow = await _call(client, "Notes", "slow")
    assert slow.status_code == 504 and "took longer" in slow.json()["detail"]
    assert await client.db.list_app_cards(client.sid) == []


@pytest.mark.asyncio
async def test_an_unknown_tool_or_a_backend_that_will_not_start(client):
    await _create(client, "Notes")
    missing = await _call(client, "Notes", "nope")
    assert missing.status_code == 404
    assert "'nope'" in missing.json()["detail"] and "search" in missing.json()["detail"]
    no_app = await _call(client, "Notion", "search", {"query": "x"})
    assert no_app.status_code == 404 and "'Notes'" in no_app.json()["detail"]

    broken = await _create(client, "Broken")
    _script(broken["app_dir"], "start.sh", "#!/bin/sh\necho 'no python here' >&2\nexit 3\n")
    r = await _call(client, "Broken", "search", {"query": "x"})
    assert r.status_code == 503 and "backend isn't running" in r.json()["detail"]


# ----------------------------------------------------------------- updates


async def _a_card(c) -> tuple[dict, dict]:
    notes = await _create(c, "Notes")
    r = await _call(c, "Notes", "search", {"query": "octopus"})
    assert r.status_code == 200, r.text
    return notes, r.json()["card"]


def _as_app(app_id: str) -> dict:
    return {"X-Octopus-App-Token": app_scope_token(app_id)}


@pytest.mark.asyncio
async def test_the_app_updates_its_card_one_version_at_a_time(client):
    notes, card = await _a_card(client)
    url = f"/apps/{notes['id']}/octopus/cards/{card['id']}"
    newer = {**LIST_CARD, "title": "Still matching", "items": LIST_CARD["items"][:1]}
    r = await client.put(url, json={"card": newer, "version": 2}, headers=_as_app(notes["id"]))
    assert r.status_code == 200, r.text
    assert (r.json()["version"], r.json()["card"]["title"]) == (2, "Still matching")
    # The shape stays what the first version fixed.
    assert r.json()["shape"]["rows"] == 2

    stale = await client.put(url, json={"card": newer, "version": 2}, headers=_as_app(notes["id"]))
    assert stale.status_code == 409 and "current version 2" in stale.json()["detail"]
    skipped = await client.put(url, json={"card": newer, "version": 4}, headers=_as_app(notes["id"]))
    assert skipped.status_code == 409

    # The app's page — the same auth every /apps/{id}/… route takes.
    by_page = await client.put(url, json={"card": newer, "version": 3}, headers=HEADERS)
    assert by_page.status_code == 200 and by_page.json()["version"] == 3

    versions = [f["card"]["version"] for f in _card_frames(client)]
    assert versions == [1, 2, 3]
    snap = (await client.get(f"/api/sessions/{client.sid}/cards", headers=HEADERS)).json()
    assert [(s["id"], s["version"], s["card"]["title"]) for s in snap] == [
        (card["id"], 3, "Still matching")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "slot"),
    [
        ({"layout": "summary", "items": []}, "layout"),
        ({"items": LIST_CARD["items"] * 2}, "rows"),
        ({"actions": []}, "actions"),
    ],
)
async def test_an_update_that_would_move_the_transcript_is_refused(client, change, slot):
    notes, card = await _a_card(client)
    r = await client.put(
        f"/apps/{notes['id']}/octopus/cards/{card['id']}",
        json={"card": {**LIST_CARD, **change}, "version": 2},
        headers=_as_app(notes["id"]),
    )
    assert r.status_code == 422
    assert slot in r.json()["detail"]


@pytest.mark.asyncio
async def test_an_update_must_be_a_card(client):
    notes, card = await _a_card(client)
    r = await client.put(
        f"/apps/{notes['id']}/octopus/cards/{card['id']}",
        json={"card": {**LIST_CARD, "items": [{"title": "a", "target": "https://evil.example"}]}, "version": 2},
        headers=_as_app(notes["id"]),
    )
    assert r.status_code == 422 and "target" in r.json()["detail"]


@pytest.mark.asyncio
async def test_one_app_cannot_touch_another_apps_card(client):
    notes, card = await _a_card(client)
    other = await _create(client, "Other", backend=False)
    body = {"card": LIST_CARD, "version": 2}
    # Its own token, at its own path: the card is not its.
    r = await client.put(f"/apps/{other['id']}/octopus/cards/{card['id']}", json=body, headers=_as_app(other["id"]))
    assert r.status_code == 404
    # Its token at the card's app's path opens nothing there.
    r = await client.put(f"/apps/{notes['id']}/octopus/cards/{card['id']}", json=body, headers=_as_app(other["id"]))
    assert r.status_code == 401
    assert (await client.db.get_app_card(card["id"]))["version"] == 1


@pytest.mark.asyncio
async def test_a_card_written_while_its_call_failed_stays_marked_failed(client, monkeypatch):
    """A backend that draws a progress card and then dies: the card is the
    app's last word, and it must not spin forever over a call that ended."""
    notes = await _create(client, "Notes")
    real_post = app_tool_manager._post

    async def post_then_fail(app, spec, arguments, *, card_id, session_id):
        progress = {"layout": "progress", "title": "Pulling", "progress": {"value": 0.3, "label": "30%"}}
        await app_tool_manager.update(card_id, notes["id"], progress, 1, owner=None, any_owner=True)
        raise app_tools.AppToolError("Notes did not answer: connection reset", status_code=502)

    monkeypatch.setattr(app_tool_manager, "_post", post_then_fail)
    r = await _call(client, "Notes", "search", {"query": "x"})
    assert r.status_code == 502
    cards = await client.db.list_app_cards(client.sid)
    assert [(c["state"], c["version"]) for c in cards] == [("error", 2)]
    assert [f["card"]["state"] for f in _card_frames(client)] == ["ready", "error"]
    monkeypatch.setattr(app_tool_manager, "_post", real_post)


@pytest.mark.asyncio
async def test_deleting_the_session_deletes_its_cards(client):
    _, card = await _a_card(client)
    r = await client.delete(f"/api/sessions/{client.sid}", headers=HEADERS)
    assert r.status_code in (200, 204), r.text
    assert await client.db.get_app_card(card["id"]) is None


def test_a_backend_is_told_where_to_send_its_cards():
    env = script_env("app-a", "/apps/demo", port=4100)
    assert env["OCTOPUS_CARDS_API"].endswith("/apps/app-a/octopus/cards")


# ------------------------------------------------------------ `octox apps`


@pytest.mark.asyncio
async def test_octo_lists_and_runs_an_apps_tools(client):
    """The round trip an agent makes: `octox apps tools` for the schema, `octox
    apps call` to run one, the JSON on stdout being what the card reads."""
    notes = await _create(client, "Notes")
    key = Path(notes["app_dir"]).name

    code, tools, _ = await run_octo(client, client.bearer, "apps", "tools", "Notes")
    assert code == cli.EXIT_OK
    search = next(t for t in tools if t["name"] == "search")
    assert search["qualified"] == f"{key}__search" and search["input_schema"] == SEARCH_SCHEMA

    code, out, _ = await run_octo(
        client, client.bearer, "apps", "call", "Notes", "search", "--json", '{"query": "octopus"}'
    )
    assert code == cli.EXIT_OK
    assert out["text"] == "found octopus"
    assert out["card"]["session_id"] == client.sid and out["card"]["version"] == 1

    code, text, _ = await run_octo(
        client, client.bearer, "--human", "apps", "call", "Notes", f"{key}__search", "--json", '{"query": "x"}'
    )
    assert code == cli.EXIT_OK and text == "found x"

    # A refusal comes back in the route's words, with an exit code that says so.
    code, _, err = await run_octo(client, client.bearer, "apps", "call", "Notes", "boom")
    assert code == cli.EXIT_SERVER
    error = json.loads(err)["error"]
    assert error["status"] == 502 and "500" in error["message"]
    code, _, err = await run_octo(client, client.bearer, "apps", "call", "Notes", "search", "--json", "{}")
    assert code == cli.EXIT_USAGE and "input_schema" in json.loads(err)["error"]["message"]
    # Arguments that are not a JSON object never leave the client.
    for bad in ("not json", "[1, 2]"):
        code, _, err = await run_octo(client, client.bearer, "apps", "call", "Notes", "search", "--json", bad)
        assert code == cli.EXIT_USAGE and "--json" in json.loads(err)["error"]["message"]


@pytest.mark.asyncio
async def test_octo_apps_list_prints_each_apps_tools(client):
    await _create(client, "Notes", tools=[{**_tool("pull"), "description": "Pull the vault.\nMore."}])
    code, text, _ = await run_octo(client, client.bearer, "--human", "apps", "list")
    assert code == cli.EXIT_OK
    # One line per tool, as each app's description: the whole schema and
    # description are `octox apps tools`'s to show.
    assert "  tool: pull — Pull the vault." in text.splitlines()
    assert "More." not in text


@pytest.mark.asyncio
async def test_running_a_tool_is_the_apps_capability_for_a_live_session_of_ones_own(client):
    """Listing is a read every session has. Running a tool draws a card in a
    conversation, so it needs the `apps` capability (octo-cli.md §8.2), and is
    for the calling session's own conversation, while it is live."""
    await _create(client, "Notes")
    await client.patch(f"/api/agents/{client.agent_id}", json={"capabilities": ["bg"]}, headers=HEADERS)
    assert (await client.get("/api/v1/apps/Notes/tools", headers=client.session)).status_code == 200
    refused = await _call(client, "Notes", "search", {"query": "x"})
    assert refused.status_code == 403 and "apps:write" in refused.json()["detail"]
    await client.patch(f"/api/agents/{client.agent_id}", json={"capabilities": ["apps"]}, headers=HEADERS)

    # Another session of the same agent is not this one's to draw cards in.
    other = await client.post("/api/sessions", json={"name": "other", "working_dir": "/tmp"}, headers=HEADERS)
    other_sid = other.json()["id"]
    elsewhere = await client.post(
        "/api/v1/apps/Notes/tools/search",
        json={"arguments": {"query": "x"}, "session": other_sid},
        headers=client.session,
    )
    assert elsewhere.status_code == 404
    assert await client.db.list_app_cards(other_sid) == []
    # The operator, who has no session of their own, names the one it is for.
    unnamed = await client.post(
        "/api/v1/apps/Notes/tools/search", json={"arguments": {"query": "x"}}, headers=HEADERS
    )
    assert unnamed.status_code == 422
    named = await client.post(
        "/api/v1/apps/Notes/tools/search",
        json={"arguments": {"query": "x"}, "session": other_sid},
        headers=HEADERS,
    )
    assert named.status_code == 200, named.text
    assert named.json()["card"]["session_id"] == other_sid

    # An archived session's bearer is spent.
    await client.post(f"/api/sessions/{client.sid}/archive", headers=HEADERS)
    gone = await _call(client, "Notes", "search", {"query": "x"})
    assert gone.status_code == 401


# ------------------------------------------------------------ two accounts


@pytest.mark.asyncio
async def test_one_accounts_agent_cannot_see_call_or_update_anothers(two_accounts, monkeypatch):  # noqa: F811
    ctx = two_accounts
    c, db = ctx["client"], ctx["db"]
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)
    app_tool_manager.bind(db=db, session_mgr=session_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    archers = await singleton_application_manager.create_application(
        name="Archer's notes",
        description="private",
        agent_id=ctx["archer"]["agent"]["id"],
        user_id=ctx["archer"]["user"]["id"],
    )
    Path(archers["app_dir"], "octopus.json").write_text(json.dumps({"tools": TOOLS}))
    _give_backend(archers["app_dir"])
    archer = _as(mint(ctx["archer"]["session"].id, None, ctx["archer"]["user"]["id"]))
    vera_session = _as(mint(ctx["vera"]["session"].id, None, ctx["vera"]["user"]["id"]))
    vera = _as(ctx["vera"]["token"])
    archer_sid = ctx["archer"]["session"].id
    vera_sid = ctx["vera"]["session"].id
    try:
        mine = await c.post(
            f"/api/v1/apps/{archers['id']}/tools/search",
            json={"arguments": {"query": "x"}},
            headers=archer,
        )
        assert mine.status_code == 200, mine.text
        card = mine.json()["card"]

        for who, session in ((vera_session, None), (vera, vera_sid)):
            listed = (await c.get("/api/v1/apps", headers=who)).json()
            assert all(a["tools"] == [] for a in listed)
            assert (await c.get(f"/api/v1/apps/{archers['id']}/tools", headers=who)).status_code == 404
            body: dict[str, Any] = {"arguments": {"query": "x"}}
            if session:
                body["session"] = session
            theirs = await c.post(
                f"/api/v1/apps/{archers['id']}/tools/search", json=body, headers=who
            )
            assert theirs.status_code == 404 and "Archer" not in theirs.json()["detail"]
            # Nor in Archer's session by naming it.
            into = await c.post(
                f"/api/v1/apps/{archers['id']}/tools/search",
                json={"arguments": {"query": "x"}, "session": archer_sid},
                headers=who,
            )
            assert into.status_code == 404
        assert (await c.get(f"/api/sessions/{archer_sid}/cards", headers=vera)).status_code == 404
        put = await c.put(
            f"/apps/{archers['id']}/octopus/cards/{card['id']}",
            json={"card": LIST_CARD, "version": 2},
            headers=vera,
        )
        assert put.status_code == 404
        assert (await db.get_app_card(card["id"]))["version"] == 1
    finally:
        await backend_supervisor.stop_all()
        singleton_application_manager.shutdown()


@pytest.mark.asyncio
async def test_concurrent_writers_cannot_both_win(client):
    notes, card = await _a_card(client)
    url = f"/apps/{notes['id']}/octopus/cards/{card['id']}"
    a = {**LIST_CARD, "title": "A"}
    b = {**LIST_CARD, "title": "B"}
    ra, rb = await asyncio.gather(
        client.put(url, json={"card": a, "version": 2}, headers=_as_app(notes["id"])),
        client.put(url, json={"card": b, "version": 2}, headers=_as_app(notes["id"])),
    )
    assert sorted([ra.status_code, rb.status_code]) == [200, 409]
    assert (await client.db.get_app_card(card["id"]))["version"] == 2
