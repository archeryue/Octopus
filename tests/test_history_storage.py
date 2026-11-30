"""Session history in the owner's runtime (runtime-providers.md §14).

What is tested is what an upgrade, a crash or a rollback would leave behind:
every conversation readable, no row twice, and the legacy `messages` table
still the way back to the build before.
"""

from __future__ import annotations

import pytest

from server.config import settings
from server.database import Database
from server.db.history import _LEGACY_COLUMNS, _legacy_params
from server.runtime import HistoryRow, get_runtime


def _row(seq: int, text: str, role: str = "user", type: str = "text") -> HistoryRow:
    return HistoryRow(
        seq=seq, role=role, type=type, content=text, tool_name=None, tool_input=None,
        tool_use_id=None, is_error=None, session_id_ref=None, cost=None, attachments=[],
        git_head=None, git_status_clean=None, created_at=f"2026-01-01T00:00:{seq:02d}Z",
    )


async def _legacy(db: Database, session_id: str, *rows: HistoryRow) -> None:
    """Rows as a build before runtime history wrote them: into `messages`."""
    await db.conn.executemany(
        f"INSERT INTO messages (session_id, {_LEGACY_COLUMNS}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [_legacy_params(session_id, r) for r in rows],
    )
    await db.conn.commit()


async def _legacy_count(db: Database, session_id: str) -> int:
    cursor = await db.conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)
    )
    return (await cursor.fetchone())[0]


async def _texts(db: Database, session_id: str) -> list[tuple[int, str]]:
    return [(m["seq"], m["content"]) for m in await db.load_messages(session_id)]


@pytest.fixture
async def db(tmp_path):
    d = Database(str(tmp_path / "site.db"))
    await d.initialize()
    await d.save_session("s1", "one", "/w", "t", user_id=None)
    yield d
    await d.close()


@pytest.mark.asyncio
async def test_appends_go_to_the_runtime_not_the_site_database(db):
    await db.append_message(session_id="s1", seq=0, role="user", type="text", content="hi")
    assert await _texts(db, "s1") == [(0, "hi")]
    assert await _legacy_count(db, "s1") == 0
    assert [r.content for r in await get_runtime().history_read(None, "s1")] == ["hi"]


@pytest.mark.asyncio
async def test_the_migration_copies_legacy_rows_and_keeps_the_table(db):
    await _legacy(db, "s1", _row(0, "a"), _row(1, "b"), _row(2, "c"))
    assert await db.migrate_history() == {"s1": 3}
    assert await _texts(db, "s1") == [(0, "a"), (1, "b"), (2, "c")]
    # The rollback path: the older build still finds the conversation.
    assert await _legacy_count(db, "s1") == 3
    # Idempotent: nothing is moved twice.
    assert await db.migrate_history() == {}
    assert len(await db.load_messages("s1")) == 3


@pytest.mark.asyncio
async def test_a_crash_part_way_through_a_session_leaves_no_row_twice(db):
    await _legacy(db, "s1", _row(0, "a"), _row(1, "b"))
    # What a crash after the first append and before the ledger update leaves.
    await db._mark_pending("s1", 0, 0)
    await get_runtime().history_append(None, "s1", [_row(0, "a")])
    await db.migrate_history()
    assert await _texts(db, "s1") == [(0, "a"), (1, "b")]


@pytest.mark.asyncio
async def test_a_crash_while_catching_up_is_retried_from_where_it_started(db):
    await _legacy(db, "s1", _row(0, "a"))
    await db.migrate_history()
    await _legacy(db, "s1", _row(1, "b"), _row(2, "c"))
    cursor = await db.conn.execute(
        "SELECT through_id FROM history_migrated WHERE session_id = 's1'"
    )
    through = (await cursor.fetchone())[0]
    await db._mark_pending("s1", through, 1)
    await get_runtime().history_append(None, "s1", [_row(1, "b")])
    await db.migrate_history()
    assert await _texts(db, "s1") == [(0, "a"), (1, "b"), (2, "c")]


