"""Native deep research was removed (2026-12-04; native-deep-research.md,
"Removed"). What an install upgrading past that has to be true of it:

- the `research` tool comes off every agent — a name with no server behind it
  would otherwise be carried forever, and offered to nothing;
- the `research_jobs` table is gone, rows and all;
- a malformed `mcp_servers` blob is left exactly as it was, as the backfill
  that added the tool leaves one;
- a `.env` that still names a research setting starts the server rather than
  failing validation — the setting is ignored, with a warning.
"""

from __future__ import annotations

import json
import logging

import pytest

from server.config import RETIRED_SETTINGS, Settings
from server.database import Database
from server.harness import assembly


async def _tables(db: Database) -> set[str]:
    cur = await db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r[0] for r in await cur.fetchall()}


async def _mcp(db: Database, agent_id: str) -> str:
    cur = await db.conn.execute("SELECT mcp_servers FROM agents WHERE id = ?", (agent_id,))
    (raw,) = await cur.fetchone()
    return raw


@pytest.mark.asyncio
async def test_an_install_from_before_loses_the_tool_and_the_table(tmp_path):
    path = str(tmp_path / "octopus.db")
    db = Database(path)
    await db.initialize()
    # The install as it was: the table with a finished job in it, and agents
    # whose lists name the tool — one as the default set had it, one a user
    # trimmed, one corrupted, one not a list at all.
    await db.conn.executescript(
        """
        CREATE TABLE research_jobs (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, question TEXT NOT NULL,
            status TEXT NOT NULL, phase TEXT, error TEXT, report_path TEXT,
            cost REAL, created_at TEXT NOT NULL, completed_at TEXT,
            injection_status TEXT NOT NULL DEFAULT 'pending', injected_at TEXT
        );
        INSERT INTO research_jobs (id, session_id, question, status, created_at)
          VALUES ('e3792cb4de50', 's1', 'q', 'completed', '2026-12-03T00:18:03Z');
        """
    )
    system = await db.get_system_agent(user_id=None)
    rows = {
        system["id"]: json.dumps(
            ["ask", "bg", "ask_agent", "research", "schedule", "apps", "artifacts"]
        ),
        "trimmed": json.dumps(["research", "bg"]),
        "corrupt": "[not json",
        "odd": json.dumps({"research": True}),
    }
    for agent_id, raw in rows.items():
        if agent_id == system["id"]:
            await db.conn.execute(
                "UPDATE agents SET mcp_servers = ? WHERE id = ?", (raw, agent_id)
            )
        else:
            await db.conn.execute(
                "INSERT INTO agents (id, name, mcp_servers, created_at, updated_at)"
                " VALUES (?, ?, ?, '2026-12-01', '2026-12-01')",
                (agent_id, agent_id, raw),
            )
    await db.conn.commit()
    await db.close()

    # Start the upgraded server twice: the second must change nothing.
    for _ in range(2):
        db = Database(path)
        await db.initialize()
        assert "research_jobs" not in await _tables(db)
        assert json.loads(await _mcp(db, system["id"])) == [
            "ask", "bg", "ask_agent", "schedule", "apps", "artifacts"
        ]
        assert json.loads(await _mcp(db, "trimmed")) == ["bg"]
        assert await _mcp(db, "corrupt") == "[not json"
        assert json.loads(await _mcp(db, "odd")) == {"research": True}
        await db.close()


def test_a_name_left_behind_reaches_no_turn():
    """An agent saved by a browser tab still showing the old checkbox can
    carry `research`; the turn's MCP set is the known built-ins it names, so
    the name selects nothing rather than an entry with no server."""
    entries = assembly.select_mcp_servers(
        ["bg", "research"], [], assembly.build_callback_env("s1", None), user_id=None
    )
    assert [e.key for e in entries] == ["bg"]


def test_a_dotenv_naming_a_retired_setting_still_starts(tmp_path, caplog):
    env = tmp_path / ".env"
    env.write_text(
        "OCTOPUS_RESEARCH_DIR=/srv/octopus/research\n"
        "OCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS=1200\n"
        "OCTOPUS_PORT=8123\n"
    )
    with caplog.at_level(logging.WARNING, logger="server.config"):
        s = Settings(_env_file=str(env))
    assert s.port == 8123
    assert not hasattr(s, "research_dir")
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "OCTOPUS_RESEARCH_DIR" in warned and "OCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS" in warned


def test_an_unknown_setting_that_was_never_one_still_fails(tmp_path):
    """The allowance is for names Octopus retired, not a general amnesty: a
    misspelled setting in `.env` must still stop the server."""
    env = tmp_path / ".env"
    env.write_text("OCTOPUS_PROT=8123\n")
    with pytest.raises(Exception, match="(?i)extra"):
        Settings(_env_file=str(env))
    assert "prot" not in RETIRED_SETTINGS
