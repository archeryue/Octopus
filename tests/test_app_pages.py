"""An Application's page (plugins.md §3, §6): the second provider of pages.

A tool an app declares in `octopus.json` may name a page of the app's own.
Calling it keeps the page as a view, as a Connector's call does, and from then
on everything goes through the same `/api/views/*` routes: the page reaches the
app's declared tools by the path `octox apps call` takes, reads only the app's
own files, is shown without asking (it is the person's own app), and keeps its
place, saying so, once the app is archived.
"""
# ruff: noqa: F811  (`client` is a fixture, used by name)

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.config import settings
from server.connector_manager import ConnectorManager
from server.plugin_views import PluginViews, page_context, set_views
from server.routers import connectors as connectors_mod
from server.session_manager import session_manager
from tests.test_app_tools import (  # noqa: F401  (fixture)
    HEADERS,
    _call,
    _create,
    _tool,
    client,
)

PAGE = "<!doctype html><title>Pick</title><p>Pick notes</p>"
STYLE = "body { font: 14px sans-serif }"
VIEW_TOOLS = [
    _tool(
        "echo",
        input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        view={"page": "plugins/pick.html", "csp": {"connectDomains": ["https://api.notes.example"]}},
    ),
    _tool("search", input_schema={"type": "object", "properties": {"query": {"type": "string"}}}),
]


@pytest.fixture
async def views(client, monkeypatch):
    monkeypatch.setattr(settings, "pages_origin", "https://pages.test")
    remote = connectors_mod.set_manager(ConnectorManager(client.db))
    set_views(PluginViews(remote, session_manager))
    try:
        yield client
    finally:
        set_views(None)


async def _app_with_a_page(c) -> dict:
    row = await _create(c, "Notes", tools=VIEW_TOOLS)
    Path(row["app_dir"], "plugins").mkdir()
    Path(row["app_dir"], "plugins", "pick.html").write_text(PAGE)
    Path(row["app_dir"], "plugins", "pick.css").write_text(STYLE)
    return row


@pytest.mark.asyncio
async def test_a_tool_that_names_a_page_keeps_it_and_says_which(views):
    c = views
    row = await _app_with_a_page(c)
    r = await _call(c, "Notes", "echo", {"n": 3})
    assert r.status_code == 200, r.text
    view_id = r.json()["view"]
    assert view_id
    # The browser is told, in the same words as a Connector's page.
    [told] = [f for f in c.frames if f.get("type") == "plugin_view"]
    assert told["view"]["id"] == view_id and told["view"]["from"] == "Notes"
    assert told["view"]["source"] == f"application:{row['id']}"
    # A tool without a page keeps none.
    plain = await _call(c, "Notes", "search", {"query": "x"})
    assert plain.status_code == 200 and plain.json()["view"] is None
    listed = (await c.get(f"/api/sessions/{c.sid}/views", headers=HEADERS)).json()
    assert [v["id"] for v in listed] == [view_id]


@pytest.mark.asyncio
async def test_the_page_is_opened_with_what_it_is_to_be_given(views):
    c = views
    await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    opened = (await c.get(f"/api/views/{view_id}", headers=HEADERS)).json()
    assert opened["html"] == PAGE
    assert opened["arguments"] == {"n": 3}
    assert opened["result"]["content"][0]["type"] == "text"
    assert opened["tool_info"]["name"] == "echo" and "title" not in opened["tool_info"]
    # Its own app's page: shown without asking; sending still asks.
    assert opened["asks_first"] is False
    assert opened["trust"] == {"pages": True}
    # The policy it declared, and nothing more.
    assert opened["sandbox"]["csp"] == {"connectDomains": ["https://api.notes.example"]}
    assert opened["frame_url"].startswith("https://pages.test/?page=")


@pytest.mark.asyncio
async def test_it_calls_its_own_apps_tools_and_no_one_elses(views):
    c = views
    await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    r = await c.post(f"/api/views/{view_id}/tools", json={"name": "echo", "arguments": {"n": 5}}, headers=HEADERS)
    assert r.status_code == 200, r.text
    sent = json.loads(r.json()["content"][0]["text"])["request"]
    assert sent["tool"] == "echo" and sent["arguments"] == {"n": 5}
    # Checked against the tool's schema, as the Agent's call is.
    bad = await c.post(f"/api/views/{view_id}/tools", json={"name": "echo", "arguments": {"n": "x"}}, headers=HEADERS)
    assert bad.status_code == 422
    # A tool the app does not declare is not reachable from its page.
    none = await c.post(f"/api/views/{view_id}/tools", json={"name": "rm_rf", "arguments": {}}, headers=HEADERS)
    assert none.status_code == 403


