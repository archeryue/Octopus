"""Real-CLI tests for asking the person with `octox ask` (octo-cli.md §8).

The CLIs' own question tools are switched off in Octopus; a model asks with
`octox ask`, which puts a form in front of the person and returns at once. The
model ends its turn; the person's answer arrives later as a new turn marked
`[user-answer question=<id>]`. The claim settled here, on both CLIs, is that a
*model*, with nothing but its `octox` guide, does that whole loop: asks with
options, stops, and acts on the answer that comes back.

A real FastAPI is served on an ephemeral port carrying `/api/v1`, as in
`test_octo_real.py`; `callback_base` points at it through `settings.port`.
The person's answer is given the way the form gives it
(`session_manager.answer_question(…, by_person=True)`).
"""

from __future__ import annotations

import asyncio
import glob
import os

import pytest

from server import api_v1, deps
from server.config import settings
from server.database import Database
from server.session_manager import session_manager
from tests.callback_api import start_callback_api

for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")

pytestmark = pytest.mark.real

PROMPT = (
    "I want a one-line status banner for our CLI, and its colour is my "
    "decision, not yours. Ask me which colour I want with `octox ask`, giving "
    "exactly two options: red and blue. Then end your turn and wait for my "
    "answer. When my answer arrives, reply with just the colour word I chose, "
    "in lower case, and nothing else."
)


async def _bootstrap(tmp_path, monkeypatch):
    # The turn must learn its identity from what Octopus injects, not from a
    # token the test runner happens to carry.
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    deps.forget_accounts_exist()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await session_manager.stop_all_held_processes()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _ask_answer_and_check(db, session_id: str) -> None:
    async for _event in session_manager.send_message(session_id, PROMPT):
        pass

    messages = await db.load_messages(session_id)
    calls = [m["octo"] for m in messages if m.get("type") == "tool_use" and m.get("octo")]
    assert any(c["noun"] == "ask" for c in calls), (
        "the model never ran `octox ask`: "
        f"{[m.get('tool_input') for m in messages if m.get('type') == 'tool_use']}"
    )
    session = session_manager.sessions[session_id]
    pending = list(session._pending_questions.items())
    assert len(pending) == 1, f"expected one question waiting for the person, got {pending}"
    qid, question = pending[0]
    assert question.answer_as_turn, "an `octox ask` question is answered as a new turn"
    labels = [o.get("label", "").lower() for q in question.questions for o in q.get("options") or []]
    assert {"red", "blue"} <= set(labels), labels

    # The person picks blue, as the form would send it.
    assert await session_manager.answer_question(
        session_id, qid, [{"selected": ["blue"], "text": None}], by_person=True
    )

    marker = f"[user-answer question={qid}]"
    deadline = asyncio.get_running_loop().time() + 240.0
    reply = ""
    while asyncio.get_running_loop().time() < deadline:
        rows = await db.load_messages(session_id)
        at = next(
            (m["seq"] for m in rows
             if m.get("role") == "user" and isinstance(m.get("content"), str)
             and m["content"].startswith(marker)),
            None,
        )
        if at is not None:
            reply = " ".join(
                m["content"] for m in rows
                if m["seq"] > at and m.get("role") == "assistant"
                and m.get("type") == "text" and isinstance(m.get("content"), str)
            )
            if reply and session.status.value == "idle":
                break
        await asyncio.sleep(1.0)
    else:
        raise AssertionError(
            f"no answered turn finished in time; last reply {reply!r}; "
            f"rows {[(m['seq'], m.get('role'), m.get('type'), str(m.get('content'))[:80]) for m in rows]}"
        )
    assert "blue" in reply.lower() and "red" not in reply.lower(), reply
    # The question was answered once, and the form row says so.
    assert not session._pending_questions
    assert any(m.get("type") == "question_answer" for m in await db.load_messages(session_id))


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_asks_with_octo_and_acts_on_the_answer(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="ask", working_dir=wd
        )
        await _ask_answer_and_check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_asks_with_octo_and_acts_on_the_answer(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="ask", working_dir=wd, backend="codex"
        )
        await _ask_answer_and_check(db, session.id)
    finally:
        await teardown()
