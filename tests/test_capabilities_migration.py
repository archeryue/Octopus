"""`agents.mcp_servers` becomes `agents.capabilities` (octo-cli.md §8.2).

The six built-in MCP namespaces an agent listed are now what it may do through
`octox`: `ask_agent` is `delegate`, the other five keep their names, and a name
with nothing behind it (`viewer`, `research`) is dropped. What has to hold:

  * an install upgrading from before `octox` is converted from the tools its
    agents had — including the built-ins a pending backfill would have handed
    them on this same start, and not the ones an owner had taken off (the
    per-tool ledger stamps, and those the older all-at-once backfill wrote);
  * it happens once: an owner's later edit of an agent's capabilities sticks;
  * `mcp_servers` stays, untouched, so the release before this one still starts
    on the database after a rollback (migrations only add, deploy-pipeline.md
    §4);
  * a blob that does not decode converts to nothing, not to a guess.

An "upgrade" here is the real one: the `capabilities` column dropped and the
migration's stamp removed, so the next start meets the database as the
previous release left it.
"""

from __future__ import annotations

import json

import pytest

from server.capabilities import CAPABILITIES
from server.database import Database

_PER_TOOL = "backfill:builtin_mcp_server:"
_STAMP = "migrate:agents_capabilities"


async def _restart(path: str) -> Database:
    db = Database(path)
    await db.initialize()
    return db


async def _as_previous_release(path: str, tools: dict[str, object], *, ledger: str | None = "per-tool") -> None:
    """Leave the database at `path` as the release before `octox` would have:
    no `capabilities` column, no migration stamp, each agent's `mcp_servers`
    as given (a raw string is stored as is). `ledger` says which backfill
    stamps it carries: the per-tool ones (`"per-tool"`), none (`None`), or one
    of the older all-at-once stamps."""
    db = Database(path)
    await db.initialize()
    await db.conn.execute("DELETE FROM schema_migrations WHERE version = ?", (_STAMP,))
    await db.conn.execute("ALTER TABLE agents DROP COLUMN capabilities")
    if ledger != "per-tool":
        await db.conn.execute(
            "DELETE FROM schema_migrations WHERE version LIKE ?", (_PER_TOOL + "%",)
        )
    if ledger not in ("per-tool", None):
        await db.conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, '2026-10-01T00:00:00+00:00')",
            (ledger,),
        )
    for agent_id, value in tools.items():
        raw = value if isinstance(value, str) else json.dumps(value)
        await db.conn.execute("UPDATE agents SET mcp_servers = ? WHERE id = ?", (raw, agent_id))
    await db.conn.commit()
    await db.close()


async def _system_id(path: str) -> str:
    db = await _restart(path)
    agent = await db.get_system_agent(user_id=None)
    await db.close()
    return agent["id"]


async def _capabilities(path: str, agent_id: str) -> list[str]:
    db = await _restart(path)
    agent = await db.get_agent(agent_id, user_id=None)
    await db.close()
    return agent["capabilities"]


@pytest.mark.asyncio
async def test_a_new_install_gives_every_agent_every_capability(tmp_path):
    path = str(tmp_path / "octopus.db")
    db = await _restart(path)
    system = await db.get_system_agent(user_id=None)
    assert system["capabilities"] == list(CAPABILITIES)
    assert "mcp_servers" not in system
    await db.close()


@pytest.mark.asyncio
async def test_each_tool_becomes_its_capability(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(
        path, {sid: ["ask", "bg", "ask_agent", "schedule", "apps", "artifacts"]}
    )
    assert await _capabilities(path, sid) == ["bg", "schedule", "delegate", "ask", "artifacts", "apps"]


@pytest.mark.asyncio
async def test_a_trimmed_agent_keeps_only_what_it_had(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["ask", "ask_agent"]})
    assert await _capabilities(path, sid) == ["delegate", "ask"]


@pytest.mark.asyncio
async def test_names_with_nothing_behind_them_are_dropped(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["viewer", "research", "bg", 7, None]})
    assert await _capabilities(path, sid) == ["bg"]


@pytest.mark.parametrize("raw", ["not json", '{"bg": true}', '"bg"', ""])
@pytest.mark.asyncio
async def test_a_blob_that_is_not_a_list_converts_to_nothing(tmp_path, raw):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: raw})
    assert await _capabilities(path, sid) == []