@pytest.mark.asyncio
async def test_rows_an_older_build_wrote_after_a_rollback_follow_this_builds(db):
    """An unplanned rollback: this build wrote seq 2 to the runtime only; the
    older build, reading `messages`, wrote its own seq 2. On the next upgrade
    its row is kept, renumbered after this build's."""
    await _legacy(db, "s1", _row(0, "a"), _row(1, "b"))
    await db.migrate_history()
    await db.append_message(session_id="s1", seq=2, role="user", type="text", content="newer")
    await _legacy(db, "s1", _row(2, "older"))
    assert await db.migrate_history() == {"s1": 1}
    assert await _texts(db, "s1") == [(0, "a"), (1, "b"), (2, "newer"), (3, "older")]


@pytest.mark.asyncio
async def test_rollback_writes_what_this_build_added_back_and_nothing_moves_twice(db):
    await _legacy(db, "s1", _row(0, "a"), _row(1, "b"))
    await db.migrate_history()
    await db.append_message(session_id="s1", seq=2, role="user", type="text", content="c")
    await db.append_message(session_id="s1", seq=3, role="system", type="result")
    assert await db.rollback_history() == {"s1": 2}
    assert await _legacy_count(db, "s1") == 4
    cursor = await db.conn.execute(
        "SELECT seq, content FROM messages WHERE session_id = 's1' ORDER BY seq"
    )
    assert [r[0] for r in await cursor.fetchall()] == [0, 1, 2, 3]
    # The upgrade after the rollback does not copy those rows back in.
    assert await db.migrate_history() == {}
    assert len(await db.load_messages("s1")) == 4
    # And a second rollback adds nothing.
    assert await db.rollback_history() == {}


@pytest.mark.asyncio
async def test_after_a_rollback_the_older_builds_rows_are_migrated_in_order(db):
    await _legacy(db, "s1", _row(0, "a"))
    await db.migrate_history()
    await db.append_message(session_id="s1", seq=1, role="user", type="text", content="b")
    await db.rollback_history()
    await _legacy(db, "s1", _row(2, "from the older build"))
    assert await db.migrate_history() == {"s1": 1}
    assert await _texts(db, "s1") == [(0, "a"), (1, "b"), (2, "from the older build")]


@pytest.mark.asyncio
async def test_drop_legacy_deletes_only_rows_already_in_a_runtime(db):
    await db.save_session("s2", "two", "/w", "t", user_id=None)
    await _legacy(db, "s1", _row(0, "a"), _row(1, "b"))
    await db.migrate_history()
    # Written by an older build and not yet migrated: must survive the drop.
    await _legacy(db, "s2", _row(0, "not yet moved"))
    assert await db.drop_legacy_history() == 2
    assert await _legacy_count(db, "s1") == 0
    assert await _legacy_count(db, "s2") == 1
    assert await _texts(db, "s1") == [(0, "a"), (1, "b")]
    # A rollback after a drop writes every row back.
    assert await db.rollback_history() == {"s1": 2}
    assert await _legacy_count(db, "s1") == 2


@pytest.mark.asyncio
async def test_a_passive_copy_never_migrated_reads_the_legacy_table(tmp_path, monkeypatch):
    path = str(tmp_path / "copy.db")
    seed = Database(path)
    await seed.initialize()
    await seed.save_session("s1", "one", "/w", "t", user_id=None)
    await _legacy(seed, "s1", _row(0, "a"), _row(1, "b"))
    # A copy taken before any migration ran: no ledger stamp.
    await seed.conn.execute("DELETE FROM history_state")
    await seed.conn.execute("DELETE FROM history_migrated")
    await seed.conn.commit()
    await get_runtime().history_delete(None, "s1")
    await seed.close()

    monkeypatch.setattr(settings, "passive", True)
    copy = Database(path)
    await copy.initialize()
    try:
        assert await _texts(copy, "s1") == [(0, "a"), (1, "b")]
        assert await copy.count_messages("s1") == 2
        assert await copy.newest_message_at() == "2026-01-01T00:00:01Z"
        # And it moved nothing: a passive process writes nothing anywhere.
        assert await get_runtime().history_count(None, "s1") == 0
    finally:
        await copy.close()


