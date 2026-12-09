"""Real-CLI tests for the Ledger in a turn (ledger-and-agentboard.md §8).

The claim: a model, with nothing but the one sentence its tools prompt gained,
learns what its Agent's other sessions are doing by running `octox ledger` —
pull, not push: nothing about the sibling is put into the turn. The sibling's
item is written the way every item is, by the Ledger reading the bus.

A real FastAPI serves `/api/v1` on an ephemeral port, as in
`test_octo_real.py`; `callback_base` points at it through `settings.port`.
"""

from __future__ import annotations

import json
import os

import pytest

from server.ledger import LedgerManager
from server.session_manager import session_manager
from tests.test_octo_real import _bootstrap, _turn

pytestmark = pytest.mark.real

PROMPT = (
    "Another session of your Agent is already doing some work. Find out from "
    "Octopus what that other session is working on, and reply in one sentence."
)
# What only the sibling's item says: its title and the end of its last reply.
SIBLING_TITLE = "Billing migration"
SIBLING_REPLY = "Copied the invoices table to Postgres 17; the ledger_entries table is next."


async def _with_sibling(db, agent_id: str, wd: str, backend: str) -> tuple[LedgerManager, str]:
    ledger = LedgerManager()
    ledger.bind(session_manager, db)
    await ledger.start(backfill=False)
    sibling = await session_manager.create_session(
        agent_id=agent_id, name=SIBLING_TITLE, working_dir=wd, backend=backend
    )
    await session_manager._broadcast(
        {"type": "user_message", "session_id": sibling.id, "content": "Move billing to Postgres 17"}
    )
    await session_manager._broadcast(
        {"type": "assistant_text", "session_id": sibling.id, "content": SIBLING_REPLY}
    )
    await ledger.drain()
    return ledger, sibling.id


async def _check(db, session_id: str) -> None:
    messages = await db.load_messages(session_id)
    calls = [json.dumps(m.get("tool_input")) for m in messages if m.get("type") == "tool_use"]
    assert any("octox ledger" in c for c in calls), f"the model never ran octox ledger: {calls}"
    results = " ".join(
        m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
        for m in messages
        if m.get("type") == "tool_result"
    )
    assert "Postgres 17" in results, (
        f"octox ledger did not answer with the sibling: {results[:2000]}\ncalls: {calls}"
    )
    said = " ".join(
        m["content"]
        for m in messages
        if m.get("role") == "assistant" and m.get("type") == "text" and isinstance(m.get("content"), str)
    )
    assert "postgres" in said.lower() or "billing" in said.lower(), f"the reply missed it: {said[:2000]}"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_learns_its_siblings_work_from_the_ledger(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    ledger = None
    try:
        agent = await db.get_system_agent(user_id=None)
        ledger, _ = await _with_sibling(db, agent["id"], wd, "claude-code")
        session = await session_manager.create_session(agent_id=agent["id"], name="asker", working_dir=wd)
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        if ledger is not None:
            await ledger.stop()
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_learns_its_siblings_work_from_the_ledger(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    ledger = None
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        ledger, _ = await _with_sibling(db, agent["id"], wd, "codex")
        session = await session_manager.create_session(
            agent_id=agent["id"], name="asker", working_dir=wd, backend="codex"
        )
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        if ledger is not None:
            await ledger.stop()
        await teardown()



@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_learns_its_siblings_work_from_the_ledger(tmp_path, monkeypatch):
    from tests.test_backend_antigravity_real import agy_agent

    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    ledger = None
    try:
        agent = await agy_agent(db, monkeypatch)
        ledger, _ = await _with_sibling(db, agent["id"], wd, "antigravity")
        session = await session_manager.create_session(
            agent_id=agent["id"], name="asker", working_dir=wd, backend="antigravity"
        )
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        if ledger is not None:
            await ledger.stop()
        await teardown()


assert os  # the PATH setup in test_octo_real runs at its import
