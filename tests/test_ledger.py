"""The Ledger's writer, its backfill, and the harness hook it reads files from
(docs/plans/ledger-and-agentboard.md §3, §6, §8).

What has to hold: every frame kind folds into the right item and timeline;
the bus callback never waits on the database, so a turn costs what it did;
frames are committed in batches; a failed write is logged and the work goes
on; a restart re-derives what was live; the backfill builds an item from what
is stored, once, on both backends; and which tool calls write which files is
the profile's to say.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

import pytest

from server import ledger as ledger_mod
from server.database import Database
from server.harness import HarnessEvent
from server.harness.registry import get_harness
from server.ledger import LedgerManager, derive_state, head, tail
from server.session_manager import SessionManager
from server.sessions.base import AUTO_RESUMED, INTERRUPTED_BY_USER
from tests.fake_run import FakeRunBase


@pytest.fixture
async def env():
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    ledger = LedgerManager()
    ledger.bind(mgr, db)
    await ledger.start()
    try:
        yield mgr, db, ledger
    finally:
        await ledger.stop()
        await mgr.stop_all_held_processes()
        await db.close()


async def _session(mgr, name="work", origin="user", **kw):
    agent = await mgr.db.get_system_agent(user_id=None)
    return await mgr.create_session(agent["id"], name, None, origin=origin, **kw)


async def _send(mgr, ledger, *frames):
    for f in frames:
        await mgr._broadcast(f)
    await ledger.drain()


async def _events(db, sid):
    return [(e["kind"], e["text"]) for e in reversed(await db.list_ledger_events(sid, before=None, limit=200))]


# ------------------------------------------------------------------ folding


async def test_a_turn_folds_into_state_summary_prompt_files_and_timeline(env):
    mgr, db, ledger = env
    s = await _session(mgr)
    sid = s.id
    await _send(
        mgr, ledger,
        {"type": "user_message", "session_id": sid, "content": "please   fix\nthe bug"},
        {"type": "status", "session_id": sid, "status": "running"},
    )
    item = await db.get_ledger_item(sid)
    assert item["state"] == "working"
    assert item["last_prompt"] == "please fix the bug"
    assert item["turns"] == 1
    assert item["title"] == "work" and item["origin"] == "user"

    await _send(
        mgr, ledger,
        {"type": "tool_use", "session_id": sid, "tool": "Edit", "input": {}, "tool_use_id": "t1",
         "paths_written": ["/w/a.py"]},
        {"type": "tool_result", "session_id": sid, "tool_use_id": "t1", "output": "ok", "is_error": False},
        {"type": "question_request", "session_id": sid, "question_id": "q1",
         "questions": [{"question": "Which branch?"}]},
    )
    item = await db.get_ledger_item(sid)
    assert item["state"] == "needs_you"
    assert item["files_touched"] == ["/w/a.py"]

    await _send(
        mgr, ledger,
        {"type": "question_answer", "session_id": sid, "question_id": "q1", "content": "main"},
        {"type": "assistant_text", "session_id": sid, "content": "x" * 400 + " Done."},
        {"type": "result", "session_id": sid, "is_error": False},
        {"type": "status", "session_id": sid, "status": "idle"},
    )
    item = await db.get_ledger_item(sid)
    assert item["state"] == "idle"
    assert item["summary"].endswith("Done.") and len(item["summary"]) == ledger_mod.TEXT_CAP
    assert item["summary"].startswith("…")
    assert await _events(db, sid) == [
        ("turn_started", "please fix the bug"),
        ("question", "Which branch?"),
        ("turn_ended", item["summary"]),
    ]


async def test_an_agents_own_question_still_needs_you_after_its_turn(env):
    """`octox ask` ends the turn on purpose: the answer is the next turn. So the
    session needs its person until the question is answered — a turn going
    idle is not the question going away."""
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(
        mgr, ledger,
        {"type": "status", "session_id": sid, "status": "running"},
        {"type": "question_request", "session_id": sid, "question_id": "q1",
         "questions": [{"question": "Postgres or SQLite?"}]},
        {"type": "result", "session_id": sid, "is_error": False},
        {"type": "status", "session_id": sid, "status": "idle"},
    )
    assert (await db.get_ledger_item(sid))["state"] == "needs_you"
    await _send(
        mgr, ledger,
        {"type": "question_answer", "session_id": sid, "question_id": "q1", "content": "Postgres"},
    )
    assert (await db.get_ledger_item(sid))["state"] == "idle"


async def test_a_withdrawn_question_no_longer_needs_you(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(
        mgr, ledger,
        {"type": "status", "session_id": sid, "status": "running"},
        {"type": "question_request", "session_id": sid, "question_id": "q1",
         "questions": [{"question": "Switch octopus?"}]},
    )
    assert (await db.get_ledger_item(sid))["state"] == "needs_you"
    await _send(
        mgr, ledger,
        {"type": "question_withdrawn", "session_id": sid, "question_id": "q1",
         "reason": "the turn that asked for it ended before it was answered"},
        {"type": "status", "session_id": sid, "status": "idle"},
    )
    item = await db.get_ledger_item(sid)
    assert (item["state"], item["questions_pending"]) == ("idle", 0)


async def test_a_write_counts_only_once_its_result_is_not_an_error(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(
        mgr, ledger,
        {"type": "user_message", "session_id": sid, "content": "go"},
        {"type": "tool_use", "session_id": sid, "tool_use_id": "bad", "paths_written": ["/w/no.py"]},
        {"type": "tool_result", "session_id": sid, "tool_use_id": "bad", "is_error": True},
        {"type": "tool_use", "session_id": sid, "tool_use_id": "read", "tool": "Read"},
        {"type": "tool_result", "session_id": sid, "tool_use_id": "read", "is_error": False},
        {"type": "tool_use", "session_id": sid, "tool_use_id": "w1", "paths_written": ["/w/a.py"]},
        {"type": "tool_use", "session_id": sid, "tool_use_id": "w2", "paths_written": ["/w/b.py"]},
        {"type": "tool_result", "session_id": sid, "tool_use_id": "w2", "is_error": False},
        {"type": "tool_result", "session_id": sid, "tool_use_id": "w1", "is_error": False},
        # Codex's file_change: a text that reports the change, already made.
        {"type": "assistant_text", "session_id": sid, "content": "update: /w/b.py",
         "paths_written": ["/w/b.py"]},
    )
    item = await db.get_ledger_item(sid)
    # Each path once, newest last; the change report is not the reply.
    assert item["files_touched"] == ["/w/a.py", "/w/b.py"]
    assert item["summary"] == ""


async def test_files_are_capped_newest_last(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    frames = [{"type": "user_message", "session_id": sid, "content": "go"}]
    for i in range(ledger_mod.FILES_CAP + 5):
        frames += [
            {"type": "tool_use", "session_id": sid, "tool_use_id": f"t{i}", "paths_written": [f"/f{i}"]},
            {"type": "tool_result", "session_id": sid, "tool_use_id": f"t{i}", "is_error": False},
        ]
    await _send(mgr, ledger, *frames)
    files = (await db.get_ledger_item(sid))["files_touched"]
    assert len(files) == ledger_mod.FILES_CAP
    assert files[-1] == f"/f{ledger_mod.FILES_CAP + 4}" and files[0] == "/f5"


async def test_an_interrupt_and_a_resume_are_not_failures(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(
        mgr, ledger,
        {"type": "user_message", "session_id": sid, "content": "go"},
        {"type": "error", "session_id": sid, "message": AUTO_RESUMED, "code": "auto_resumed"},
        {"type": "error", "session_id": sid, "message": INTERRUPTED_BY_USER, "code": "interrupted"},
        {"type": "error", "session_id": sid, "message": "the CLI crashed"},
        {"type": "result", "session_id": sid, "is_error": True},
    )
    item = await db.get_ledger_item(sid)
    assert item["errors"] == 2
    kinds = [k for k, _ in await _events(db, sid)]
    assert kinds == ["turn_started", "turn_interrupted", "turn_failed", "turn_failed"]


async def test_background_work_keeps_an_item_working_after_its_turn(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(
        mgr, ledger,
        {"type": "bg_started", "session_id": sid, "task_id": "b1", "command": "pytest", "description": "tests"},
        {"type": "status", "session_id": sid, "status": "idle"},
    )
    item = await db.get_ledger_item(sid)
    assert item["state"] == "working" and item["bg_running"] == 1
    await _send(
        mgr, ledger,
        {"type": "bg_completed", "session_id": sid, "task_id": "b1", "status": "completed", "exit_code": 0},
    )
    item = await db.get_ledger_item(sid)
    assert item["state"] == "idle" and item["bg_running"] == 0
    assert await _events(db, sid) == [
        ("bg_started", "tests"),
        ("bg_completed", "completed (exit 0)"),
    ]


async def test_archive_restore_and_rename_follow_the_session(env):
    mgr, db, ledger = env
    s = await _session(mgr, "first name")
    await _send(mgr, ledger, {"type": "user_message", "session_id": s.id, "content": "go"})
    s.name = "second name"
    await _send(mgr, ledger, {"type": "session_renamed", "session_id": s.id, "name": "second name",
                              "previous": "first name"})
    assert (await db.get_ledger_item(s.id))["title"] == "second name"

    await mgr.archive_session(s.id, replace=False)
    await ledger.drain()
    item = await db.get_ledger_item(s.id)
    assert item["state"] == "archived" and item["archived_at"]

    await mgr.unarchive_session(s.id, None)
    await ledger.drain()
    item = await db.get_ledger_item(s.id)
    assert item["state"] == "idle" and item["archived_at"] is None
    kinds = [k for k, _ in await _events(db, s.id)]
    assert kinds == ["turn_started", "renamed", "archived", "unarchived"]


async def test_a_session_archived_before_it_had_an_item_begins_archived(env):
    mgr, db, ledger = env
    s = await _session(mgr)
    await mgr.archive_session(s.id, replace=False)
    await ledger.drain()
    item = await db.get_ledger_item(s.id)
    assert item is not None and item["state"] == "archived"


async def test_a_delegation_is_recorded_on_its_parent(env):
    mgr, db, ledger = env
    parent = await _session(mgr, "parent")
    await _send(mgr, ledger, {"type": "user_message", "session_id": parent.id, "content": "go"})
    child = await _session(
        mgr, "child", origin="delegation",
        parent_session_id=parent.id, delegation_request="Summarise the release notes",
    )
    await _send(mgr, ledger, {"type": "user_message", "session_id": child.id, "content": "Summarise"})
    item = await db.get_ledger_item(child.id)
    assert item["origin"] == "delegation" and item["parent_session_id"] == parent.id
    assert ("delegated", "Summarise the release notes") in await _events(db, parent.id)


async def test_a_frame_for_a_deleted_session_is_dropped(env):
    mgr, db, ledger = env
    s = await _session(mgr)
    sid = s.id
    await mgr.delete_session(sid)
    await _send(mgr, ledger, {"type": "user_message", "session_id": sid, "content": "late"})
    assert await db.get_ledger_item(sid) is None


async def test_deleting_a_session_takes_its_item_and_timeline(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    await _send(mgr, ledger, {"type": "user_message", "session_id": sid, "content": "go"})
    await mgr.delete_session(sid)
    assert await db.get_ledger_item(sid) is None
    assert await db.list_ledger_events(sid, before=None, limit=10) == []


def test_state_is_derived_from_the_counters():
    base = {"archived_at": None, "questions_pending": 0, "turn_running": 0, "bg_running": 0}
    assert derive_state(base) == "idle"
    assert derive_state({**base, "turn_running": 1}) == "working"
    assert derive_state({**base, "bg_running": 2}) == "working"
    assert derive_state({**base, "turn_running": 1, "questions_pending": 1}) == "needs_you"
    assert derive_state({**base, "questions_pending": 1, "archived_at": "t"}) == "archived"
    assert head("a\n b", 300) == "a b" and tail("x" * 10, 4) == "…xxx"


def test_a_summary_reads_as_words_from_the_start_of_a_sentence():
    """interaction-review.md §3: AgentBoard showed raw Markdown, and a reply's
    last words began mid-sentence."""
    from server.ledger import tail, unmark

    reply = (
        "## What I did\n\n- Moved **the pin** in `Dockerfile`\n- Ran [every suite](https://x/y)\n\n"
        "> quoted\n\n```bash\nmake test\n```\nAll *green*."
    )
    assert head(reply) == "What I did Moved the pin in Dockerfile Ran every suite quoted make test All green."
    # Pairs only: a path's underscore or a lone star is left as it is.
    assert unmark("snake_case and 2 * 3") == "snake_case and 2 * 3"
    long = "a" * 200 + ". " + "The fix is in. " + "b" * 60 + " Done."
    out = tail(long, 120)
    assert out == "… The fix is in. " + "b" * 60 + " Done."
    # A boundary only near the end does not cut away nearly everything.
    assert tail("x" * 400 + " Done.", 300).startswith("…x")
    assert head([{"type": "text", "text": "hi"}, {"type": "image"}]) == "hi"


# ---------------------------------------------------------- off the turn path


async def test_the_bus_callback_never_waits_on_the_database(env):
    """A turn awaits every subscriber. With the Ledger's write held open, a
    broadcast still returns at once and nothing has been written."""
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    gate = asyncio.Event()
    real_write = db.write_ledger

    async def held(items, events):
        await gate.wait()
        await real_write(items, events)

    db.write_ledger = held  # type: ignore[method-assign]
    await asyncio.wait_for(
        mgr._broadcast({"type": "user_message", "session_id": sid, "content": "go"}), timeout=0.5
    )
    await asyncio.sleep(0.05)
    assert await db.get_ledger_item(sid) is None
    gate.set()
    await ledger.drain()
    assert (await db.get_ledger_item(sid))["turns"] == 1


async def test_frames_are_committed_in_batches(env):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    calls = []
    real_write = db.write_ledger

    async def counting(items, events):
        calls.append((len(items), len(events)))
        await real_write(items, events)

    db.write_ledger = counting  # type: ignore[method-assign]
    # Sent back to back, before the writer has had the loop: one commit.
    for i in range(40):
        await mgr._broadcast({"type": "user_message", "session_id": sid, "content": f"m{i}"})
    await ledger.drain()
    assert calls == [(1, 40)]
    assert (await db.get_ledger_item(sid))["turns"] == 40


async def test_a_failed_write_is_logged_and_the_ledger_goes_on(env, caplog):
    mgr, db, ledger = env
    sid = (await _session(mgr)).id
    real_write = db.write_ledger
    failures = [RuntimeError("disk full")]

    async def flaky(items, events):
        if failures:
            raise failures.pop()
        await real_write(items, events)

    db.write_ledger = flaky  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="server.ledger"):
        await _send(mgr, ledger, {"type": "user_message", "session_id": sid, "content": "lost"})
    assert "not written" in caplog.text
    await _send(mgr, ledger, {"type": "user_message", "session_id": sid, "content": "kept"})
    assert (await db.get_ledger_item(sid))["last_prompt"] == "kept"


async def test_a_real_turn_records_without_waiting(env):
    """The whole path: a turn through `send_message` with a scripted backend,
    its frames carrying the files the harness said it wrote."""
    mgr, db, ledger = env
    s = await _session(mgr)
    script = [
        HarnessEvent(type="tool_use", tool_name="Write", tool_use_id="w",
                     tool_input={"file_path": "/w/new.md"}, paths_written=["/w/new.md"]),
        HarnessEvent(type="tool_result", tool_use_id="w", content="ok", is_error=False),
        HarnessEvent(type="text", content="Wrote the notes."),
        HarnessEvent(type="result", session_id="cli-1", cost=0.0, num_turns=1),
    ]

    class Scripted(FakeRunBase):
        name = "scripted"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            pass

        def stream(self):
            async def gen():
                for e in script:
                    yield e
            return gen()

        async def stop(self):
            pass

    mgr._make_run = lambda s, agent=None, connectors=None: Scripted()  # type: ignore[method-assign]
    frames = [f async for f in mgr.send_message(s.id, "write the notes")]
    assert any(f.get("paths_written") == ["/w/new.md"] for f in frames if f["type"] == "tool_use")
    await ledger.drain()
    item = await db.get_ledger_item(s.id)
    assert item["state"] == "idle"
    assert item["summary"] == "Wrote the notes."
    assert item["files_touched"] == ["/w/new.md"]
    assert [k for k, _ in await _events(db, s.id)] == ["turn_started", "turn_ended"]


# ------------------------------------------------------------------ restart


async def test_a_restart_re_derives_what_was_live(env):
    mgr, db, ledger = env
    busy = (await _session(mgr, "busy")).id
    waiting = (await _session(mgr, "waiting")).id
    await _send(
        mgr, ledger,
        {"type": "status", "session_id": busy, "status": "running"},
        {"type": "question_request", "session_id": waiting, "question_id": "q", "questions": []},
    )
    assert (await db.get_ledger_item(busy))["state"] == "working"
    assert (await db.get_ledger_item(waiting))["state"] == "needs_you"
    await ledger.stop()

    again = LedgerManager()
    again.bind(mgr, db)
    await again.start()
    try:
        assert (await db.get_ledger_item(busy))["state"] == "idle"
        assert (await db.get_ledger_item(waiting))["state"] == "idle"
    finally:
        await again.stop()


# ------------------------------------------------------------------ backfill


async def _history(db, sid, rows):
    for seq, row in enumerate(rows):
        await db.append_message(sid, seq, created_at=f"2026-12-0{1 + seq % 5}T00:00:0{seq % 10}+00:00", **row)


async def test_the_backfill_builds_items_from_what_is_stored_on_both_backends():
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    agent = await db.get_system_agent(user_id=None)
    claude = await mgr.create_session(agent["id"], "claude work", None)
    codex = await mgr.create_session(agent["id"], "codex work", None, backend="codex")
    empty = await mgr.create_session(agent["id"], "nothing yet", None)
    await _history(db, claude.id, [
        {"role": "user", "type": "text", "content": "first ask"},
        {"role": "assistant", "type": "tool_use", "tool_name": "Edit", "tool_use_id": "e1",
         "tool_input": {"file_path": "/c/a.py"}},
        {"role": "tool", "type": "tool_result", "tool_use_id": "e1", "content": "ok", "is_error": False},
        {"role": "assistant", "type": "tool_use", "tool_name": "Write", "tool_use_id": "e2",
         "tool_input": {"file_path": "/c/failed.py"}},
        {"role": "tool", "type": "tool_result", "tool_use_id": "e2", "content": "no", "is_error": True},
        {"role": "assistant", "type": "text", "content": "First answer."},
        {"role": "system", "type": "error", "content": INTERRUPTED_BY_USER},
        {"role": "user", "type": "text", "content": "second ask"},
        {"role": "system", "type": "error", "content": "rate limited"},
        {"role": "assistant", "type": "text", "content": "Second answer."},
    ])
    await _history(db, codex.id, [
        {"role": "user", "type": "text", "content": "codex ask"},
        {"role": "assistant", "type": "tool_use", "tool_name": "Write", "tool_use_id": "w1",
         "tool_input": {"file_path": "/x/w.py"}},
        {"role": "tool", "type": "tool_result", "tool_use_id": "w1", "content": "done", "is_error": False},
        {"role": "assistant", "type": "text", "content": "update: /x/a.py\nadd: /x/b.py"},
        {"role": "assistant", "type": "text", "content": "Codex answer.\nupdate: not a change list"},
    ])
    await mgr.archive_session(codex.id, replace=False)

    ledger = LedgerManager()
    ledger.bind(mgr, db)
    await ledger.start()
    try:
        await asyncio.wait_for(ledger.backfill_done.wait(), timeout=5)
        c = await db.get_ledger_item(claude.id)
        assert c["turns"] == 2 and c["errors"] == 1
        assert c["last_prompt"] == "second ask" and c["summary"] == "Second answer."
        assert c["files_touched"] == ["/c/a.py"] and c["state"] == "idle"
        assert c["last_activity_at"].startswith("2026-12-0")
        x = await db.get_ledger_item(codex.id)
        assert x["files_touched"] == ["/x/w.py", "/x/a.py", "/x/b.py"]
        assert x["summary"] == "Codex answer. update: not a change list"
        assert x["state"] == "archived"
        e = await db.get_ledger_item(empty.id)
        assert e["turns"] == 0 and e["state"] == "idle"
        assert [k for k, _ in await _events(db, claude.id)] == ["backfilled"]
    finally:
        await ledger.stop()

    # Idempotent by existence: a second start adds nothing.
    again = LedgerManager()
    again.bind(mgr, db)
    await again.start()
    try:
        assert again.backfill_done.is_set()
        assert [k for k, _ in await _events(db, claude.id)] == ["backfilled"]
    finally:
        await again.stop()
        await mgr.stop_all_held_processes()
        await db.close()


async def test_a_backfill_cut_short_resumes_where_it_stopped(monkeypatch):
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    agent = await db.get_system_agent(user_id=None)
    sessions = [await mgr.create_session(agent["id"], f"s{i}", None) for i in range(5)]
    monkeypatch.setattr(ledger_mod, "BACKFILL_CHUNK", 2)

    first = LedgerManager()
    first.bind(mgr, db)
    real = first._backfill_chunk
    chunks = 0

    async def one_chunk_then_crash():
        nonlocal chunks
        chunks += 1
        if chunks > 1:
            raise asyncio.CancelledError  # the process ends mid-backfill
        await real()

    first._backfill_chunk = one_chunk_then_crash  # type: ignore[method-assign]
    await first.start()
    await asyncio.sleep(0.1)
    await first.stop()
    done = [s.id for s in sessions if await db.get_ledger_item(s.id) is not None]
    assert len(done) == 2

    second = LedgerManager()
    second.bind(mgr, db)
    await second.start()
    try:
        await asyncio.wait_for(second.backfill_done.wait(), timeout=5)
        for s in sessions:
            assert await db.get_ledger_item(s.id) is not None
            assert [k for k, _ in await _events(db, s.id)] == ["backfilled"]
    finally:
        await second.stop()
        await mgr.stop_all_held_processes()
        await db.close()


# ------------------------------------------------------ the profile hook (§6)


def test_claude_names_the_files_its_writing_tools_write():
    profile = get_harness("claude-code").profile
    for tool, key in (("Edit", "file_path"), ("Write", "file_path"),
                      ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
        ev = HarnessEvent(type="tool_use", tool_name=tool, tool_input={key: "/p/x"})
        assert profile.written_paths(ev) == ["/p/x"]
        assert profile.history_written_paths(
            {"type": "tool_use", "tool_name": tool, "tool_input": {key: "/p/x"}}
        ) == ["/p/x"]
    for tool in ("Read", "Bash", "Grep"):
        ev = HarnessEvent(type="tool_use", tool_name=tool, tool_input={"file_path": "/p/x", "command": "echo > f"})
        assert profile.written_paths(ev) == []
    assert profile.written_paths(HarnessEvent(type="text", content="Edit /p/x")) == []


async def test_the_run_puts_the_paths_on_the_event_both_backends():
    claude = get_harness("claude-code").create_run()
    await claude._handle_line(json.dumps({
        "type": "assistant",
        "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/a.py"}},
            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}},
        ]},
    }))
    got = [claude._event_queue.get_nowait() for _ in range(2)]
    assert [e.paths_written for e in got] == [["/a.py"], []]

    codex = get_harness("codex").create_run()
    await codex._handle_line(json.dumps({
        "type": "item.started", "item": {"id": "i1", "type": "file_edit", "path": "/b.py"},
    }))
    await codex._handle_line(json.dumps({
        "type": "item.completed",
        "item": {"id": "i2", "type": "file_change",
                 "changes": [{"kind": "update", "path": "/c.py"}, {"kind": "add", "path": "/d.py"}]},
    }))
    await codex._handle_line(json.dumps({
        "type": "item.started", "item": {"id": "i3", "type": "file_read", "path": "/e.py"},
    }))
    got = [codex._event_queue.get_nowait() for _ in range(3)]
    assert [(e.type, e.paths_written) for e in got] == [
        ("tool_use", ["/b.py"]),
        ("text", ["/c.py", "/d.py"]),
        ("tool_use", []),
    ]


def test_codex_history_recognises_only_a_whole_change_list():
    profile = get_harness("codex").profile
    rows = profile.history_written_paths
    assert rows({"role": "assistant", "type": "text", "content": "update: /a\ndelete: /b"}) == ["/a", "/b"]
    assert rows({"role": "assistant", "type": "text", "content": "I will update: /a soon"}) == []
    assert rows({"role": "assistant", "type": "text", "content": "update: /a\nand more"}) == []
    assert rows({"role": "user", "type": "text", "content": "update: /a"}) == []
    assert rows({"type": "tool_use", "tool_name": "Read", "tool_input": {"file_path": "/a"}}) == []
    assert rows({"type": "tool_use", "tool_name": "Edit", "tool_input": {"file_path": "/a"}}) == ["/a"]


def test_the_frame_carries_the_paths_only_when_there_are_some():
    ws = SessionManager._event_to_ws_message
    ev = HarnessEvent(type="tool_use", tool_name="Edit", tool_use_id="t", tool_input={}, paths_written=["/a"])
    assert ws("s", ev)["paths_written"] == ["/a"]
    assert "paths_written" not in ws("s", HarnessEvent(type="tool_use", tool_name="Read", tool_use_id="t"))


# ----------------------------------------------------------------- migration


async def test_an_install_from_before_the_ledger_gains_it_with_both_settings_on(tmp_path):
    """The two agent columns arrive on every existing agent as 'on', and the
    tables on the next boot, with nothing to run by hand."""
    path = str(tmp_path / "old.db")
    db = Database(path)
    await db.initialize()
    try:
        agent = await db.get_system_agent(user_id=None)
        # The agents table as it was: its own CREATE statement without the two
        # columns. (SQLite cannot DROP COLUMN through the comments in it.)
        cur = await db.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'agents'")
        ddl = (await cur.fetchone())[0]
        kept = [
            line for line in ddl.splitlines()
            if "ledger_" not in line and not line.strip().startswith("--")
        ]
        ddl = "\n".join(kept).replace("agents (", "agents_old (", 1)
        ddl = re.sub(r",\s*\)\s*$", "\n)", ddl)
        cols = ", ".join(c for c in db._AGENT_COLS.split(", ") if not c.startswith("ledger_"))
        for stmt in (
            "PRAGMA foreign_keys = OFF",
            "DROP TABLE ledger_events",
            "DROP TABLE ledger_items",
            ddl,
            f"INSERT INTO agents_old ({cols}) SELECT {cols} FROM agents",
            "DROP TABLE agents",
            "ALTER TABLE agents_old RENAME TO agents",
            "PRAGMA foreign_keys = ON",
        ):
            await db.conn.execute(stmt)
        await db.conn.commit()
        assert not await db._has_column("agents", "ledger_shared")
    finally:
        await db.close()

    again = Database(path)
    await again.initialize()
    try:
        row = await again.get_agent(agent["id"], user_id=None)
        assert row["ledger_sees_others"] is True and row["ledger_shared"] is True
        assert await again.list_ledger_items(user_id=None, scoped=False, limit=5) == []
        assert "ledger_items" in again.OWNED_TABLES and "ledger_events" in again.OWNED_TABLES
    finally:
        await again.close()


async def test_a_rename_that_is_the_first_thing_heard_is_still_recorded(env):
    mgr, db, ledger = env
    s = await _session(mgr, "draft")
    s.name = "Release notes"
    await _send(mgr, ledger, {"type": "session_renamed", "session_id": s.id,
                              "name": "Release notes", "previous": "draft"})
    assert (await db.get_ledger_item(s.id))["title"] == "Release notes"
    assert await _events(db, s.id) == [("renamed", "draft → Release notes")]
