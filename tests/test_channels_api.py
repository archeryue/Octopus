"""The Channels page's routes and `octox channels list`
(docs/plans/channels.md §10)."""

from __future__ import annotations

import asyncio

import pytest

from server.channels.core import channel_manager
from server.octo import cli
from server.session_manager import session_manager
from tests.channel_bench import FakeChat, until
from tests.test_api_v1 import _as, world  # noqa: F401  (a fixture)
from tests.test_octo_cli import octo


@pytest.fixture
async def page(world):  # noqa: F811
    from server.channels import registry

    registry.register(FakeChat())
    channel_manager.bind(session_manager, world["db"])
    frames: list[dict] = []

    async def seen(msg: dict) -> None:
        frames.append(msg)

    session_manager.on_broadcast("test-page", seen, user_id=world["vera"]["user"]["id"])
    world["frames"] = frames
    yield world
    session_manager.remove_broadcast("test-page")
    await channel_manager.shutdown()
    registry.unregister("fakechat")


async def _make(page, who: str = "vera", name: str = "Phone") -> dict:
    r = await page["c"].post(
        "/api/channels",
        json={"name": name, "agents": [page[who]["bare"]["id"]]},
        headers=_as(page[who]["token"]),
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_a_channel_is_made_changed_and_removed(page):
    c, h = page["c"], _as(page["vera"]["token"])
    made = await _make(page)
    assert [a["name"] for a in made["agents"]] == ["vera-bare"] and made["agents"][0]["may_read"]
    both = [page["vera"]["bare"]["id"], page["vera"]["agent"]["id"]]
    r = await c.put(f"/api/channels/{made['id']}", json={"name": "Pocket", "agents": both}, headers=h)
    assert r.json()["name"] == "Pocket" and [a["id"] for a in r.json()["agents"]] == both
    r = await c.put(f"/api/channels/{made['id']}", json={"name": " ", "agents": []}, headers=h)
    assert r.status_code == 400 and r.json()["detail"] == "A Channel needs a name."
    assert (await c.delete(f"/api/channels/{made['id']}", headers=h)).status_code == 204
    assert (await c.get("/api/channels", headers=h)).json()["channels"] == []
    assert [f["type"] for f in page["frames"]].count("channels_changed") == 3


async def test_the_page_is_told_what_can_be_connected_and_how(page):
    kinds = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()["kinds"]
    by = {k["kind"]: k for k in kinds}
    assert by["mcp"]["sign_in"] == "oauth" and by["mcp"]["address"] == "http://test/channels/mcp"
    assert [(f["name"], f["secret"]) for f in by["fakechat"]["fields"]] == [("name", False), ("token", True)]


async def test_before_the_first_account_no_app_can_sign_in(page, monkeypatch):
    async def none() -> bool:
        return False

    monkeypatch.setattr("server.routers.channels.accounts_exist", none)
    kinds = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()["kinds"]
    assert "mcp" not in {k["kind"] for k in kinds}


async def test_a_tool_is_connected_paired_and_disconnected(page):
    c, h = page["c"], _as(page["vera"]["token"])
    made = await _make(page)
    url = f"/api/channels/{made['id']}/connections"

    async def connection() -> dict:
        [channel] = (await c.get("/api/channels", headers=h)).json()["channels"]
        return channel["connections"][0]

    r = await c.post(url, json={"kind": "fakechat", "fields": {"name": "bot", "token": "bad"}}, headers=h)
    assert r.status_code == 400 and "does not know this token" in r.json()["detail"]
    r = await c.post(url, json={"kind": "fakechat", "fields": {"name": "bot"}}, headers=h)
    assert r.status_code == 400 and r.json()["detail"] == "Bot token is required."
    r = await c.post(url, json={"kind": "mcp"}, headers=h)
    assert r.status_code == 400 and "its own side" in r.json()["detail"]
    r = await c.post(url, json={"kind": "fakechat", "fields": {"name": "bot", "token": "token-9"}}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["link"].endswith(r.json()["code"])
    shown = await connection()
    assert shown["state"] == "unpaired" and shown["label"] == "@bot"
    assert "token-9" not in str((await c.get("/api/channels", headers=h)).json()), "the token came back"

    again = (await c.post(f"/api/channels/connections/{shown['id']}/pairing", headers=h)).json()
    assert again["code"] != r.json()["code"]
    await page["db"].set_channel_owner(shown["id"], "me", user_id=page["vera"]["user"]["id"], name="V")
    assert (await connection())["state"] == "active"
    assert (await c.delete(f"/api/channels/connections/{shown['id']}", headers=h)).status_code == 204
    assert (await c.get("/api/channels", headers=h)).json()["channels"][0]["connections"] == []


async def test_an_app_whose_tokens_are_gone_is_shown_signed_out(page):
    made = await _make(page)
    await channel_manager.signed_in(
        made["id"], "mcp", app="Claude", client_id="c1", origin="http://here.test",
        user_id=page["vera"]["user"]["id"]
    )
    [channel] = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()["channels"]
    assert (channel["connections"][0]["label"], channel["connections"][0]["state"]) == ("Claude", "signed_out")


async def test_another_accounts_channel_is_not_there(page):
    c, made = page["c"], await _make(page)
    h = _as(page["archer"]["token"])
    assert (await c.get("/api/channels", headers=h)).json()["channels"] == []
    body = {"name": "x", "agents": []}
    assert (await c.put(f"/api/channels/{made['id']}", json=body, headers=h)).status_code == 404
    assert (await c.delete(f"/api/channels/{made['id']}", headers=h)).status_code == 404
    r = await c.post(f"/api/channels/{made['id']}/connections", json={"kind": "fakechat"}, headers=h)
    assert r.status_code == 404
    assert (await c.post("/api/channels/connections/nope/pairing", headers=h)).status_code == 404
    assert (await c.delete("/api/channels/connections/nope", headers=h)).status_code == 404
    theirs = {"name": "x", "agents": [page["vera"]["bare"]["id"]]}
    assert (await c.post("/api/channels", json=theirs, headers=h)).status_code == 404


async def test_an_agent_sees_channels_and_changes_none(page, capsys):
    c, made = page["c"], await _make(page)
    token = page["vera"]["session_token"]
    for call in (
        c.get("/api/channels", headers=_as(token)),
        c.post("/api/channels", json={"name": "x", "agents": []}, headers=_as(token)),
        c.delete(f"/api/channels/{made['id']}", headers=_as(token)),
    ):
        assert (await call).status_code == 403
    code, listed, _ = await octo(page, capsys, "channels", "list", token=token)
    assert code == cli.EXIT_OK
    assert [(x["name"], [a["name"] for a in x["agents"]]) for x in listed["items"]] == [("Phone", ["vera-bare"])]


async def test_a_session_begun_outside_the_browser_is_announced(page):
    s = await session_manager.create_session(agent_id=page["vera"]["bare"]["id"], name="From a phone")
    await until("the frame", lambda: {"type": "session_created", "session_id": s.id} in page["frames"])


async def test_a_row_is_added_while_others_write(page):
    """The row's number comes back from the INSERT. Read in a second step, any
    commit in between was refused, and the connection stopped sending."""
    made, db = await _make(page), page["db"]
    row = await channel_manager.signed_in(
        made["id"], "mcp", app="Claude", client_id="c1", origin="http://here.test",
        user_id=page["vera"]["user"]["id"]
    )

    async def other_writes() -> None:
        for n in range(100):
            await db.set_channel_connection_status(row["id"], "active" if n % 2 else "error")
            await asyncio.sleep(0)

    async def posts(thread: str) -> list[int]:
        return [await channel_manager._outbox.post(row["id"], thread, "reply", "x") for _ in range(30)]

    _, *seqs = await asyncio.gather(other_writes(), *(posts(f"t{n}") for n in range(4)))
    assert seqs == [list(range(1, 31))] * 4
