"""`octox ask` — an agent asking its person (octo-cli.md §8.3).

The question is put in front of the person as the same form as before, and
the call returns at once with its id. The answer — the person's, or the
auto-answer when nobody is there — is recorded in the transcript as always,
and then reaches the model as a new turn starting `[user-answer
question=<id>]`, through `start_message` like every other injection.

What is pinned here: the request the CLI builds from its arguments, what the
route refuses, that only an agent with the `ask` capability and only its own
session may ask, and both ways an answer comes back as a turn.
"""

from __future__ import annotations

import asyncio

import pytest

from server.agent_manager import AgentManager
from server.api_v1 import PREFIX
from server.config import settings
from server.mcp_identity import mint
from server.session_manager import session_manager
from tests.test_api_v1 import world  # noqa: F401  (fixture)
from tests.test_octo_cli import octo

URL = f"{PREFIX}/questions"

TWO = [{"label": "Postgres", "description": "the one we run"}, {"label": "SQLite"}]


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def turns(monkeypatch):
    """Every turn an injection starts, recorded instead of run."""
    started: list[tuple[str, str]] = []

    async def start_message(session_id, prompt, *args, **kwargs):
        started.append((session_id, prompt))

    monkeypatch.setattr(session_manager, "start_message", start_message)
    return started


async def _rows(session_id: str) -> list[dict]:
    return await session_manager.db.load_messages(session_id)


# --------------------------------------------------------------- asking


async def test_a_question_is_a_form_and_the_call_returns_at_once(world, turns):  # noqa: F811
    c, vera = world["c"], world["vera"]
    sid = vera["session"].id
    r = await c.post(
        URL, headers=_as(vera["session_token"]),
        json={"questions": [{"question": "Which database?", "header": "DB", "options": TWO}]},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    qid = body["question_id"]
    assert body["session_id"] == sid
    assert f"[user-answer question={qid}]" in body["note"]
    assert "End your turn" in body["note"]

    session = session_manager.get_session(sid, vera["user"]["id"])
    pending = session._pending_questions[qid]
    assert pending.answer_as_turn is True
    assert pending.questions[0]["question"] == "Which database?"
    # The form is in the transcript, so a reload draws it again.
    form = [m for m in await _rows(sid) if m["type"] == "question_request"]
    assert [m["tool_use_id"] for m in form] == [qid]
    assert turns == [], "nothing starts until the person answers"


@pytest.mark.parametrize(
    "questions",
    [
        [],
        [{"question": "q", "options": TWO[:1]}],
        [{"question": "q", "options": TWO * 3}],
        [{"question": "", "options": TWO}],
        [{"question": "q", "options": TWO}] * 5,
    ],
    ids=["none", "one-option", "five-options", "empty-question", "five-questions"],
)
async def test_a_question_the_form_cannot_show_is_refused(world, questions):  # noqa: F811
    r = await world["c"].post(
        URL, headers=_as(world["vera"]["session_token"]), json={"questions": questions}
    )
    assert r.status_code == 422


async def test_only_its_own_person_and_only_with_the_capability(world):  # noqa: F811
    c, vera = world["c"], world["vera"]
    ask = {"questions": [{"question": "q", "options": TWO}]}
    # Another session's person, even of the same account: not there.
    other = await c.post(
        URL, headers=_as(vera["session_token"]), json={**ask, "session": vera["bare_session"].id}
    )
    assert other.status_code == 404
    # An agent without `ask`.
    mute = await AgentManager(world["db"]).create_agent(
        name="mute", user_id=vera["user"]["id"], capabilities=["bg"]
    )
    s = await session_manager.create_session(mute["id"], "mute's", vera["session"].working_dir)
    refused = await c.post(URL, headers=_as(mint(s.id, None, vera["user"]["id"])), json=ask)
    assert refused.status_code == 403
    assert "questions:write" in refused.json()["detail"]
    # Nor through another account's session.
    cross = await c.post(
        URL, headers=_as(world["archer"]["session_token"]), json={**ask, "session": vera["session"].id}
    )
    assert cross.status_code == 404


# --------------------------------------------------------------- answering


async def test_the_persons_answer_arrives_as_a_new_turn(world, turns):  # noqa: F811
    c, vera = world["c"], world["vera"]
    sid = vera["session"].id
    qid = (await c.post(
        URL, headers=_as(vera["session_token"]),
        json={"questions": [{"question": "Which database?", "options": TWO}]},
    )).json()["question_id"]

    answered = await c.post(
        f"/api/sessions/{sid}/questions/{qid}/answer", headers=_as(vera["token"]),
        json={"answers": [{"selected": ["Postgres"], "text": None}]},
    )
    assert answered.status_code == 200, answered.text

    # Visible in the transcript, as every answer is …
    answer_rows = [m for m in await _rows(sid) if m["type"] == "question_answer"]
    assert len(answer_rows) == 1 and answer_rows[0]["tool_use_id"] == qid
    text = answer_rows[0]["content"]
    assert "Postgres" in text
    # … and handed to the model as the next turn, marked.
    assert turns == [(sid, f"[user-answer question={qid}]\n{text}")]
    session = session_manager.get_session(sid, vera["user"]["id"])
    assert qid not in session._pending_questions
    # Answered once: a second answer finds nothing.
    again = await c.post(
        f"/api/sessions/{sid}/questions/{qid}/answer", headers=_as(vera["token"]),
        json={"answers": [{"selected": ["SQLite"], "text": None}]},
    )
    assert again.status_code == 404
    assert len(turns) == 1


async def test_the_auto_answer_arrives_as_a_new_turn_too(world, turns, monkeypatch):  # noqa: F811
    """Nobody there: the timeout's answer is delivered the same way, so the
    agent is never left without a turn to carry on in."""
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 0.05)
    c, vera = world["c"], world["vera"]
    sid = vera["session"].id
    qid = (await c.post(
        URL, headers=_as(vera["session_token"]),
        json={"questions": [{"question": "Which database?", "options": TWO}]},
    )).json()["question_id"]
    for _ in range(100):
        if turns:
            break
        await asyncio.sleep(0.02)
    assert len(turns) == 1
    assert turns[0][0] == sid
    assert turns[0][1].startswith(f"[user-answer question={qid}]\n")