@pytest.mark.asyncio
async def test_it_reads_only_its_own_apps_files(views):
    c = views
    await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    key = (await c.get(f"/api/sessions/{c.sid}/views", headers=HEADERS)).json()[0]["tool_name"].split(":")[1]
    r = await c.post(f"/api/views/{view_id}/resources", json={"uri": f"ui://{key}/plugins/pick.css"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["contents"][0]["text"] == STYLE
    for uri in (
        f"ui://{key}/../../etc/passwd",
        f"ui://{key}/%2e%2e/secret",
        "ui://another_app/index.html",
        "https://evil.example/x",
    ):
        r = await c.post(f"/api/views/{view_id}/resources", json={"uri": uri}, headers=HEADERS)
        assert r.status_code == 403, uri
    missing = await c.post(f"/api/views/{view_id}/resources", json={"uri": f"ui://{key}/nope.txt"}, headers=HEADERS)
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_send_is_trusted_per_app_and_what_it_says_is_marked_as_its_page(views, monkeypatch):
    c = views
    await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    r = await c.put(f"/api/views/{view_id}/trust", json={"send": True}, headers=HEADERS)
    assert r.json() == {"pages": False, "send": True}
    opened = (await c.get(f"/api/views/{view_id}", headers=HEADERS)).json()
    assert opened["trust"] == {"pages": True, "send": True}
    sent: list[str] = []

    async def start_message(session_id, prompt, **kw):
        sent.append(prompt)

    monkeypatch.setattr(session_manager, "start_message", start_message)
    r = await c.post(
        f"/api/views/{view_id}/message", json={"content": [{"type": "text", "text": "Open Roadmap"}]}, headers=HEADERS
    )
    assert r.status_code == 202
    assert sent == ["[From Notes's page]\nOpen Roadmap"]
    # What it tells the Agent rides in the next turn, named as the app's page.
    await c.put(f"/api/views/{view_id}", json={"model_context": {"content": [{"type": "text", "text": "picked 2"}]}}, headers=HEADERS)
    said = await page_context(c.db, c.sid)
    assert "Notes's page for echo:\npicked 2" in said


@pytest.mark.asyncio
async def test_an_archived_apps_page_keeps_its_place_and_says_so(views):
    c = views
    row = await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    await c.post(f"/api/applications/{row['id']}/archive", headers=HEADERS)
    r = await c.get(f"/api/views/{view_id}", headers=HEADERS)
    assert r.status_code == 410 and "Application is gone" in r.json()["detail"]
    # Still listed, so its place in the conversation stays.
    assert [v["id"] for v in (await c.get(f"/api/sessions/{c.sid}/views", headers=HEADERS)).json()] == [view_id]


@pytest.mark.asyncio
async def test_another_account_and_an_agent_get_nothing(views):
    c = views
    await _app_with_a_page(c)
    view_id = (await _call(c, "Notes", "echo", {"n": 3})).json()["view"]
    # The session's own bearer is an Agent's: a page is its person's to open.
    for method, path, body in (
        ("GET", f"/api/views/{view_id}", None),
        ("POST", f"/api/views/{view_id}/tools", {"name": "echo", "arguments": {}}),
        ("PUT", f"/api/views/{view_id}/trust", {"send": True}),
    ):
        r = await c.request(method, path, json=body, headers=c.session)
        assert r.status_code == 403, (method, path)


@pytest.mark.parametrize(
    ("view", "why"),
    [
        ("plugins/pick.html", "object"),
        ({}, "needs a page"),
        ({"page": "../outside.html"}, "view page"),
        ({"page": "https://evil.example/p.html"}, "view page"),
        ({"page": "plugins/pick.js"}, ".html"),
        ({"page": "api/page.html"}, "view page"),
        ({"page": "p.html", "csp": ["x"]}, "csp"),
    ],
)
def test_a_view_that_is_not_one_is_refused_saying_why(view, why):
    from server.app_manifest import parse_tool

    with pytest.raises(ValueError) as e:
        parse_tool(_tool("pick", view=view))
    assert why in str(e.value)
