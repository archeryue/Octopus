"""The Channel System (docs/plans/channels.md): the conformance suite over two
fake tools that differ in every trait, and what the suite cannot say because it
only ever looks from outside."""

from __future__ import annotations

import ast
import asyncio
import html as html_module
import json
import re
from pathlib import Path

import pytest

import server.channels
from server import bootstrap, crypto, deps, token_rotation
from server.agent_manager import AgentManager
from server.channels.adapters.mcp import McpAdapter
from server.channels.conformance import CASES
from server.channels.contract import Inbound, InboundFile, Question, Rejected
from server.channels.core import ChannelError, _as_answer, _mentioned
from server.channels.outbox import now
from server.channels.render import pieces, render
from server.config import settings
from server.crypto import decrypt, encrypt
from server.database import Database
from server.instance import instance
from server.users import UserManager
from tests.channel_bench import OWNER, Bench, FakeChat, FakeFetcher, until
from tests.channel_mcp import McpBench

HERE = "http://here.test"


@pytest.fixture
async def accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr("server.channels.outbox.RETRY_SECONDS", (0.01,))
    crypto._MASTER_CACHE.clear()
    db = Database(":memory:")
    await db.initialize()
    users = UserManager(db)
    deps.set_user_manager(users)
    me = await users.create_user(username="archer", password="password1")
    other = await users.create_user(username="vera", password="password2")
    yield db, me["id"], other["id"]
    instance.draining_since = None
    deps.set_user_manager(None)
    crypto._MASTER_CACHE.clear()
    await db.close()


@pytest.fixture(params=[FakeChat, FakeFetcher, McpAdapter], ids=lambda a: a.kind.kind)
async def bench(request, accounts, monkeypatch):
    db, me, other = accounts
    if request.param is McpAdapter:
        # A call answers at once here; `check` does the waiting.
        monkeypatch.setattr("server.channels.adapters.mcp.WAIT_SECONDS", 0)
        b: Bench = McpBench(db, me, other)
    else:
        b = Bench(db, me, other, request.param())
    await b.open()
    yield b
    await b.close()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
async def test_conforms(case, bench):
    await case(bench)


# ------------------------------------------------------------- one contract


