"""An agent's conversations stay on their backend, and keep working, when it
moves to another (harness-errors.md §4.1).

The incident: Vera moved from Codex to Antigravity. The agent form cleared her
Codex credential (it cannot be an Antigravity agent's), her "review"
conversation — created on Codex, and so still on Codex — had been running on
that credential by inheritance, and its next turn ran Codex on no sign-in at
all: a 401, reported as an expired login. The person decided a conversation
stays on its backend; so it keeps the credential it was running on.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.database import Database
from server.main import app
from server.routers import agents as agents_mod
from server.session_manager import session_manager

HEADERS = {"Authorization": "Bearer changeme"}


@pytest.fixture
async def ctx():
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    seen: list[dict] = []

    async def listen(message: dict) -> None:
        seen.append(message)

    session_manager.on_broadcast("test-backend-change", listen)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield {"client": c, "db": db, "seen": seen}
    session_manager._broadcast_callbacks.pop("test-backend-change", None)
    await db.close()
    session_manager.sessions.clear()


async def _credential(db: Database, cid: str, backend: str) -> str:
    await db.save_credential(
        credential_id=cid, backend=backend, label=cid, auth_type="oauth",
        secret_encrypted="", created_at="2026-12-09T00:00:00Z", user_id=None,
    )
    return cid


async def _vera(db: Database) -> dict:
    cx = await _credential(db, "cx", "codex")
    return await AgentManager(db).create_agent(
        name="Vera", backend="codex", credential_id=cx, user_id=None
    )


@pytest.mark.asyncio
async def test_a_conversation_keeps_the_credential_it_ran_on(ctx):
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    review = await session_manager.create_session(vera["id"], "review", None, backend="codex")
    assert session_manager.effective_credential_id(review, vera) == "cx"

    res = await c.patch(
        f"/api/agents/{vera['id']}",
        json={"backend": "antigravity", "credential_id": None},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text

    after = await db.get_agent(vera["id"], user_id=None)
    assert review.credential_id == "cx"
    assert session_manager.effective_credential_id(review, after) == "cx"
    assert (await db.get_session_row(review.id))["credential_id"] == "cx"
    assert {
        "type": "session_credential_changed", "session_id": review.id, "credential_id": "cx",
    } in ctx["seen"]


@pytest.mark.asyncio
async def test_only_the_sessions_that_inherited_it_are_pinned(ctx):
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    other_cx = await _credential(db, "cx2", "codex")
    inherited = await session_manager.create_session(vera["id"], "a", None, backend="codex")
    own = await session_manager.create_session(
        vera["id"], "b", None, backend="codex", credential_id=other_cx
    )
    elsewhere = await session_manager.create_session(vera["id"], "c", None, backend="claude-code")
    archived = await session_manager.create_session(vera["id"], "d", None, backend="codex")
    await session_manager.archive_session(archived.id, replace=False)
    octo = await db.get_system_agent(user_id=None)
    someone_else = await session_manager.create_session(octo["id"], "e", None, backend="codex")

    res = await c.patch(
        f"/api/agents/{vera['id']}",
        json={"backend": "antigravity", "credential_id": None},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text

    stored = {
        s.id: (await db.get_session_row(s.id))["credential_id"]
        for s in (inherited, own, elsewhere, archived, someone_else)
    }
    assert stored == {
        inherited.id: "cx",
        own.id: "cx2",  # chose its own: untouched
        elsewhere.id: None,  # never ran on Codex
        archived.id: "cx",  # works the same if it comes back
        someone_else.id: None,  # another agent's
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"credential_id": "cx2"},  # same backend: sessions follow the agent
        {"name": "Vera Two"},
    ],
)
async def test_nothing_is_pinned_without_a_change_of_backend(ctx, change):
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    await _credential(db, "cx2", "codex")
    review = await session_manager.create_session(vera["id"], "review", None, backend="codex")
    res = await c.patch(f"/api/agents/{vera['id']}", json=change, headers=HEADERS)
    assert res.status_code == 200, res.text
    assert review.credential_id is None
    assert not any(m["type"] == "session_credential_changed" for m in ctx["seen"])


@pytest.mark.asyncio
async def test_an_agent_with_no_credential_pins_nothing(ctx):
    db, c = ctx["db"], ctx["client"]
    agent = await AgentManager(db).create_agent(name="Bare", backend="codex", user_id=None)
    review = await session_manager.create_session(agent["id"], "review", None, backend="codex")
    res = await c.patch(
        f"/api/agents/{agent['id']}", json={"backend": "antigravity"}, headers=HEADERS
    )
    assert res.status_code == 200, res.text
    assert review.credential_id is None


@pytest.mark.asyncio
async def test_a_refused_change_pins_nothing(ctx):
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    review = await session_manager.create_session(vera["id"], "review", None, backend="codex")
    # A Codex credential cannot be an Antigravity agent's: refused whole.
    res = await c.patch(
        f"/api/agents/{vera['id']}", json={"backend": "antigravity"}, headers=HEADERS
    )
    assert res.status_code >= 400
    assert review.credential_id is None
    assert (await db.get_agent(vera["id"], user_id=None))["backend"] == "codex"


# ---------------------------------------------------------------- §4.2


@pytest.mark.asyncio
async def test_starting_a_conversation_over_puts_it_on_its_agents_engine(ctx):
    """Archer, 2026-12-23: Weber moved to Antigravity, `/reset` of his "ideas"
    came back on Claude Code. A fresh conversation carries no CLI history, so
    it is the agent's as it is now: its engine, and the credential that goes
    with it, under the same name, in the same folder."""
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    review = await session_manager.create_session(vera["id"], "review", None, backend="codex")
    g1 = await _credential(db, "g1", "antigravity")
    res = await c.patch(
        f"/api/agents/{vera['id']}",
        json={"backend": "antigravity", "credential_id": g1},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text
    assert review.credential_id == "cx"  # §4.1: kept where it was
    # A schedule set up in it, whose runs append to it.
    await db.save_schedule(
        "s1", vera["id"], "daily", "check", "2026-12-23T00:00:00Z",
        interval_seconds=86400, origin_session_id=review.id,
    )

    res = await c.post(f"/api/sessions/{review.id}/archive", headers=HEADERS)
    assert res.status_code == 201, res.text
    fresh = res.json()
    assert fresh["backend"] == "antigravity"
    assert fresh["name"] == "review" and fresh["working_dir"] == review.working_dir
    # Not the Codex credential the old one was pinned to: its agent's.
    assert fresh["credential_id"] is None
    after = await db.get_agent(vera["id"], user_id=None)
    live = session_manager.get_session(fresh["id"], None)
    assert session_manager.effective_credential_id(live, after) == "g1"
    # Its schedule follows it onto the new engine.
    (sched,) = await db.load_schedules(user_id=None)
    assert sched["origin_session_id"] == fresh["id"]


@pytest.mark.asyncio
async def test_on_the_same_engine_it_keeps_its_own_credential(ctx):
    db, c = ctx["db"], ctx["client"]
    vera = await _vera(db)
    own = await _credential(db, "cx2", "codex")
    review = await session_manager.create_session(
        vera["id"], "review", None, backend="codex", credential_id=own
    )
    res = await c.post(f"/api/sessions/{review.id}/archive", headers=HEADERS)
    assert res.status_code == 201, res.text
    assert res.json()["backend"] == "codex" and res.json()["credential_id"] == "cx2"


@pytest.mark.asyncio
async def test_a_session_made_without_naming_an_engine_is_on_its_agents(ctx):
    """A schedule's fire names no engine: it ran Claude Code for an agent on
    Antigravity."""
    db = ctx["db"]
    vera = await _vera(db)
    fired = await session_manager.create_session(vera["id"], origin="schedule")
    assert fired.backend == "codex"
    assert (await db.get_session_row(fired.id))["backend"] == "codex"
