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


async def _make(page, who: str = "vera") -> dict:
    """A Channel, as an app that signed in makes it."""
    h = _as(page[who]["token"])
    await channel_manager.signed_in(
        "mcp", app="Claude", host="claude.example", client_id="c1",
        agents=[page[who]["bare"]["id"]], origin="http://here.test",
        user_id=page[who]["user"]["id"],
    )
    return (await page["c"].get("/api/channels", headers=h)).json()["channels"][-1]


async def test_a_channel_is_named_after_its_app_until_its_person_renames_it(page):
    c, h = page["c"], _as(page["vera"]["token"])
    made = await _make(page)
    assert (made["name"], made["app"], made["state"]) == ("Claude", "Claude", "signed_out")
    assert [a["name"] for a in made["agents"]] == ["vera-bare"] and made["agents"][0]["may_read"]
    both = [page["vera"]["bare"]["id"], page["vera"]["agent"]["id"]]
    url = f"/api/channels/{made['id']}"
    r = (await c.put(url, json={"name": " Pocket ", "agents": both}, headers=h)).json()
    assert (r["name"], r["app"], [a["id"] for a in r["agents"]]) == ("Pocket", "Claude", both)
    r = await c.put(url, json={"name": " ", "agents": both}, headers=h)
    assert r.status_code == 400 and r.json()["detail"] == "A Channel needs a name."
    r = await c.put(url, json={"name": "x", "agents": []}, headers=h)
    assert r.status_code == 400 and r.json()["detail"] == "Choose at least one Agent."
    assert (await c.delete(url, headers=h)).status_code == 204
    assert (await c.get("/api/channels", headers=h)).json()["channels"] == []
    assert [f["type"] for f in page["frames"]].count("channels_changed") == 2


async def test_the_page_is_told_what_can_be_connected_and_how(page):
    kinds = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()["kinds"]
    by = {k["kind"]: k for k in kinds}
    assert by["mcp"]["sign_in"] == "oauth" and by["mcp"]["address"] == "http://test/channels/mcp"
    assert [(f["name"], f["secret"]) for f in by["fakechat"]["fields"]] == [("name", False), ("token", True)]


async def test_before_the_first_account_no_app_can_sign_in(page, monkeypatch):
    async def none() -> bool:
        return False

    monkeypatch.setattr("server.routers.channels.accounts_exist", none)
    body = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()
    assert "mcp" not in {k["kind"] for k in body["kinds"]}
    # …and the page is told why, so it can say where to make one.
    assert body["needs_account"] is True


async def test_with_an_account_nothing_is_held_back(page):
    body = (await page["c"].get("/api/channels", headers=_as(page["vera"]["token"]))).json()
    assert body["needs_account"] is False


async def test_a_tool_is_connected_paired_and_disconnected(page):
    c, h = page["c"], _as(page["vera"]["token"])
    agents = [page["vera"]["bare"]["id"]]

    async def connect(**body):
        return await c.post("/api/channels", json={"agents": agents, **body}, headers=h)

    async def shown() -> list[dict]:
        return (await c.get("/api/channels", headers=h)).json()["channels"]

    r = await connect(kind="fakechat", fields={"name": "bot", "token": "bad"})
    assert r.status_code == 400 and "does not know this token" in r.json()["detail"]
    r = await connect(kind="fakechat", fields={"name": "bot"})
    assert r.status_code == 400 and r.json()["detail"] == "Bot token is required."
    r = await connect(kind="mcp")
    assert r.status_code == 400 and "its own side" in r.json()["detail"]
    assert await shown() == []
    r = await connect(kind="fakechat", fields={"name": "bot", "token": "token-9"})
    assert r.status_code == 201, r.text
    assert r.json()["link"].endswith(r.json()["code"])
    [channel] = await shown()
    assert channel["id"] == r.json()["channel_id"] and channel["name"] == FakeChat.kind.display
    assert (channel["state"], channel["app"]) == ("unpaired", "@bot")
    assert "token-9" not in str(channel), "the token came back"

    again = (await c.post(f"/api/channels/{channel['id']}/pairing", headers=h)).json()
    assert again["code"] != r.json()["code"]
    await page["db"].set_channel_owner(channel["id"], "me", user_id=page["vera"]["user"]["id"], name="V")
    assert (await shown())[0]["state"] == "active"
    assert (await c.delete(f"/api/channels/{channel['id']}", headers=h)).status_code == 204
    assert await shown() == []


async def test_another_accounts_channel_is_not_there(page):
    c, made = page["c"], await _make(page)
    h = _as(page["archer"]["token"])
    assert (await c.get("/api/channels", headers=h)).json()["channels"] == []
    theirs = [page["vera"]["bare"]["id"]]
    url = f"/api/channels/{made['id']}"
    assert (await c.put(url, json={"name": "x", "agents": theirs}, headers=h)).status_code == 404
    assert (await c.delete(url, headers=h)).status_code == 404
    assert (await c.post(f"{url}/pairing", headers=h)).status_code == 404
    body = {"kind": "fakechat", "agents": theirs, "fields": {"name": "b", "token": "t"}}
    assert (await c.post("/api/channels", json=body, headers=h)).status_code == 404


async def test_an_agent_sees_channels_and_changes_none(page, capsys):
    c, made = page["c"], await _make(page)
    token = page["vera"]["session_token"]
    for call in (
        c.get("/api/channels", headers=_as(token)),
        c.post("/api/channels", json={"kind": "fakechat", "agents": []}, headers=_as(token)),
        c.delete(f"/api/channels/{made['id']}", headers=_as(token)),
    ):
        assert (await call).status_code == 403
    code, listed, _ = await octo(page, capsys, "channels", "list", token=token)
    assert code == cli.EXIT_OK
    assert [(x["name"], [a["name"] for a in x["agents"]]) for x in listed["items"]] == [("Claude", ["vera-bare"])]


async def test_a_session_begun_outside_the_browser_is_announced(page):
    s = await session_manager.create_session(agent_id=page["vera"]["bare"]["id"], name="From a phone")
    await until("the frame", lambda: {"type": "session_created", "session_id": s.id} in page["frames"])


async def test_a_row_is_added_while_others_write(page):
    """The row's number comes back from the INSERT. Read in a second step, any
    commit in between was refused, and the connection stopped sending."""
    row, db = await _make(page), page["db"]

    async def other_writes() -> None:
        for n in range(100):
            await db.set_channel_status(row["id"], "active" if n % 2 else "error")
            await asyncio.sleep(0)

    async def posts(thread: str) -> list[int]:
        return [await channel_manager._outbox.post(row["id"], thread, "reply", "x") for _ in range(30)]

    _, *seqs = await asyncio.gather(other_writes(), *(posts(f"t{n}") for n in range(4)))
    assert seqs == [list(range(1, 31))] * 4