@pytest.mark.asyncio
async def test_it_runs_once_so_an_owners_edit_sticks(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["ask", "bg"]})
    db = await _restart(path)
    assert (await db.get_agent(sid, user_id=None))["capabilities"] == ["bg", "ask"]
    await db.update_agent(sid, capabilities=["schedule"])
    await db.close()
    for _ in range(2):
        assert await _capabilities(path, sid) == ["schedule"]


@pytest.mark.asyncio
async def test_the_old_column_is_kept_for_a_rollback(tmp_path):
    """The previous release selects `mcp_servers`; it must still be there,
    holding each agent's tools as they were on the day of the move, and
    nothing this release does writes it."""
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["ask", "bg"]})
    db = await _restart(path)
    await db.update_agent(sid, capabilities=["apps"])
    cur = await db.conn.execute("SELECT mcp_servers FROM agents WHERE id = ?", (sid,))
    (raw,) = await cur.fetchone()
    assert json.loads(raw) == ["ask", "bg"]
    await db.close()


# The backfills that were pending when the move came: an install that skipped
# releases is converted from the tools its agents would have had.


@pytest.mark.asyncio
async def test_an_upgrade_with_every_tool_delivered_adds_none_back(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["bg"]}, ledger="per-tool")
    assert await _capabilities(path, sid) == ["bg"]


@pytest.mark.asyncio
async def test_an_upgrade_from_main_brings_only_the_tools_main_lacked(tmp_path):
    """main's ledger (the v3 stamp) had delivered `ask_agent` and `schedule`;
    `apps` and `artifacts` were new to it."""
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(
        path, {sid: ["ask", "bg"]}, ledger="backfill:builtin_mcp_servers_v3"
    )
    assert await _capabilities(path, sid) == ["bg", "ask", "artifacts", "apps"]


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("backfill:builtin_mcp_servers_v4", ["bg", "artifacts"]),
        ("backfill:builtin_mcp_servers_v5", ["bg"]),
    ],
)
@pytest.mark.asyncio
async def test_the_branch_stamps_count_for_what_they_covered(tmp_path, stamp, expected):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["bg"]}, ledger=stamp)
    assert await _capabilities(path, sid) == expected


@pytest.mark.asyncio
async def test_an_install_older_than_the_ledger_gets_every_tool(tmp_path):
    path = str(tmp_path / "octopus.db")
    sid = await _system_id(path)
    await _as_previous_release(path, {sid: ["bg"]}, ledger=None)
    assert await _capabilities(path, sid) == ["bg", "schedule", "delegate", "artifacts", "apps"]


# ------------------------------------------------- every capability, for every Agent


@pytest.mark.asyncio
async def test_every_agent_may_do_everything_by_default_and_its_person_switches_off(tmp_path):
    """Archer, 2026-12-22: every capability on by default — writing skills,
    making Agents and apps, acting for its person — for every Agent of every
    account, each one its person may switch off (octo-cli.md §8.14). A new
    Agent has them all; every existing one is given them once; one its person
    then switches off stays off."""
    from server.agent_manager import AgentManager
    from server.capabilities import DEFAULT_CAPABILITIES

    assert DEFAULT_CAPABILITIES == CAPABILITIES

    path = str(tmp_path / "octopus.db")
    db = await _restart(path)
    made = await AgentManager(db).create_agent(name="New", user_id=None)
    assert made["capabilities"] == list(CAPABILITIES)
    # The release before: Agents with the old defaults, one in another account.
    await db.conn.execute(
        "UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg", "ask"]), made["id"])
    )
    other = await AgentManager(db).create_agent(name="Hers", user_id="u-nancy")
    await db.conn.execute(
        "UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg"]), other["id"])
    )
    await db.conn.execute(
        "DELETE FROM schema_migrations WHERE version = 'migrate:every_agent_every_capability'"
    )
    await db.conn.commit()
    await db.close()

    assert await _capabilities(path, made["id"]) == list(CAPABILITIES)
    db = await _restart(path)
    assert (await db.get_agent(other["id"], user_id=None))["capabilities"] == list(CAPABILITIES)
    # Switched off by its person afterwards: it stays off.
    await db.update_agent(made["id"], capabilities=["bg", "ask"])
    await db.close()
    assert await _capabilities(path, made["id"]) == ["bg", "ask"]
