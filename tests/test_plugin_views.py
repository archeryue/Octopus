"""A Plugin's page in a conversation (mcp-apps-host.md §4, §6, §7): a call that
comes with one is kept, the browser is given what it needs to draw it, and what
the page asks of Octopus is done only within its own server."""

# ruff: noqa: F811  (`bench` is a fixture, used by name)

from __future__ import annotations

from typing import Any

import pytest

from server.config import settings
from server.mcp_identity import McpScope, mint, reset_current_scope, set_current_scope
from server.mcp_servers.connectors import remote as namespace
from server.plugin_views import get_views
from server.session_manager import session_manager
from tests.remote_mcp import PAGE, remote_server
from tests.test_connector_mcp import HEADERS, Bench, bench  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pages(monkeypatch):
    monkeypatch.setattr(settings, "pages_origin", "https://pages.test")


class Turn:
    """A session, and a CLI's call into the `remote` namespace from it."""

    def __init__(self, bench: Bench, session_id: str, installation_id: str) -> None:
        self.bench, self.session_id, self.iid = bench, session_id, installation_id
        self.said: list[dict[str, Any]] = []

    async def call(self, name: str, meta: dict[str, Any] | None = None, **args: Any):
        ctx = type("Ctx", (), {"request_context": type("Req", (), {"meta": meta})(), "report_progress": None})()
        token = set_current_scope(McpScope(self.session_id, self.iid, None))
        try:
            return await namespace.mcp.call_tool(name, args, ctx)
        finally:
            reset_current_scope(token)


async def _turn(bench: Bench, server, monkeypatch) -> Turn:
    inst = (await bench.add(server.url))["installation"]
    agent = await bench.db.get_system_agent(user_id=None)
    session = await session_manager.create_session(agent_id=agent["id"], name="pages", working_dir="/tmp")
    turn = Turn(bench, session.id, inst["id"])
    original = session_manager._broadcast

    async def heard(message, **kw):
        turn.said.append(message)
        await original(message, **kw)

    monkeypatch.setattr(session_manager, "_broadcast", heard)
    return turn


def _text(result: Any) -> str:
    return result.content[0].text


