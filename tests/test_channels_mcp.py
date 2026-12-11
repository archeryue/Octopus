"""What an MCP client can do beyond the conformance suite (docs/plans/channels.md
§6, §7): the tools as it sees them, what it may read, adding files, stopping."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime

import pytest

from server.channels import links, web
from server.channels.adapters import mcp as adapter
from server.channels.conformance import _PNG as PNG
from server.channels.conformance import _WHICH as WHICH
from server.instance import instance
from server.ledger import LedgerManager
from tests.channel_bench import until
from tests.test_channels import accounts  # noqa: F401  (a fixture)
from tests.test_oauth_server import bearer, bench  # noqa: F401  (fixtures)


def _link(result) -> str:
    return re.search(r"http\S+", result["content"][0]["text"])[0]


def _conversation(result) -> str:
    return re.search(r"conversation: (\w+)", result["content"][-1]["text"])[1]


async def _answered(b, message: str, reply: str, *, agent: str = "Vera"):
    """One exchange of the app's; the conversation and the Agent's side."""
    result = await b.apps[0].call("ask_agent", agent=agent, message=message)
    conversation = _conversation(result)
    script = b.script((await b.db.get_channel_conversation(conversation, channel_id=b.channel["id"]))["session_id"])
    await script.turn()
    await script.says(reply)
    await script.ends()
    await until("the answer", lambda: not b.channels.working(script.session_id))
    return conversation, script


# --------------------------------------------------------- what a client sees


async def test_the_tools_say_which_of_them_change_nothing(bench):  # noqa: F811
    tools = (await bench.apps[0].rpc("tools/list", {})).json()["result"]["tools"]
    reads = {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}
    assert reads == {
        "list_agents", "list_conversations", "check", "find_work", "read_conversation", "read_artifact",
    }
    assert {t["name"] for t in tools} - reads == {"ask_agent", "answer", "stop"}
    for t in tools:
        assert t["title"] and t["description"], t["name"]
        for name, schema in t["inputSchema"]["properties"].items():
            assert schema.get("description"), f"{t['name']}.{name} is not explained"
    ask = next(t for t in tools if t["name"] == "ask_agent")
    assert ask["inputSchema"]["required"] == ["message"]


async def test_each_request_stands_alone(bench):  # noqa: F811
    """No session to lose: a release in the middle of a chat does not end it."""
    app = bench.apps[0]
    r = await app.rpc(
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    assert "ask_agent" in r.json()["result"]["instructions"]


async def test_no_stream_is_held_open_and_discover_is_answered(bench):  # noqa: F811
    app = bench.apps[0]
    auth = {"Authorization": f"Bearer {app.tokens['access_token']}"}
    for method in ("GET", "DELETE"):
        r = await bench.http.request(method, "/channels/mcp", headers=auth)
        assert r.status_code == 405, f"{method} was taken"
    r = await app.rpc("server/discover", {})
    assert r.status_code == 200 and r.json()["error"]["code"] == -32601


async def test_a_call_is_held_until_the_answer_and_no_longer(bench, monkeypatch):  # noqa: F811
    monkeypatch.setattr(adapter, "WAIT_SECONDS", 20)
    app = bench.apps[0]
    call = asyncio.create_task(app.call("ask_agent", agent="Vera", message="hi"))
    await until("a conversation", lambda: bench.db.list_channel_conversations(bench.channel["id"]))
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    script = bench.script(c["session_id"])
    await script.turn()
    assert not call.done()
    await script.says("Hello.")
    await script.ends()
    result = await call
    assert result["content"][0]["text"] == "Hello." and "state: done" in result["content"][1]["text"]


async def test_a_held_call_lets_go_when_octopus_stops(bench, monkeypatch):  # noqa: F811
    """`docker stop` gives thirty seconds, and a call may be held for longer."""
    monkeypatch.setattr(adapter, "WAIT_SECONDS", 20)
    call = asyncio.create_task(bench.apps[0].call("ask_agent", agent="Vera", message="hi"))
    await until("a conversation", lambda: bench.db.list_channel_conversations(bench.channel["id"]))
    await asyncio.sleep(0.05)
    assert not call.done()
    try:
        instance.mark_stopping()
        result = await asyncio.wait_for(call, 2)
        assert "state: working" in result["content"][-1]["text"]
    finally:
        instance.reset()


async def test_an_answer_nobody_was_listening_for_can_be_read_again(bench):  # noqa: F811
    conversation, _ = await _answered(bench, "hi", "Hello.")
    app = bench.apps[0]
    assert (await app.text("check", conversation=conversation)).startswith("Hello.")
    again = await app.text("check", conversation=conversation)
    assert again.startswith("Nothing new.") and "Hello." in again


async def test_documents_reach_the_agent_as_files(bench):  # noqa: F811
    result = await bench.apps[0].call(
        "ask_agent", agent="Vera", message="read this", documents=[{"name": "notes.md", "text": "# Hé"}]
    )
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    script = bench.script(c["session_id"])
    await script.turn()
    assert await script.attachments() == [("notes.md", "# Hé".encode())]
    assert "state: working" in result["content"][-1]["text"]


async def test_the_agent_is_told_an_assistant_writes_for_the_person(bench):  # noqa: F811
    _, script = await _answered(bench, "hi", "Hello.")
    rows = await bench.db.load_messages(script.session_id)
    assert "The assistant in " in rows[0]["content"]


async def test_what_is_not_there_is_said_in_words(bench):  # noqa: F811
    app = bench.apps[0]
    for tool, arguments in (
        ("check", {"conversation": "nope"}),
        ("stop", {"conversation": "nope"}),
        ("answer", {"conversation": "nope", "question": "x", "answer": "y"}),
        ("read_conversation", {"conversation": "nope"}),
        ("read_artifact", {"artifact": "nope"}),
        ("ask_agent", {"agent": "Quinn", "message": "hi"}),
        ("ask_agent", {"agent": "Quinn", "message": "hi", "attach": True}),
        ("find_work", {"since": "yesterday"}),
        ("find_work", {"agent": "Quinn"}),
    ):
        result = await app.call(tool, **arguments)
        assert result["isError"], (tool, result)
        assert "Error executing" not in result["content"][0]["text"], (tool, result)
        assert result["content"][0]["text"].strip()


# ------------------------------------------------------------------- stopping


async def test_stop_ends_the_turn_and_what_was_queued_behind_it(bench):  # noqa: F811
    app = bench.apps[0]
    conversation = _conversation(await app.call("ask_agent", agent="Vera", message="count to a million"))
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    script = bench.script(c["session_id"])
    await script.turn()
    await app.call("ask_agent", conversation=conversation, message="and back")
    assert await app.text("stop", conversation=conversation) == "Stopped."
    await until("it stops", lambda: not bench.channels.working(c["session_id"]))
    assert "state: done" in await app.text("check", conversation=conversation)
    await asyncio.sleep(0.05)
    assert script.prompts.empty(), "what was queued ran after all"
    assert "not working" in await app.text("stop", conversation=conversation)
    # And it goes on from there.
    await app.call("ask_agent", conversation=conversation, message="just to ten")
    assert "just to ten" in await script.turn()


async def test_stop_while_it_waits_for_an_answer(bench):  # noqa: F811
    app = bench.apps[0]
    conversation = _conversation(await app.call("ask_agent", agent="Vera", message="pick one"))
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    script = bench.script(c["session_id"])
    await script.turn()
    await script.asks_person(WHICH)
    await script.ends()
    await until("the turn's end", lambda: not bench.mgr.sessions[c["session_id"]]._lock.locked())
    assert "state: asking" in await app.text("check", conversation=conversation)
    assert await app.text("stop", conversation=conversation) == "Stopped."
    said = await app.text("check", conversation=conversation)
    assert "Stopped." in said and "state: done" in said
    await until("it is put away", lambda: c["session_id"] not in bench.mgr.sessions)


# -------------------------------------------------------------------- reading


@pytest.fixture
async def ledger(bench):  # noqa: F811
    manager = LedgerManager()
    manager.bind(bench.mgr, bench.db)
    await manager.start()
    yield manager
    await manager.stop()


async def _elsewhere(b, agent: str, prompt: str, reply: str, publishes: str | None = None) -> str:
    """Work an Agent did in Octopus, nothing to do with the Channel."""
    session = await b.mgr.create_session(agent_id=b.agents[agent], name=f"{agent}'s work")
    script = b.script(session.id)
    await b.mgr.start_message(session.id, prompt)
    await script.turn()
    if publishes:
        await script.publishes(publishes, b"secret figures")
    await script.says(reply)
    await script.ends()
    await until("the turn's end", lambda: not session._lock.locked())
    return session.id


async def test_only_the_channels_agents_that_allow_it_are_read(bench, ledger):  # noqa: F811
    app, db = bench.apps[0], bench.db
    await db.update_agent(bench.agents["Pete"], channels_may_read=0)
    mine = {
        name: await _elsewhere(bench, name, f"{name} migrate", f"{name} is done.", f"{name}.txt")
        for name in ("Vera", "Pete", "Quinn")
    }
    await until("the Ledger", lambda: db.get_ledger_item(mine["Quinn"]))
    await asyncio.sleep(0.2)

    found = await app.text("find_work", query="migrate")
    assert mine["Vera"] in found
    for hidden in ("Pete", "Quinn"):
        assert mine[hidden] not in found and hidden not in found, "a private Agent's work was found"
        assert (await app.call("find_work", agent=hidden))["isError"]

    read = await app.text("read_conversation", conversation=mine["Vera"])
    assert "Vera migrate" in read and "Vera is done." in read and "Vera.txt" in read
    artifacts = {a["session_id"]: a["id"] for a in await db.list_artifacts(user_id=bench.me)}
    assert "secret figures" in await app.text("read_artifact", artifact=artifacts[mine["Vera"]])
    missing = await app.call("read_conversation", conversation="nope")
    for hidden in ("Pete", "Quinn"):
        assert await app.call("read_conversation", conversation=mine[hidden]) == missing
        assert (await app.call("read_artifact", artifact=artifacts[mine[hidden]]))["isError"]

    assert re.search(r"Pete: .*\n  Past work: private", await app.text("list_agents"))
    await db.update_agent(bench.agents["Pete"], channels_may_read=1)
    assert mine["Pete"] in await app.text("find_work", query="migrate"), "the setting was not asked again"


async def test_the_app_is_told_what_each_agent_is_for_and_can_reach(bench):  # noqa: F811
    db, agents = bench.db, bench.agents
    await db.update_agent(agents["Vera"], description="Reads mail\nand plans the week")
    await db.update_agent(agents["Pete"], description="", channels_may_read=0)
    at = datetime.now(UTC).isoformat()

    async def connect(kind: str, account: str, **fields) -> str:
        id = f"{kind}-{account}"
        await db.save_connector_installation(
            installation_id=id, kind=kind, label=account, external_account_id=account,
            auth_type="oauth", secret_encrypted="x", created_at=at, user_id=bench.me,
        )
        if fields:
            await db.update_connector_installation(id, **fields)
        return id

    both = [await connect("github", "a@secret.example"), await connect("github", "b@secret.example")]
    lapsed = await connect("gmail", "c@secret.example", needs_reconnect=True)
    for id in (*both, lapsed):
        await db.set_agent_connector(agents["Vera"], id, True)

    said = await bench.apps[0].text("list_agents")
    vera, pete = re.split(r"\n(?=- )", said)
    assert vera == (
        "- Vera: Reads mail and plans the week\n  Connected to: GitHub\n  Past work: can be read"
    )
    assert "secret.example" not in said, "the account behind a connector was named"
    assert "Ask the person" in pete and "find_work" not in pete and "Past work: private" in pete
    assert "Connected to" not in pete

    await db.update_agent(agents["Pete"], channels_may_read=1)
    assert "`find_work` with agent Pete" in await bench.apps[0].text("list_agents")


async def test_a_channel_reads_its_own_conversations_whatever_the_setting(bench, ledger):  # noqa: F811
    app = bench.apps[0]
    await bench.db.update_agent(bench.agents["Vera"], channels_may_read=0)
    conversation, _ = await _answered(bench, "what is 2 + 2?", "It is 4.")
    read = await app.text("read_conversation", conversation=conversation)
    assert "2 + 2" in read and "It is 4." in read
    assert "about this conversation" not in read and "[channel:" not in read, "Octopus's own words were shown as the person's"
    assert conversation in await app.text("list_conversations")


async def test_its_own_work_is_found_under_the_id_that_continues_it(bench, ledger):  # noqa: F811
    conversation, script = await _answered(bench, "find the leak", "Found it.")
    await until("the Ledger", lambda: bench.db.get_ledger_item(script.session_id))
    await asyncio.sleep(0.2)
    found = await bench.apps[0].text("find_work", query="leak")
    assert conversation in found and script.session_id not in found and "can be continued" in found


async def test_a_long_conversation_is_read_in_pages(bench):  # noqa: F811
    app = bench.apps[0]
    conversation, script = await _answered(bench, "line 0", "reply 0")
    for n in range(1, 25):
        await app.call("ask_agent", conversation=conversation, message=f"line {n}")
        await script.turn()
        await script.says(f"reply {n}")
        await script.ends()
        await until("the answer", lambda: not bench.channels.working(script.session_id))
    seen, before = [], None
    for _ in range(10):
        page = await app.text("read_conversation", conversation=conversation, **({"before": before} if before else {}))
        seen = re.findall(r"reply (\d+)", page) + seen
        more = re.search(r"before=(\d+)", page)
        if not more:
            break
        before = int(more[1])
    assert seen == [str(n) for n in range(25)]


# ---------------------------------------------------------------------- files


async def _ask_with_files(b, **arguments):
    result = await b.apps[0].call("ask_agent", agent="Vera", message="look", attach=True, **arguments)
    return _link(result), _conversation(result)


async def test_the_agent_starts_only_once_the_files_are_there(bench):  # noqa: F811
    app = bench.apps[0]
    link, conversation = await _ask_with_files(bench, documents=[{"name": "a.txt", "text": "A"}])
    assert await bench.sessions() == 0
    assert "state: waiting_for_files" in await app.text("check", conversation=conversation)
    page = await bench.http.get(link)
    assert page.status_code == 200 and "look" not in page.text, "the page shows the conversation"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    r = await bench.http.post(link, files=[("files", ("p.png", PNG)), ("files", ("q.png", PNG))])
    assert r.status_code == 200, r.text
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    assert c["id"] == conversation
    script = bench.script(c["session_id"])
    await script.turn()
    assert await script.attachments() == [("a.txt", b"A"), ("p.png", PNG), ("q.png", PNG)]
    # Once.
    assert (await bench.http.get(link)).status_code == 410
    assert (await bench.http.post(link, files=[("files", ("p.png", PNG))])).status_code == 410


async def test_files_can_join_a_conversation_under_way(bench):  # noqa: F811
    conversation, script = await _answered(bench, "hi", "Hello.")
    result = await bench.apps[0].call("ask_agent", conversation=conversation, message="this one", attach=True)
    assert _conversation(result) == conversation
    assert "waiting_for_files" in await bench.apps[0].text("check", conversation=conversation)
    r = await bench.http.post(_link(result), files=[("files", ("p.png", PNG))])
    assert r.status_code == 200
    assert "this one" in await script.turn()


async def test_a_link_runs_out(bench, monkeypatch):  # noqa: F811
    monkeypatch.setattr("server.channels.desk.DROP_MINUTES", -1)
    link, conversation = await _ask_with_files(bench)
    assert (await bench.http.get(link)).status_code == 410
    assert (await bench.http.post(link, files=[("files", ("p.png", PNG))])).status_code == 410
    result = await bench.apps[0].call("check", conversation=conversation)
    assert result["isError"] and "Ask again" in result["content"][0]["text"]


async def test_what_the_page_refuses_leaves_the_link_usable(bench, monkeypatch):  # noqa: F811
    link, _ = await _ask_with_files(bench)
    monkeypatch.setattr(web, "MAX_FILE_BYTES", 100)
    for files, status in (
        ([], 400),
        ([("files", ("empty.txt", b""))], 400),
        ([("files", ("big.bin", b"x" * 101))], 413),
        ([("files", (f"{n}.txt", b"x")) for n in range(11)], 400),
    ):
        r = await bench.http.post(link, files=files) if files else await bench.http.post(link, data={"x": "y"})
        assert r.status_code == status, (files, r.text)
        assert isinstance(r.json()["detail"], str)
    monkeypatch.setattr(web, "MAX_DROP_BYTES", -70_000)
    assert (await bench.http.post(link, files=[("files", ("p.txt", b"x"))])).status_code == 413
    monkeypatch.undo()
    instance.draining_since = datetime.now(UTC).isoformat()
    assert (await bench.http.post(link, files=[("files", ("p.png", PNG))])).status_code == 503
    instance.draining_since = None
    assert (await bench.http.post(link, files=[("files", ("p.png", PNG))])).status_code == 200


async def test_a_link_does_not_outlive_its_connection(bench):  # noqa: F811
    link, _ = await _ask_with_files(bench)
    await bench.disconnect()
    assert (await bench.http.get(link)).status_code == 410


async def test_a_picture_comes_back_as_one_with_a_link_beside_it(bench):  # noqa: F811
    app = bench.apps[0]
    conversation = _conversation(await app.call("ask_agent", agent="Vera", message="draw"))
    [c] = await bench.db.list_channel_conversations(bench.channel["id"])
    script = bench.script(c["session_id"])
    await script.turn()
    await script.publishes("chart.png", PNG)
    await script.publishes("page.html", b"<script>alert(1)</script>")
    await script.says("Here.")
    await script.ends()
    await until("the answer", lambda: not bench.channels.working(c["session_id"]))
    result = await app.call("check", conversation=conversation)
    words, picture, _ = result["content"]
    assert picture["type"] == "image" and picture["mimeType"] == "image/png"
    chart, page = re.findall(r"\((http\S+)\)", words["text"])
    r = await bench.http.get(chart)
    assert r.content == PNG and r.headers["content-type"] == "image/png"
    # Nothing an Agent wrote runs on Octopus's own address.
    r = await bench.http.get(page)
    assert r.headers["content-disposition"].startswith("attachment")
    assert "html" not in r.headers["content-type"]

    token = chart.split("token=")[1]
    assert (await bench.http.get(chart.replace(token, token[:-1] + ("0" if token[-1] != "0" else "1")))).status_code == 404
    for bad in ("", "a.b.c", "x"):
        assert (await bench.http.get("/channels/file", params={"token": bad})).status_code == 404
    await bench.disconnect()
    assert (await bench.http.get(chart)).status_code == 404, "Disconnect left a way in"


def test_a_file_link_works_for_a_day(monkeypatch):
    monkeypatch.setattr("server.config.settings.master_key", "k")
    token = links.file_link({"id": "c1", "origin": "http://here.test"}, "a1").split("token=")[1]
    assert links.file_grant(token) == links.FileGrant("a1", "c1")
    late = time.time() + links.FILE_SECONDS + 1
    monkeypatch.setattr(links.time, "time", lambda: late)
    assert links.file_grant(token) is None
