"""Native deep research was removed (2026-12-04; native-deep-research.md,
"Removed"). What an install upgrading past that has to be true of it:

- the `research` tool gives no agent anything — since octo step 4 an agent's
  tool list is converted to its capabilities (octo-cli.md §8.2), and the name
  has none behind it, so it is dropped there;
- the `research_jobs` table is gone, rows and all;
- a malformed tool list converts to no capabilities, rather than a guess;
- a `.env` that still names a research setting starts the server rather than
  failing validation — the setting is ignored, with a warning.
"""

from __future__ import annotations

import json
import logging

import pytest

from server.config import RETIRED_SETTINGS, Settings
from server.database import Database


async def _tables(db: Database) -> set[str]:
    cur = await db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r[0] for r in await cur.fetchall()}


async def _capabilities(db: Database, agent_id: str) -> list[str]:
    cur = await db.conn.execute("SELECT capabilities FROM agents WHERE id = ?", (agent_id,))
    (raw,) = await cur.fetchone()
    return json.loads(raw)


@pytest.mark.asyncio
async def test_an_install_from_before_loses_the_tool_and_the_table(tmp_path):
    path = str(tmp_path / "octopus.db")
    db = Database(path)
    await db.initialize()
    # The install as it was: the table with a finished job in it, and agents
    # whose lists name the tool — one as the default set had it, one a user
    # trimmed, one corrupted, one not a list at all — from before agents had
    # capabilities.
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
        DELETE FROM schema_migrations WHERE version IN ('drop:research', 'migrate:agents_capabilities');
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
    await db.conn.execute("ALTER TABLE agents DROP COLUMN capabilities")
    await db.conn.commit()
    await db.close()

    # Start the upgraded server twice: the second must change nothing.
    for _ in range(2):
        db = Database(path)
        await db.initialize()
        assert "research_jobs" not in await _tables(db)
        assert await _capabilities(db, system["id"]) == [
            "bg", "schedule", "delegate", "ask", "artifacts", "apps"
        ]
        assert await _capabilities(db, "trimmed") == ["bg"]
        assert await _capabilities(db, "corrupt") == []
        assert await _capabilities(db, "odd") == []
        await db.close()


def test_a_name_left_behind_is_refused_at_the_edge():
    """A browser tab still showing an old checkbox could send `research`.
    The API refuses a capability it does not know, so nothing stores one."""
    from pydantic import ValidationError

    from server.models import AgentCreate, AgentUpdate

    with pytest.raises(ValidationError):
        AgentCreate(name="a", capabilities=["bg", "research"])
    with pytest.raises(ValidationError):
        AgentUpdate(capabilities=["research"])


def test_and_one_already_stored_is_dropped_on_read():
    from server.capabilities import normalize

    assert normalize(["research", "bg", "viewer"]) == ["bg"]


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