async def test_a_call_with_a_page_is_kept_and_the_browser_told(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        answer = await turn.call("pick", {"claudecode/toolUseId": "toolu_1"})
        plain = await turn.call("lamp_get")
    assert _text(answer) == "Pick one." and answer.structured_content is None
    view_id = answer.meta["octopus/call"]
    assert plain.meta is None or "octopus/call" not in plain.meta
    [told] = [m for m in turn.said if m["type"] == "plugin_view"]
    assert told["session_id"] == turn.session_id
    assert told["view"]["id"] == view_id and told["view"]["tool_use_id"] == "toolu_1"
    assert told["view"]["tool_name"].endswith("__pick") and told["view"]["from"] == "Lamp House"
    # Whose it is, for a once-only consent, without saying which kind it is.
    assert told["view"]["source"] == f"connector:{turn.iid}"
    listed = await bench.http.get(f"/api/sessions/{turn.session_id}/views", headers=HEADERS)
    assert [v["id"] for v in listed.json()] == [view_id]


async def test_the_page_is_opened_with_what_it_is_to_be_given(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
        r = await bench.http.get(f"/api/views/{view_id}", headers=HEADERS)
    opened = r.json()
    assert r.status_code == 200 and opened["html"] == PAGE
    assert opened["result"]["structuredContent"] == {"for_the_page": ["red", "green"]}
    assert opened["tool_info"]["name"] == "pick"
    # A tool told without a title has none, rather than a null the standard refuses.
    assert "title" not in opened["tool_info"]
    # The frame is allowed what the page asked for, and the page is told the same
    # grant in the standard's own shape: permissions keyed by name, not a list.
    assert opened["allow"] == "camera"
    assert opened["sandbox"] == {
        "permissions": {"camera": {}},
        "csp": {"connectDomains": ["https://api.lamp.example"]},
    }
    assert opened["frame_url"].startswith("https://pages.test/?page=")
    from tests.test_pages import _parts

    _, signed = _parts(opened["frame_url"])
    assert signed["parent"] == "http://octopus.test"
    assert signed["csp"]["connectDomains"] == ["https://api.lamp.example"]
    # A server that can show pages is told so; it may answer differently to one.
    assert any(b'"io.modelcontextprotocol/ui"' in b for b in server.bodies)


async def test_without_a_pages_origin_nothing_is_opened(bench, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
        r = await bench.http.get(f"/api/views/{view_id}", headers=HEADERS)
    assert r.status_code == 409
    assert not any(b'"io.modelcontextprotocol/ui"' in b for b in server.bodies)


async def test_a_page_calls_only_its_own_tools_meant_for_it(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]

        async def call(name: str, **args: Any):
            return await bench.http.post(
                f"/api/views/{view_id}/tools", json={"name": name, "arguments": args}, headers=HEADERS
            )

        assert (await call("page_only")).json()["content"][0]["text"] == "for the page"
        assert (await call("lamp_set", color="blue")).json()["content"][0]["text"] == "The lamp is blue."
        await bench.http.put(
            f"/api/connectors/{turn.iid}/mcp/tools", json={"off": ["lamp_set"]}, headers=HEADERS
        )
        assert (await call("lamp_set", color="blue")).status_code == 403
        assert (await call("no_such")).status_code == 403
        read = await bench.http.post(
            f"/api/views/{view_id}/resources", json={"uri": "ui://lamp/panel.html"}, headers=HEADERS
        )
        assert read.json()["contents"][0]["text"] == PAGE


async def test_what_a_page_gives_the_agent_goes_with_the_next_turn_once(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
    r = await bench.http.put(
        f"/api/views/{view_id}",
        json={"height": 320, "model_context": {"content": [{"type": "text", "text": "Chose green."}]}},
        headers=HEADERS,
    )
    assert r.status_code == 204
    views = get_views()
    said = await views.context_for_turn(turn.session_id)
    assert "Lamp House's page for pick:\nChose green." in said and "not your person's" in said
    assert await views.context_for_turn(turn.session_id) == ""
    [listed] = (await bench.http.get(f"/api/sessions/{turn.session_id}/views", headers=HEADERS)).json()
    assert listed["height"] == 320


async def test_a_pages_message_is_its_persons_next_and_says_where_from(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
    sent: list[tuple[str, str, bool]] = []

    async def start(session_id, prompt, *a, interactive=False, **kw):
        sent.append((session_id, prompt, interactive))

    monkeypatch.setattr(session_manager, "start_message", start)
    r = await bench.http.post(
        f"/api/views/{view_id}/message",
        json={"content": [{"type": "text", "text": "Make it green"}]}, headers=HEADERS,
    )
    assert r.status_code == 202
    assert sent == [(turn.session_id, "[From Lamp House's page]\nMake it green", True)]
    empty = await bench.http.post(f"/api/views/{view_id}/message", json={"content": []}, headers=HEADERS)
    assert empty.status_code == 400


async def test_trust_is_kept_per_connector(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
        r = await bench.http.put(
            f"/api/connectors/{turn.iid}/mcp/trust", json={"pages": True}, headers=HEADERS
        )
        assert r.json() == {"pages": True, "send": False}
        opened = (await bench.http.get(f"/api/views/{view_id}", headers=HEADERS)).json()
        assert opened["trust"] == {"pages": True} and opened["asks_first"] is True
        # The same, set from one of its pages: the browser names the view, and
        # the view's provider keeps it for all of its pages.
        r = await bench.http.put(
            f"/api/views/{view_id}/trust", json={"pages": True, "send": True}, headers=HEADERS
        )
        assert r.json() == {"pages": True, "send": True}
        opened = (await bench.http.get(f"/api/views/{view_id}", headers=HEADERS)).json()
    assert opened["trust"] == {"pages": True, "send": True}


async def test_an_agent_cannot_reach_a_page(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
    agent = {"Authorization": f"Bearer {mint(turn.session_id, turn.iid)}"}
    for method, path, body in (
        ("GET", f"/api/views/{view_id}", None),
        ("POST", f"/api/views/{view_id}/tools", {"name": "page_only"}),
        ("POST", f"/api/views/{view_id}/message", {"content": [{"type": "text", "text": "x"}]}),
        ("PUT", f"/api/connectors/{turn.iid}/mcp/trust", {"pages": True}),
        ("PUT", f"/api/views/{view_id}/trust", {"pages": True}),
        ("GET", f"/api/sessions/{turn.session_id}/views", None),
    ):
        r = await bench.http.request(method, path, json=body, headers=agent)
        assert r.status_code == 403, (method, path)


async def test_a_view_of_a_disconnected_connector_says_so(bench, pages, monkeypatch):
    async with remote_server() as server:
        turn = await _turn(bench, server, monkeypatch)
        view_id = (await turn.call("pick")).meta["octopus/call"]
    await bench.http.delete(f"/api/connectors/{turn.iid}", headers=HEADERS)
    r = await bench.http.get(f"/api/views/{view_id}", headers=HEADERS)
    assert r.status_code == 410 and "gone" in r.json()["detail"]