@pytest.mark.asyncio
async def test_a_passive_copy_of_a_migrated_install_reads_the_runtime(db, tmp_path, monkeypatch):
    await db.append_message(session_id="s1", seq=0, role="user", type="text", content="hi")
    await db.close()
    monkeypatch.setattr(settings, "passive", True)
    copy = Database(str(tmp_path / "site.db"))
    await copy.initialize()
    try:
        assert await _texts(copy, "s1") == [(0, "hi")]
    finally:
        await copy.close()


@pytest.mark.asyncio
async def test_move_history_hands_a_conversation_to_another_tenant(db):
    await db.append_message(session_id="s1", seq=0, role="user", type="text", content="mine")
    await db.append_message(session_id="s1", seq=1, role="system", type="result")
    await db.move_history(["s1"], "u1")
    rt = get_runtime()
    assert await rt.history_count(None, "s1") == 0
    assert [r.content for r in await rt.history_read("u1", "s1")][0] == "mine"
    # The owner cache follows, so the session reads from its new runtime.
    assert await _texts(db, "s1") == [(0, "mine"), (1, None)]


@pytest.mark.asyncio
async def test_deleting_a_session_deletes_its_history(db):
    await _legacy(db, "s1", _row(0, "a"))
    await db.migrate_history()
    await db.append_message(session_id="s1", seq=1, role="user", type="text", content="b")
    await db.delete_session("s1")
    assert await get_runtime().history_count(None, "s1") == 0
    cursor = await db.conn.execute("SELECT COUNT(*) FROM history_migrated WHERE session_id = 's1'")
    assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_a_fork_copies_its_parents_prefix(db):
    for seq, text in enumerate(["a", "b", "c", "d"]):
        await db.append_message(session_id="s1", seq=seq, role="user", type="text", content=text)
    await db.save_session("f1", "fork", "/w", "t", user_id=None)
    assert await db.copy_history("s1", "f1", max_seq=1) == 2
    assert await _texts(db, "f1") == [(0, "a"), (1, "b")]
    assert len(await db.load_messages("s1")) == 4


@pytest.mark.asyncio
async def test_unfinished_turns_are_found_across_tenants(db):
    await db.save_session("s2", "two", "/w", "t", user_id="u1")
    await db.append_message(session_id="s1", seq=0, role="user", type="text", content="q")
    await db.append_message(session_id="s1", seq=1, role="system", type="result")
    await db.append_message(session_id="s2", seq=0, role="user", type="text", content="q")
    await db.append_message(session_id="s2", seq=1, role="assistant", type="text", content="half")
    assert await db.load_unfinished_turns() == [("s2", 1)]


# ------------------------------------------------------------------ the CLI


def test_the_cli_refuses_while_a_server_answers(monkeypatch, capsys):
    import argparse

    from server import cli

    monkeypatch.setattr(cli, "_server_answers", lambda port: True)
    assert cli.do_history(argparse.Namespace(action="rollback")) == 1
    assert "Stop it first" in capsys.readouterr().out


def test_the_cli_rolls_back_and_drops(tmp_path, monkeypatch, capsys):
    import argparse
    import asyncio

    from server import cli

    path = str(tmp_path / "site.db")

    async def seed() -> None:
        d = Database(path)
        await d.initialize()
        await d.save_session("s1", "one", "/w", "t", user_id=None)
        await _legacy(d, "s1", _row(0, "a"))
        await d.migrate_history()
        await d.append_message(session_id="s1", seq=1, role="user", type="text", content="b")
        await d.close()

    asyncio.run(seed())
    monkeypatch.setattr(settings, "db_path", path)
    monkeypatch.setattr(cli, "_server_answers", lambda port: False)

    assert cli.do_history(argparse.Namespace(action="rollback")) == 0
    assert "Wrote 1 message(s) of 1 session(s)" in capsys.readouterr().out
    assert cli.do_history(argparse.Namespace(action="drop-legacy")) == 0
    assert "Deleted 2 legacy message row(s)" in capsys.readouterr().out


def test_the_cli_parser_knows_the_history_actions():
    from server.cli import build_parser

    assert build_parser().parse_args(["history", "rollback"]).action == "rollback"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["history", "sideways"])
