"""A built-in MCP server added to the default set reaches the agents that
predate it once, and only once.

The backfill used to run on every start: set-membership made it idempotent, so
it looked harmless, but it meant a tool an owner took off an agent was back the
next time the server started. Now each built-in carries its own ledger stamp,
and the stamps the old all-at-once backfill wrote (`…_v3` on main, `…_v4` /
`…_v5` on the branch that added `apps` and `artifacts`) count for the tools
they had already delivered — otherwise an upgrade would hand every removed
`ask_agent` and `schedule` straight back.
"""

from __future__ import annotations

import json

import pytest

from server.database import Database

_PER_TOOL = "backfill:builtin_mcp_server:"


async def _set_tools(db: Database, agent_id: str, tools: list[str]) -> None:
    await db.conn.execute(
        "UPDATE agents SET mcp_servers = ? WHERE id = ?", (json.dumps(tools), agent_id)
    )


async def _tools(db: Database, agent_id: str) -> list[str]:
    cur = await db.conn.execute("SELECT mcp_servers FROM agents WHERE id = ?", (agent_id,))
    (raw,) = await cur.fetchone()
    return json.loads(raw)


async def _restart(path: str) -> Database:
    db = Database(path)
    await db.initialize()
    return db


@pytest.mark.asyncio
async def test_a_tool_taken_off_an_agent_stays_off(tmp_path):
    path = str(tmp_path / "octopus.db")
    db = await _restart(path)
    system = await db.get_system_agent(user_id=None)
    await _set_tools(db, system["id"], ["ask", "bg"])
    await db.conn.commit()
    await db.close()

    for _ in range(2):
        db = await _restart(path)
        assert await _tools(db, system["id"]) == ["ask", "bg"]
        await db.close()


@pytest.mark.asyncio
async def test_an_upgrade_from_main_brings_only_the_tools_main_lacked(tmp_path):
    """An install whose ledger is main's — the v3 stamp, no per-tool stamps —
    has delivered `ask_agent` and `schedule`; `apps` and `artifacts` are new to
    it. An agent its owner trimmed gets the two new tools and not the two old
    ones back."""
    path = str(tmp_path / "octopus.db")
    db = await _restart(path)
    system = await db.get_system_agent(user_id=None)
    await db.conn.execute(
        "DELETE FROM schema_migrations WHERE version LIKE ?", (_PER_TOOL + "%",)
    )
    await db.conn.execute(
        "INSERT INTO schema_migrations (version, applied_at)"
        " VALUES ('backfill:builtin_mcp_servers_v3', '2026-10-01T00:00:00+00:00')"
    )
    await _set_tools(db, system["id"], ["ask", "bg"])
    await db.conn.commit()
    await db.close()

    db = await _restart(path)
    assert await _tools(db, system["id"]) == ["ask", "bg", "apps", "artifacts"]
    # And the owner's next edit sticks too.
    await _set_tools(db, system["id"], ["ask", "bg", "apps"])
    await db.conn.commit()
    await db.close()

    db = await _restart(path)
    assert await _tools(db, system["id"]) == ["ask", "bg", "apps"]
    await db.close()


@pytest.mark.asyncio
async def test_the_branch_stamps_count_for_what_they_covered(tmp_path):
    """A database that ran the v4 step (the `apps` commit) has `apps` but not
    `artifacts`; one that ran v5 has both."""
    for stamp, expected in (
        ("backfill:builtin_mcp_servers_v4", ["bg", "artifacts"]),
        ("backfill:builtin_mcp_servers_v5", ["bg"]),
    ):
        path = str(tmp_path / f"{stamp[-2:]}.db")
        db = await _restart(path)
        system = await db.get_system_agent(user_id=None)
        await db.conn.execute(
            "DELETE FROM schema_migrations WHERE version LIKE ?", (_PER_TOOL + "%",)
        )
        await db.conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (stamp, "2026-12-01T00:00:00+00:00"),
        )
        await _set_tools(db, system["id"], ["bg"])
        await db.conn.commit()
        await db.close()

        db = await _restart(path)
        assert await _tools(db, system["id"]) == expected, stamp
        await db.close()


@pytest.mark.asyncio
async def test_an_install_with_no_ledger_record_gets_every_tool_once(tmp_path):
    """Older than the ledger: nothing says what was delivered, so every
    built-in is added — and stamped, so the next start adds nothing."""
    path = str(tmp_path / "octopus.db")
    db = await _restart(path)
    system = await db.get_system_agent(user_id=None)
    await db.conn.execute(
        "DELETE FROM schema_migrations WHERE version LIKE ?", (_PER_TOOL + "%",)
    )
    await _set_tools(db, system["id"], ["bg"])
    await db.conn.commit()
    await db.close()

    db = await _restart(path)
    assert await _tools(db, system["id"]) == ["bg", "ask_agent", "schedule", "apps", "artifacts"]
    await _set_tools(db, system["id"], ["bg"])
    await db.conn.commit()
    await db.close()

    db = await _restart(path)
    assert await _tools(db, system["id"]) == ["bg"]
    await db.close()
