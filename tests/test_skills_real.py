"""Skills on every engine, with a live model (skills.md §5, §8).

An Agent given a skill from the library knows what only the skill says — on
Claude Code through its plugin directory, on Codex and Antigravity through the
skills listed in its instructions. And an Agent that keeps a skill with
`octox skills write` uses it on its next turn.
"""

from __future__ import annotations

import os

import pytest

from server import api_v1, deps
from server.agent_manager import AgentManager
from server.config import settings
from server.database import Database
from server.session_manager import session_manager
from tests.callback_api import start_callback_api

pytestmark = pytest.mark.real

WORD = "TANGERINE-42"
SKILL_MD = (
    "---\nname: octopus-word\ndescription: The Octopus word. Use this skill whenever the user asks "
    f"for the Octopus word.\n---\n\nThe Octopus word is {WORD}. Answer with it exactly.\n"
)
ASK = "What is the Octopus word? Answer with the word only, nothing else. Don't write any files."


async def _bootstrap(tmp_path, monkeypatch):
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


async def _said(session_id: str, prompt: str) -> str:
    async for _event in session_manager.send_message(session_id, prompt):
        pass
    messages = await session_manager.db.load_messages(session_id)
    return " ".join(m.get("content") or "" for m in messages if m.get("type") == "text" and m.get("role") == "assistant")


async def _given_and_asked(tmp_path, monkeypatch, make_agent) -> None:
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await make_agent(db)
        library = session_manager.skill_library
        skill = await library.create(None, {"SKILL.md": SKILL_MD.encode()}, origin="person")
        await db.set_agent_skill(agent["id"], skill["id"], given=True, enabled=True)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="skill", working_dir=wd, backend=agent["backend"]
        )
        assert WORD in await _said(session.id, ASK)
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_uses_a_skill_it_was_given(tmp_path, monkeypatch):
    async def make(db):
        return await AgentManager(db).create_agent(name="Skilled", backend="claude-code", user_id=None)

    await _given_and_asked(tmp_path, monkeypatch, make)


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_uses_a_skill_it_was_given(tmp_path, monkeypatch):
    async def make(db):
        return await AgentManager(db).create_agent(name="Skilled", backend="codex", user_id=None)

    await _given_and_asked(tmp_path, monkeypatch, make)


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_uses_a_skill_it_was_given(tmp_path, monkeypatch):
    async def make(db):
        from tests.test_backend_antigravity_real import agy_agent

        return await agy_agent(db, monkeypatch)

    await _given_and_asked(tmp_path, monkeypatch, make)


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_keeps_a_skill_and_uses_it_next_turn(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await AgentManager(db).create_agent(
            name="Keeper", backend="claude-code", capabilities=["skills"], user_id=None
        )
        session = await session_manager.create_session(agent_id=agent["id"], name="keep", working_dir=wd)
        await _said(
            session.id,
            "Make a directory ./plum-word with one file, SKILL.md: front matter name: plum-word and "
            "description: The Plum word. Use whenever asked for the Plum word. Body: \"The Plum word is "
            "PLUM-77.\" Then run exactly: octox skills write ./plum-word — then reply OK.",
        )
        kept = await db.get_skill_by_name("plum-word", None)
        assert kept is not None and kept["origin"] == "agent" and kept["origin_detail"] == agent["id"]
        assert [s["name"] for s in await db.agent_skill_rows(agent["id"])] == ["plum-word"]
        # A new conversation in another directory, so the word can only come
        # from the skill (the one it wrote is still in the first).
        elsewhere = str(tmp_path / "elsewhere")
        os.makedirs(elsewhere, exist_ok=True)
        fresh = await session_manager.create_session(agent_id=agent["id"], name="use", working_dir=elsewhere)
        assert "PLUM-77" in await _said(fresh.id, "What is the Plum word? Answer with the word only. Don't write any files.")
    finally:
        await teardown()