def _imports(source: str) -> set[str]:
    """What a module in `server/channels/adapters/` imports of Octopus."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level:
            found.add(("." * node.level) + (node.module or ""))
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "server":
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.split(".")[0] == "server"}
    return found


def test_an_adapter_imports_the_contract_and_nothing_else_of_octopus():
    """What an adapter needs is in the contract, or the contract is wrong."""
    allowed = {"..contract", "server.channels.contract"}
    assert _imports("from ..core import channel_manager\nimport server.database") - allowed
    adapters = Path(server.channels.__file__).parent / "adapters"
    for path in adapters.glob("*.py"):
        assert _imports(path.read_text()) <= allowed, path.name


def test_no_code_outside_an_adapter_names_its_kind():
    """A difference between tools is a trait on `ChannelKind`. `if kind ==
    "slack"` anywhere else is the second implementation beginning."""
    root = Path(server.channels.__file__).parent.parent
    kinds = {p.stem for p in (root / "channels" / "adapters").glob("*.py")} - {"__init__"}
    shared = [*(root / "channels").glob("*.py"), root / "db" / "channels.py"]
    for path in shared:
        named = {
            n.value for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Constant)
        } & kinds
        assert not named, f"{path.name} names {named}"


# --------------------------------------------------------------- Markdown


@pytest.mark.parametrize(
    "source, html, mrkdwn",
    [
        ("**b** *i* ~~s~~ `a<b`", "<b>b</b> <i>i</i> <s>s</s> <code>a&lt;b</code>",
         "*b* _i_ ~s~ `a&lt;b`"),
        ("[x](https://a.b/?c=1&d=2)", '<a href="https://a.b/?c=1&amp;d=2">x</a>',
         "<https://a.b/?c=1&amp;d=2|x>"),
        # A link a tool would refuse, or that goes nowhere, is its words.
        ("[x](server/main.py)", "x", "x"),
        ("## A **bold** one", "<b>A bold one</b>", "*A bold one*"),
        ("- one\n- two\n  - deep", "• one\n• two\n  • deep", "• one\n• two\n  • deep"),
        ("0. zero\n1. one", "0. zero\n1. one", "0. zero\n1. one"),
        # An answer that is a number, which Markdown reads as an empty list.
        ("7.", "7.", "7."),
        ("> said", "<blockquote>said</blockquote>", "> said"),
        ("```py\nx < 1\n```", "<pre>x &lt; 1</pre>", "```\nx &lt; 1\n```"),
        # Never the tool's own markup out of an Agent's words.
        ("<script>hi</script> & <!channel>", "&lt;script&gt;hi&lt;/script&gt; &amp; &lt;!channel&gt;",
         "&lt;script&gt;hi&lt;/script&gt; &amp; &lt;!channel&gt;"),
        # Markdown that draws nothing is not an empty message.
        ("[a]: https://a.b", "[a]: https://a.b", "[a]: https://a.b"),
    ],
)
def test_markdown_in_each_markup(source, html, mrkdwn):
    assert pieces(source, "html", None) == [html]
    assert pieces(source, "mrkdwn", None) == [mrkdwn]


def test_a_table_is_laid_out_where_a_tool_cannot_draw_one():
    source = "| name | n |\n|---|---|\n| **a** | 1 |\n| bcdef | 22 |"
    assert pieces(source, "html", None) == [
        "<pre>name   n\n-----  --\na      1\nbcdef  22</pre>"
    ]


@pytest.mark.parametrize("markup", ["markdown", "html", "mrkdwn", "plain"])
@pytest.mark.parametrize(
    "source",
    [
        "word " * 900,
        "x" * 5000,  # nowhere to cut
        "```\n" + "a < b && c\n" * 300 + "```",
        "\n".join(f"- item **{n}** & more" for n in range(300)),
        "para one\n\n" + "`code` " * 400 + "\n\n" + "tail",
        "&" * 1200,  # each is five characters once escaped
    ],
)
def test_every_piece_fits_and_nothing_is_lost(source, markup):
    out = pieces(source, markup, 400)
    assert len(out) > 1
    assert all(0 < len(p) <= 400 for p in out), [len(p) for p in out]

    def letters(s: str) -> str:
        bare = re.sub(r"</?[a-z]+>", "", s) if markup == "html" else s
        return re.sub(r"[^a-z0-9&<]", "", html_module.unescape(bare).lower())

    assert letters("".join(out)) == letters(render(source, markup))


# --------------------------------------------------------- what a person says


AGENTS = [{"name": "Vera"}, {"name": "Vera Two"}, {"name": "码农"}]


@pytest.mark.parametrize(
    "text, name, rest",
    [
        ("@Vera look", "Vera", "look"),
        ("vera: look", "Vera", "look"),
        ("Vera Two: look\nhere", "Vera Two", "look\nhere"),
        ("@码农 看看", "码农", "看看"),
        ("Note: buy milk", None, "Note: buy milk"),
        ("Veranda: is nobody", None, "Veranda: is nobody"),
        ("@Vera-x hi", None, "@Vera-x hi"),
        ("I asked Vera: no", None, "I asked Vera: no"),
    ],
)
def test_who_a_message_names(text, name, rest):
    agent, said = _mentioned(text, AGENTS)
    assert (agent["name"] if agent else None, said) == (name, rest)


@pytest.mark.parametrize(
    "said, multiple, answer",
    [
        ("2", False, (["Tue"], None)),
        ("tue", False, (["Tue"], None)),
        ("1, 3", True, (["Mon", "Wed"], None)),
        ("Mon and Tue", True, (["Mon", "Tue"], None)),
        ("4", False, ([], "4")),
        ("1, 3", False, ([], "1, 3")),
        ("whenever", True, ([], "whenever")),
    ],
)
def test_how_words_answer_a_question(said, multiple, answer):
    q = Question(id="q", text="?", options=("Mon", "Tue", "Wed"), multiple=multiple)
    got = _as_answer(q, said)
    assert (got["selected"], got["text"]) == answer


# ---------------------------------------------------- the core, from inside


@pytest.fixture
async def chat(accounts):
    db, me, other = accounts
    b = Bench(db, me, other, FakeChat())
    await b.open()
    yield b
    await b.close()


async def _exchange(b: Bench, text: str, reply: str, thread: str = "t1"):
    await b.send(text, thread=thread)
    agent = await b.agent(thread)
    await agent.turn()
    await agent.says(reply)
    await agent.ends()
    await b.sees(thread=thread)
    return agent


async def _status(b: Bench) -> dict:
    row = await b.db.get_channel(b.connections[0][0], user_id=b.me)
    assert row is not None
    return row


async def test_a_token_is_stored_encrypted_and_never_in_the_channel(chat):
    row = await _status(chat)
    assert row["config"] == {"name": "bot"} and "token-0" not in json.dumps(row)
    blob = await chat.db.channel_secret(row["id"])
    assert "token-0" not in blob
    assert json.loads(decrypt(blob, await deps.data_key_for(chat.me))) == {"token": "token-0"}


async def test_a_bad_token_makes_no_channel(chat):
    with pytest.raises(ChannelError, match="does not know this token"):
        await chat.channels.connect(
            "fakechat", {"name": "b", "token": "bad"}, agents=chat.reached,
            origin=HERE, user_id=chat.me,
        )
    with pytest.raises(ChannelError, match="Bot token is required"):
        await chat.channels.connect(
            "fakechat", {"name": "b", "token": " "}, agents=chat.reached,
            origin=HERE, user_id=chat.me,
        )
    with pytest.raises(ChannelError):
        await chat.channels.connect(
            "nothing", {}, agents=chat.reached, origin=HERE, user_id=chat.me
        )
    with pytest.raises(ChannelError, match="at least one Agent"):
        await chat.channels.connect(
            "fakechat", {"name": "b", "token": "t"}, agents=[], origin=HERE, user_id=chat.me
        )
    assert len(await chat.db.list_channels(user_id=chat.me)) == 1


async def test_another_accounts_channel_is_not_found(chat):
    cid = chat.connections[0][0]
    for attempt in (
        chat.channels.update_channel(chat.channel["id"], name="x", agents=[], user_id=chat.other),
        chat.channels.disconnect(cid, user_id=chat.other),
        chat.channels.pairing_code(cid, user_id=chat.other),
        chat.channels.connect(
            "fakechat", {"name": "b", "token": "t"}, agents=chat.reached, origin=HERE,
            user_id=chat.other,
        ),
    ):
        with pytest.raises(ChannelError) as refused:
            await attempt
        assert refused.value.status_code == 404
    assert (await _status(chat))["status"] == "active"


async def test_a_pairing_code_works_once_and_replaces_the_person(chat):
    cid = chat.connections[0][0]
    code = (await chat.channels.pairing_code(cid, user_id=chat.me))
    assert code["link"] == f"https://fake.chat/bot?start={code['code']}"
    await chat.send(f"/start {code['code']}", sender="new-phone", thread="p2")
    [hello] = await chat.sees(thread="p2")
    assert "Vera and Pete" in hello.text
    # The old sender is a stranger now, and the code is spent.
    await chat.send("Vera: me again")
    await chat.sees_nothing()
    await chat.send(code["code"], sender="thief", thread="p3")
    await chat.sees_nothing(thread="p3")
    assert (await _status(chat))["strangers"] == 2


async def test_an_expired_pairing_code_is_nothing(chat, monkeypatch):
    monkeypatch.setattr("server.channels.core.PAIRING_MINUTES", -1)
    code = await chat.channels.pairing_code(chat.connections[0][0], user_id=chat.me)
    await chat.send(code["code"], sender="late", thread="p2")
    await chat.sees_nothing(thread="p2")


async def test_a_disabled_accounts_channel_answers_nobody(chat):
    await deps.get_user_manager().set_disabled(chat.me, True)
    await chat.send("Vera: hello")
    await chat.sees_nothing()
    assert await chat.sessions() == 0


async def test_an_agent_taken_off_the_channel_is_out_of_reach_at_once(chat):
    await _exchange(chat, "Vera: hi", "Hello.")
    await chat.channels.update_channel(
        chat.channel["id"], name="Mine", agents=[chat.agents["Pete"]], user_id=chat.me
    )
    await chat.send("still there?")
    [refused] = await chat.sees()
    assert "no longer reaches" in refused.text
    # One Agent left, so nobody is asked which.
    await _exchange(chat, "hello", "Pete here.", thread="t2")
    assert await chat.agent_name("t2") == "Pete"


async def test_a_message_too_long_is_refused_and_not_cut(chat):
    await chat.send("Vera: " + "x" * 33_000)
    [refused] = await chat.sees()
    assert "33,006 characters" in refused.text
    assert await chat.sessions() == 0


async def test_a_channel_works_on_so_much_at_once(chat, monkeypatch):
    monkeypatch.setattr("server.channels.core.MAX_EXCHANGES", 2)
    for t in ("a", "b"):
        await chat.send("Vera: go", thread=t)
        await (await chat.agent(t)).turn()
    await chat.send("Vera: go", thread="c")
    [refused] = await chat.sees(thread="c")
    assert "already being worked on" in refused.text
    # More for one of them is not one more.
    await chat.send("and this", thread="a")
    await chat.sees_nothing(thread="a")


async def test_a_file_that_cannot_be_fetched_sends_nothing(chat):
    async def fetch() -> bytes:
        raise RuntimeError("the link has expired")

    message = Inbound(
        event_id="f1", sender=OWNER, thread_key="t1", text="Vera: look",
        files=(InboundFile("a.png", fetch),),
    )
    receipt = await chat.channels.receive(chat.connections[0][0], message)
    assert receipt.state == "refused"
    [told] = await chat.sees()
    assert "the link has expired" in told.text and "nothing was sent" in told.text
    agent = await chat.agent()
    assert agent.prompts.empty()
    # Nor is an empty session left open for it.
    await until("put away", lambda: agent.session_id not in chat.mgr.sessions)


async def test_a_crashed_turn_is_told_and_the_conversation_goes_on(chat):
    await chat.send("Vera: hi")
    agent = await chat.agent()
    await agent.turn()
    await agent.fails()
    [told] = await chat.sees()
    assert "ended with an error" in told.text
    await _exchange(chat, "again", "Fine now.")


async def test_a_chat_that_is_gone_does_not_stop_the_others(chat):
    chat.adapter.gone.add("t1")
    await chat.send("Vera: hi")
    agent = await chat.agent()
    await agent.turn()
    await agent.says("Hello.")
    await agent.ends()
    await _exchange(chat, "Vera: hi", "Hello.", thread="t2")
    rows = await chat.db.channel_messages_after(chat.connections[0][0], "t1", 0)
    assert [r["refused"] for r in rows] == ["the chat is gone"]


async def test_a_retry_goes_on_from_the_part_the_tool_took(chat):
    body = "\n\n".join(c * 700 for c in "abc")
    await chat.send("Vera: go")
    agent = await chat.agent()
    await agent.turn()
    took = chat.adapter.deliver
    calls = 0

    async def flaky(connection, thread, part):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost the line")
        await took(connection, thread, part)

    chat.adapter.deliver = flaky
    await agent.says(body)
    await agent.ends()
    seen = await chat.sees(3)
    assert [s.text[0] for s in seen] == ["a", "b", "c"]
    await chat.sees_nothing()


async def test_a_revoked_token_stops_the_connection_and_says_why(chat):
    async def revoked(connection, inbox):
        raise Rejected("Fakechat no longer accepts this token.")

    chat.adapter.run = revoked
    cid = chat.connections[0][0]
    await chat.channels._close(cid)
    chat.channels._open(await _status(chat))
    async def failed():
        row = await _status(chat)
        return row if row["status"] == "error" else None
    assert (await until("an error", failed))["error"] == "Fakechat no longer accepts this token."
    assert chat.channels._runners[cid][0].done()


async def test_a_line_that_drops_is_opened_again(chat, monkeypatch):
    monkeypatch.setattr("server.channels.core.RESTART_SECONDS", (0.01,))
    real, falls = chat.adapter.run, []

    async def drops(connection, inbox):
        if len(falls) < 2:
            falls.append(1)
            raise ConnectionError("reset by peer")
        await real(connection, inbox)

    chat.adapter.run = drops
    await chat.channels._close(chat.connections[0][0])
    chat.channels._open(await _status(chat))
    await _exchange(chat, "Vera: hi", "Hello.")
    assert len(falls) == 2 and (await _status(chat))["status"] == "active"


async def test_what_a_schedule_set_there_says_arrives_there(chat):
    await chat.send("Vera: remind me")
    agent = await chat.agent()
    await agent.turn()
    await chat.db.save_schedule(
        "sch1", agent_id=chat.agents["Vera"], name="tea", prompt="tea",
        created_at=now(), cron="0 9 * * *", origin_session_id=agent.session_id,
    )
    await agent.says("I will.")
    await agent.ends()
    await chat.sees()
    await asyncio.sleep(0.05)
    assert await chat.is_open(agent.session_id), "put away with a schedule reporting to it"
    await chat.mgr.start_message(agent.session_id, "[scheduled:tea — daily]\ntea")
    await agent.turn()
    await agent.says("Tea time.")
    await agent.ends()
    [seen] = await chat.sees()
    assert seen.text == "Tea time."


async def test_what_is_typed_in_octopus_stays_in_octopus(chat):
    agent = await _exchange(chat, "Vera: hi", "Hello.")
    await until("put away", lambda: agent.session_id not in chat.mgr.sessions)
    await chat.mgr.unarchive_session(agent.session_id, user_id=chat.me)
    await chat.mgr.start_message(agent.session_id, "and from my desk")
    await agent.turn()
    await agent.says("Only here.")
    await agent.ends()
    await chat.sees_nothing()


async def test_a_message_behind_one_typed_in_octopus_gets_its_own_answer(chat):
    """The person is using the session on the web when a message arrives from
    the tool: the web turn's words are not the tool's answer."""
    agent = await _exchange(chat, "Vera: hi", "Hello.")
    await until("put away", lambda: agent.session_id not in chat.mgr.sessions)
    await chat.mgr.unarchive_session(agent.session_id, user_id=chat.me)
    await chat.mgr.start_message(agent.session_id, "from my desk")
    await agent.turn()
    await chat.send("from my phone")
    await agent.says("For the desk.")
    await agent.ends()
    assert "from my phone" in await agent.turn()
    await agent.says("For the phone.")
    await agent.ends()
    [seen] = await chat.sees()
    assert seen.text == "For the phone."


async def test_a_message_arriving_as_it_is_put_away_is_answered(chat, monkeypatch):
    """Between leaving the live sessions and being written down as archived."""
    held, go = asyncio.Event(), asyncio.Event()
    real = chat.db.update_session_field

    async def slow(session_id, **fields):
        if fields.get("archived") is True:
            held.set()
            await go.wait()
        await real(session_id, **fields)

    monkeypatch.setattr(chat.db, "update_session_field", slow)
    agent = await _exchange(chat, "Vera: hi", "Hello.")
    await asyncio.wait_for(held.wait(), 5)
    sending = asyncio.create_task(chat.send("one more thing"))
    await asyncio.sleep(0.05)
    go.set()
    await sending
    assert "one more thing" in await agent.turn()
    await agent.says("Sure.")
    await agent.ends()
    [seen] = await chat.sees()
    assert seen.text == "Sure."


async def test_disconnecting_keeps_its_conversations_in_octopus(chat):
    agent = await _exchange(chat, "Vera: hi", "Hello.")
    await chat.disconnect()
    assert await chat.db.list_channels(user_id=chat.me) == []
    assert await chat.db.channel_secret(chat.connections[0][0]) is None
    assert await chat.db.count_messages(agent.session_id) > 0


async def test_a_token_rotation_rekeys_a_channels_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_token", "old-token-0123456789")
    db = Database(":memory:")
    await db.initialize()
    await db.create_channel(
        channel_id="k", user_id=None, name="c", agents=[], kind="x", label="x", config={},
        pairing_link=None, origin=HERE, secret_encrypted=encrypt('{"token": "t"}', "old-token-0123456789"),
        now=now(),
    )
    for tables in (token_rotation._SECRET_COLUMNS, bootstrap._SECRET_COLUMNS):
        assert ("channel_secrets", "connection_id", "secret_encrypted") in tables
    await token_rotation._reencrypt_secrets(db, "old-token-0123456789", "new-token-0123456789")
    blob = await db.channel_secret("k")
    assert decrypt(blob, "new-token-0123456789") == '{"token": "t"}'
    await db.close()


async def test_an_agent_already_private_stays_unread_by_channels(tmp_path):
    """The upgrade: on for every Agent, except one whose person had closed it."""
    path = str(tmp_path / "old.db")
    db = Database(path)
    await db.initialize()
    agents = AgentManager(db)
    ids = [
        (await agents.create_agent(name=n, user_id=None, ledger_shared=shared))["id"]
        for n, shared in (("open", True), ("closed", False))
    ]
    await db.conn.execute("ALTER TABLE agents DROP COLUMN channels_may_read")
    await db.conn.commit()
    await db.close()
    for _ in range(2):  # and a second boot changes nothing
        db = Database(path)
        await db.initialize()
        got = [(await db.get_agent(i, user_id=None))["channels_may_read"] for i in ids]
        assert got == [True, False]
        await db.close()


async def test_the_apps_that_shared_a_channel_get_one_each(tmp_path):
    """The upgrade from 2026-12-10, when a Channel held any number of apps.
    What an app holds is by its own id, so it stays signed in."""
    path = str(tmp_path / "old.db")
    db = Database(path)
    await db.initialize()
    agents = AgentManager(db)
    agent = (await agents.create_agent(name="Vera", user_id=None))["id"]
    for sql, rows in (
        (
            "INSERT INTO channels (id, name, agents, created_at) VALUES (?, ?, ?, ?)",
            [("old", "Personal", json.dumps([agent]), "1"), ("empty", "Test", "[]", "2")],
        ),
        (
            "INSERT INTO oauth_clients (id, metadata, created_at) VALUES (?, ?, '1')",
            [
                ("c-g", json.dumps({"redirect_uris": ["https://google.example/cb"]})),
                ("c-c", json.dumps({"redirect_uris": ["https://claude.example/cb"]})),
            ],
        ),
        (
            "INSERT INTO channel_connections (id, channel_id, kind, label, config, origin, created_at) "
            "VALUES (?, 'old', 'mcp', ?, ?, ?, '3')",
            [
                ("g", "Google", '{"client_id": "c-g"}', HERE),
                ("c", "Claude", '{"client_id": "c-c"}', HERE),
            ],
        ),
        (
            "INSERT INTO oauth_tokens (token_hash, kind, client_id, connection_id, user_id, resource, "
            "created_at, expires_at) VALUES (?, 'refresh', ?, ?, 'u', 'r', '1', '9')",
            [("h-g", "c-g", "g"), ("h-c", "c-c", "c")],
        ),
        (
            "INSERT INTO sessions (id, name, working_dir, created_at) VALUES (?, 's', '/', '1')",
            [("s1",), ("s2",)],
        ),
        (
            "INSERT INTO channel_conversations (id, channel_id, session_id, agent_id, created_at) "
            f"VALUES (?, 'old', ?, '{agent}', '4')",
            [("begun-by-g", "s1"), ("begun-by-c", "s2")],
        ),
        (
            "INSERT INTO channel_exchanges (id, conversation_id, connection_id, thread_key, state, "
            "started_at) VALUES (?, ?, ?, 't', 'answered', ?)",
            [("e2", "begun-by-g", "c", "6"), ("e1", "begun-by-g", "g", "5")],
        ),
        (
            "INSERT INTO channel_addresses (connection_id, thread_key, conversation_id) VALUES (?, ?, ?)",
            [("c", "begun-by-c", "begun-by-c")],
        ),
    ):
        await db.conn.executemany(sql, rows)
    await db.conn.commit()
    await db.close()
    for _ in range(2):  # and a second boot changes nothing
        db = Database(path)
        await db.initialize()
        got = {r["id"]: r for r in await db.list_channels(user_id=None)}
        assert {i: (r["name"], r["agents"], r["config"]["host"]) for i, r in got.items()} == {
            "g": ("Google", [agent], "google.example"),
            "c": ("Claude", [agent], "claude.example"),
        }
        assert await db.signed_in_channels("2") == {"g", "c"}
        for channel in ("g", "c"):
            [mine] = await db.list_channel_conversations(channel)
            assert mine["id"] == f"begun-by-{channel}"
        assert [tuple(r) for r in await db._all("SELECT COUNT(*) FROM channels")] == [(2,)]
        await db.close()