async def test_a_question_that_waits_in_a_call_starts_no_turn(world, turns):  # noqa: F811
    """A connector action's confirmation is answered inside the call still
    running; it must not also start a turn."""
    vera = world["vera"]
    sid = vera["session"].id
    qid = await session_manager.create_pending_question(
        sid, [{"question": "Confirm?", "options": TWO}]
    )
    assert await session_manager.answer_question(
        sid, qid, [{"selected": ["Postgres"], "text": None}]
    )
    assert turns == []


# --------------------------------------------------------------- the CLI


async def test_octo_ask_builds_its_questions_in_command_line_order(world, capsys):  # noqa: F811
    vera = world["vera"]
    code, asked, err = await octo(
        world, capsys, "ask", "Which database?",
        "--option", "Postgres: the one we run", "--option", "SQLite", "--header", "DB",
        "--question", "Which features?", "--multi",
        "--option", "Search", "--option", "Sync: across devices", "--option", "Export",
        token=vera["session_token"],
    )
    assert code == 0, err
    session = session_manager.get_session(vera["session"].id, vera["user"]["id"])
    pending = session._pending_questions[asked["question_id"]]
    assert pending.questions == [
        {
            "question": "Which database?",
            "header": "DB",
            "multiSelect": False,
            "options": [
                {"label": "Postgres", "description": "the one we run"},
                {"label": "SQLite", "description": ""},
            ],
        },
        {
            "question": "Which features?",
            "multiSelect": True,
            "options": [
                {"label": "Search", "description": ""},
                {"label": "Sync", "description": "across devices"},
                {"label": "Export", "description": ""},
            ],
        },
    ]


async def test_octo_ask_explains_what_the_form_needs(world, capsys):  # noqa: F811
    t = world["vera"]["session_token"]
    code, _, err = await octo(world, capsys, "ask", "Which?", "--option", "only one", token=t)
    assert code != 0
    assert "2 to 4 --option" in err
    five = [a for n in range(5) for a in ("--question" if n else "", f"q{n}", "--option", "a", "--option", "b") if a]
    code, _, err = await octo(world, capsys, "ask", *five, token=t)
    assert code != 0
    assert "At most 4 questions" in err
    # Nothing reached the person.
    session = session_manager.get_session(world["vera"]["session"].id, world["vera"]["user"]["id"])
    assert session._pending_questions == {}
