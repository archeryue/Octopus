"""Usage (docs/plans/usage.md): each engine's report read into one shape, a
turn recorded and its difference taken, money at list price, history read and
placed once, and `/api/v1/usage` read by whom it may be.

The engine shapes below are the ones the CLIs printed on 2026-12-23 (usage.md
§1): Claude's `result` before and after a `--resume`, Codex's
`turn.completed` and rollout, agy's `session/prompt` answer and conversation
store.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.api_v1 import PREFIX
from server.bundled_apps import BUNDLED_APPS, bundled_dir
from server.database import Database
from server.harness import (
    HistoryUsage,
    TokenCounts,
    TurnUsage,
    UsageHistoryContext,
    get_harness,
)
from server.harness.acp import MODEL_SET, SESSION_OPENED, TURN_END
from server.harness.antigravity import (
    AntigravityEventParser,
    _read_conversation,
    conversation_usage,
)
from server.harness.claude_code import _turn_usage as claude_turn_usage
from server.harness.claude_code import transcript_usage
from server.harness.codex import CodexEventParser, rollout_usage
from server.mcp_identity import mint
from server.usage import backfill as backfill_mod
from server.usage import recorder
from server.usage.backfill import Placer, backfill, backfill_once
from server.usage.pricing import list_cost, price_for
from tests.test_api_v1 import _as, world  # noqa: F401  (fixture)

# Claude's two `result` objects for a turn and its resumed follow-up.
CLAUDE_FIRST = {
    "type": "result", "session_id": "ed2ef004", "total_cost_usd": 0.0400437, "num_turns": 1,
    "usage": {
        "input_tokens": 2, "cache_creation_input_tokens": 9704, "cache_read_input_tokens": 11837,
        "output_tokens": 4, "output_tokens_details": {"thinking_tokens": 0},
        "cache_creation": {"ephemeral_1h_input_tokens": 9704, "ephemeral_5m_input_tokens": 0},
    },
    "modelUsage": {"claude-sonnet-5-5": {
        "inputTokens": 2, "outputTokens": 4, "cacheReadInputTokens": 11837,
        "cacheCreationInputTokens": 9704, "costUSD": 0.0400437, "thinkingTokens": 0,
        "cacheCreationEphemeral5mInputTokens": 0, "cacheCreationEphemeral1hInputTokens": 9704,
    }},
}
CLAUDE_SECOND = {
    "type": "result", "session_id": "ed2ef004", "total_cost_usd": 0.0423097, "num_turns": 1,
    "usage": {
        "input_tokens": 4, "cache_creation_input_tokens": 16, "cache_read_input_tokens": 21540,
        "output_tokens": 4, "cache_creation": {"ephemeral_1h_input_tokens": 16, "ephemeral_5m_input_tokens": 0},
    },
    "modelUsage": {"claude-sonnet-5-5": {
        "inputTokens": 6, "outputTokens": 8, "cacheReadInputTokens": 33377,
        "cacheCreationInputTokens": 9720, "costUSD": 0.0423097,
        "cacheCreationEphemeral5mInputTokens": 0, "cacheCreationEphemeral1hInputTokens": 9720,
    }},
}


# ------------------------------------------------------------------ pricing


def test_a_model_is_priced_by_its_id_then_its_family_and_never_guessed():
    assert price_for("claude-opus-5-5").input == 4.0
    assert price_for("claude-opus-5").input == 5.0                       # not opus-5-5's
    assert price_for("claude-haiku-4-5-20251001").input == 1.0           # a dated id → its family
    assert price_for("gemini-4-neon-high").output == 15.0                # agy's effort suffix
    assert price_for("gpt-5.4-mini-2026-01-01").input == 0.75            # the longer family wins
    assert price_for("some-new-model") is None and price_for(None) is None
    assert list_cost("some-new-model", TokenCounts(input=10)) is None


def test_the_table_reproduces_claudes_own_list_price_figure():
    """Claude's `costUSD` is on the list basis; the table must agree with it,
    or the engine's figure and ours would differ for the same turn."""
    counts = TokenCounts(input=2, cache_write_1h=9704, cache_read=11837, output=4)
    assert list_cost("claude-sonnet-5-5", counts) == pytest.approx(0.0400437, abs=1e-9)


# ---------------------------------------------------------- engine reports


def test_claude_reports_the_turn_and_its_running_totals():
    u = claude_turn_usage(CLAUDE_SECOND)
    assert u.model == "claude-sonnet-5-5"
    assert u.turn == TokenCounts(input=4, cache_write_1h=16, cache_read=21540, output=4)
    total = u.cumulative["claude-sonnet-5-5"]
    assert (total.input, total.cache_write_1h, total.cache_read, total.output) == (6, 9720, 33377, 8)
    assert total.cost_usd == pytest.approx(0.0423097)
    assert claude_turn_usage({"type": "result"}) is None


def test_codex_reports_the_turn_with_its_cached_part_apart():
    parser = CodexEventParser()
    out = parser.parse({"type": "turn.completed", "usage": {
        "input_tokens": 12753, "cached_input_tokens": 11136, "cache_write_input_tokens": 0,
        "output_tokens": 5, "reasoning_output_tokens": 0,
    }})
    result = next(e for e in out.events if e.type == "result")
    assert result.usage.model is None  # the profile's `usage_model` names it
    assert result.usage.turn == TokenCounts(input=1617, cache_read=11136, output=5)


def test_antigravity_reports_the_turn_under_the_model_the_session_runs():
    parser = AntigravityEventParser()
    parser.parse({"method": SESSION_OPENED, "params": {
        "sessionId": "691f", "models": {"currentModelId": "gemini-4-neon-high"},
    }})
    parser.parse({"method": MODEL_SET, "params": {"sessionId": "691f", "modelId": "gemini-4-carbon"}})
    out = parser.parse({"method": TURN_END, "params": {
        "sessionId": "691f", "stopReason": "end_turn",
        "usage": {"inputTokens": 2288, "outputTokens": 24, "cachedReadTokens": 7053,
                  "cachedWriteTokens": 0, "thoughtTokens": 22, "totalTokens": 9365},
    }})
    result = next(e for e in out.events if e.type == "result")
    assert result.usage.model == "gemini-4-carbon"
    assert result.usage.turn == TokenCounts(input=2288, cache_read=7053, output=24, reasoning=22)


# ---------------------------------------------------------------- recorder


def test_a_resumed_turn_is_the_difference_of_the_running_totals():
    first, second = claude_turn_usage(CLAUDE_FIRST), claude_turn_usage(CLAUDE_SECOND)
    # The session began with the first turn: its totals are the turn.
    [(model, counts, from_engine)] = recorder.turn_rows(first, None, model=first.model)
    assert from_engine and counts.cost_usd == pytest.approx(0.0400437)
    previous = {k: asdict(v) for k, v in first.cumulative.items()}
    [(model, counts, from_engine)] = recorder.turn_rows(second, previous, model=second.model)
    assert model == "claude-sonnet-5-5" and from_engine
    assert (counts.input, counts.cache_write_1h, counts.cache_read, counts.output) == (4, 16, 21540, 4)
    # The engine's money difference is the list price of the difference.
    assert counts.cost_usd == pytest.approx(list_cost(model, counts), abs=1e-9)


def test_a_sub_agents_other_model_is_counted_through_the_totals():
    first = claude_turn_usage(CLAUDE_FIRST)
    previous = {k: asdict(v) for k, v in first.cumulative.items()}
    later = TurnUsage(
        model="claude-sonnet-5-5",
        turn=TokenCounts(input=1, output=1),
        cumulative={
            "claude-sonnet-5-5": TokenCounts(input=3, cache_write_1h=9704, cache_read=11837, output=5, cost_usd=0.0400537),
            "claude-haiku-5-5": TokenCounts(input=100, output=50, cost_usd=0.000035),
        },
    )
    rows = recorder.turn_rows(later, previous, model=later.model)
    assert {m for m, _, _ in rows} == {"claude-sonnet-5-5", "claude-haiku-5-5"}


def test_a_resumed_conversation_without_a_baseline_counts_only_the_turn():
    """Totals that carry earlier turns (a conversation from before usage was
    recorded) are not this turn's: it counts its own `usage`, list-priced."""
    second = claude_turn_usage(CLAUDE_SECOND)
    [(model, counts, from_engine)] = recorder.turn_rows(second, None, model=second.model)
    assert not from_engine and counts == second.turn


def test_counters_that_went_backwards_fall_back_to_the_turn():
    second = claude_turn_usage(CLAUDE_SECOND)
    previous = {"claude-sonnet-5-5": asdict(TokenCounts(input=10**6, output=10**6, cost_usd=99.0))}
    [(_, counts, from_engine)] = recorder.turn_rows(second, previous, model=second.model)
    assert not from_engine and counts == second.turn


def _swap(monkeypatch, backend, **hooks):
    """A profile is frozen: its harness gets a copy with these hooks."""
    harness = get_harness(backend)
    monkeypatch.setattr(harness, "profile", dataclasses.replace(harness.profile, **hooks))


class _Session:
    def __init__(self, **kw):
        self.id = kw.get("id", "s1")
        self.user_id = kw.get("user_id")
        self.agent_id = kw.get("agent_id", "a1")
        self.backend = kw.get("backend", "claude-code")
        self.claude_session_id = kw.get("claude_session_id", "ed2ef004")
        self.model = kw.get("model")


async def test_recording_two_claude_turns_stores_each_once_at_the_engines_price(tmp_path):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    s = _Session()
    for obj in (CLAUDE_FIRST, CLAUDE_SECOND):
        await recorder.record_turn(db, session=s, usage=claude_turn_usage(obj), credential=None, credential_id="c1")
    rows = await (await db.conn.execute(
        "SELECT model, input_tokens, cache_read_tokens, output_tokens, cost_usd, cost_basis, credential_id, "
        "cumulative IS NOT NULL FROM usage_records ORDER BY id"
    )).fetchall()
    assert [r[:4] for r in rows] == [("claude-sonnet-5-5", 2, 11837, 4), ("claude-sonnet-5-5", 4, 21540, 4)]
    assert sum(r[4] for r in rows) == pytest.approx(0.0423097)
    assert {r[5] for r in rows} == {"engine"} and {r[6] for r in rows} == {"c1"} and all(r[7] for r in rows)
    assert await db.history_state(recorder.LIVE_SINCE) is not None
    await db.close()


async def test_a_codex_turn_takes_its_model_from_the_profile_hook(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    seen = {}

    async def hook(tenant, credential, resume_id):
        seen["args"] = (tenant, resume_id)
        return "gpt-6.1-sol"

    _swap(monkeypatch, "codex", usage_model=hook)
    s = _Session(backend="codex", claude_session_id="thread-1", user_id="u1")
    usage = TurnUsage(model=None, turn=TokenCounts(input=1000, cache_read=500, output=100))
    await recorder.record_turn(db, session=s, usage=usage, credential=None, credential_id=None)
    row = await (await db.conn.execute("SELECT model, cost_usd, cost_basis, user_id FROM usage_records")).fetchone()
    assert seen["args"] == ("u1", "thread-1")
    assert row[0] == "gpt-6.1-sol" and row[2] == "list" and row[3] == "u1"
    assert row[1] == pytest.approx((1000 * 2 + 500 * 0.1 + 100 * 10) / 1e6)
    await db.close()


async def test_a_recording_failure_never_reaches_the_turn(tmp_path):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    await db.close()  # every write now fails
    await recorder.record_turn(
        db, session=_Session(), usage=claude_turn_usage(CLAUDE_FIRST), credential=None, credential_id=None
    )


# ----------------------------------------------------------------- history


def _claude_line(msg_id, request, model="claude-opus-5-5", *, block="text", at="2026-12-01T10:00:00Z",
                 session="sess-1", cwd="/work", usage=None):
    return json.dumps({
        "type": "assistant", "requestId": request, "timestamp": at, "sessionId": session, "cwd": cwd,
        "message": {"id": msg_id, "model": model, "content": [{"type": block}],
                    "usage": usage or {"input_tokens": 3, "cache_read_input_tokens": 100,
                                       "cache_creation": {"ephemeral_5m_input_tokens": 7, "ephemeral_1h_input_tokens": 0},
                                       "cache_creation_input_tokens": 7, "output_tokens": 9}},
    })


def test_a_claude_transcript_counts_each_api_message_once():
    lines = [
        _claude_line("m1", "r1", block="thinking"),
        _claude_line("m1", "r1", block="text"),      # the same message, its next block
        _claude_line("m2", "r2"),
        _claude_line("m3", "r3", model="<synthetic>"),
        json.dumps({"type": "user", "message": {"content": "hi"}}),
        "not json",
    ]
    records = transcript_usage(lines, path="/h/.claude/projects/-work/sess-1.jsonl")
    assert [r.source_key for r in records] == ["m1:r1", "m2:r2"]
    assert records[0].counts == TokenCounts(input=3, cache_write_5m=7, cache_read=100, output=9)
    assert records[0].working_dir == "/work" and records[0].engine_session == "sess-1"
    sub = transcript_usage([_claude_line("m9", "r9")], path="/h/.claude/projects/-work/sess-1/subagents/agent-x.jsonl")
    assert sub[0].parent_engine_session == "sess-1"


def _codex_rollout(thread="t1", copy_of=None):
    meta = {"type": "session_meta", "timestamp": "2026-12-02T00:00:00Z", "payload": {"id": thread, "cwd": "/work"}}
    ctx = {"type": "turn_context", "timestamp": "2026-12-02T00:00:01Z", "payload": {"model": "gpt-6.1-sol", "cwd": "/work"}}

    def tc(ts, inp, cached, out):
        return {"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
                                  "reasoning_output_tokens": 0},
            "last_token_usage": {}}}}

    return [json.dumps(x) for x in (
        meta, ctx,
        tc("2026-12-02T00:00:02Z", 1000, 800, 10),
        tc("2026-12-02T00:00:03Z", 1000, 800, 10),   # repeated: nothing new
        tc("2026-12-02T00:00:09Z", 2500, 2000, 30),
    )]


def test_a_codex_rollout_counts_each_growth_once_and_a_fork_copy_adds_nothing():
    a = rollout_usage(_codex_rollout("t1"))
    assert [r.counts for r in a] == [
        TokenCounts(input=200, cache_read=800, output=10),
        TokenCounts(input=300, cache_read=1200, output=20),
    ]
    assert {r.model for r in a} == {"gpt-6.1-sol"} and a[0].working_dir == "/work"
    copied = rollout_usage(_codex_rollout("t2"))  # the same events under a forked thread id
    assert [r.source_key for r in copied] == [r.source_key for r in a]


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(number, value):
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _agy_store(path: Path, generations, times):
    usage = lambda inp, out, read, thought: b"".join(  # noqa: E731
        [_field(1, 1532), _field(2, inp), _field(3, out), *([_field(5, read)] if read else []),
         _field(6, out), _field(9, thought)]
    )
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer)")
    conn.execute("CREATE TABLE steps (idx integer, metadata blob)")
    for idx, (inp, out, read, thought, model) in enumerate(generations):
        message = _field(4, usage(inp, out, read, thought)) + _field(19, model.encode())
        conn.execute("INSERT INTO gen_metadata VALUES (?, ?, 0)", (idx, _field(1, message) + _field(4, b"x")))
    for idx, t in enumerate(times):
        conn.execute("INSERT INTO steps VALUES (?, ?)", (idx, _field(1, _field(1, t))))
    conn.commit()
    conn.close()


def test_an_agy_store_reads_back_what_acp_reported(tmp_path):
    """The field numbers are the ones checked against two real turns."""
    db = tmp_path / "691f.db"
    t0 = int(datetime(2026, 12, 23, 2, 3, 54, tzinfo=UTC).timestamp())
    _agy_store(db, [(9244, 24, 0, 22, "gemini-4-neon"), (2288, 24, 7053, 22, "gemini-4-neon")], [t0, t0 + 5, t0 + 5])
    generations, times = _read_conversation(str(db))
    records = conversation_usage(generations, times, session_id="691f", credential_id="cred")
    assert [r.counts for r in records] == [
        TokenCounts(input=9244, output=24, reasoning=22),
        TokenCounts(input=2288, cache_read=7053, output=24, reasoning=22),
    ]
    assert records[0].at.startswith("2026-12-23T02:03:54") and records[1].at.startswith("2026-12-23T02:03:59")
    assert {r.engine_session for r in records} == {"691f"} and {r.credential_id for r in records} == {"cred"}


# --------------------------------------------------------------- placement


def _rec(**kw):
    return HistoryUsage(
        source="claude_transcript", source_key=kw.pop("key", "k"), at=kw.pop("at", "2026-12-01T10:00:00Z"),
        model="claude-opus-5-5", counts=TokenCounts(input=1), **kw,
    )


def _placer():
    sessions = [
        {"id": "s1", "user_id": "aaaaaaaaaaaa", "agent_id": "weber", "backend": "claude-code",
         "working_dir": "/work", "claude_session_id": "now-1", "credential_id": None,
         "created_at": "2026-11-30T00:00:00+00:00", "last_activity_at": "2026-12-01T12:00:00+00:00"},
        {"id": "s2", "user_id": "aaaaaaaaaaaa", "agent_id": "weber", "backend": "claude-code",
         "working_dir": "/shared", "claude_session_id": None, "credential_id": None,
         "created_at": "2026-11-30T00:00:00+00:00", "last_activity_at": "2026-12-02T00:00:00+00:00"},
        {"id": "s3", "user_id": "aaaaaaaaaaaa", "agent_id": "weber", "backend": "claude-code",
         "working_dir": "/shared", "claude_session_id": None, "credential_id": None,
         "created_at": "2026-11-30T00:00:00+00:00", "last_activity_at": "2026-12-02T00:00:00+00:00"},
        {"id": "s4", "user_id": "aaaaaaaaaaaa", "agent_id": "charlie", "backend": "claude-code",
         "working_dir": "/mixed", "claude_session_id": None, "credential_id": None,
         "created_at": "2026-11-30T00:00:00+00:00", "last_activity_at": "2026-12-02T00:00:00+00:00"},
        {"id": "s5", "user_id": "aaaaaaaaaaaa", "agent_id": "doctor", "backend": "claude-code",
         "working_dir": "/mixed", "claude_session_id": None, "credential_id": None,
         "created_at": "2026-11-30T00:00:00+00:00", "last_activity_at": "2026-12-02T00:00:00+00:00"},
    ]
    return Placer(
        sessions=sessions,
        credentials=[{"id": "cx", "user_id": "bbbbbbbbbbbb", "backend": "codex"}],
        people=["aaaaaaaaaaaa", "bbbbbbbbbbbb"],
        admin="aaaaaaaaaaaa",
    )


def test_a_record_is_placed_by_resume_id_then_directory_and_time():
    p = _placer()
    by_id = p.place("claude-code", _rec(engine_session="now-1", working_dir="/elsewhere"))
    assert (by_id.session_id, by_id.placement) == ("s1", "session")
    sub = p.place("claude-code", _rec(engine_session="old", parent_engine_session="now-1"))
    assert sub.session_id == "s1"
    one = p.place("claude-code", _rec(engine_session="old", working_dir="/work"))
    assert (one.session_id, one.agent_id) == ("s1", "weber")
    agent_only = p.place("claude-code", _rec(working_dir="/shared"))
    assert (agent_only.session_id, agent_only.agent_id, agent_only.placement) == (None, "weber", "agent")
    mixed = p.place("claude-code", _rec(working_dir="/mixed"))
    assert (mixed.agent_id, mixed.placement, mixed.user_id) == (None, "unplaced", "aaaaaaaaaaaa")
    late = p.place("claude-code", _rec(working_dir="/work", at="2026-12-20T00:00:00Z"))
    assert late.placement == "unplaced"  # outside the session's life


def test_work_no_session_ran_is_outside_and_belongs_to_whose_it_is():
    p = _placer()
    mine = p.place("claude-code", _rec(working_dir="/srv/x/users/bbbbbbbbbbbb/workspace"))
    assert (mine.placement, mine.user_id) == ("outside", "bbbbbbbbbbbb")
    cred = p.place("codex", _rec(working_dir="/tmp/x", credential_id="cx"))
    assert cred.user_id == "bbbbbbbbbbbb"
    nobody = p.place("claude-code", _rec(working_dir="/tmp/e2e"))
    assert (nobody.placement, nobody.user_id) == ("outside", "aaaaaaaaaaaa")  # the admin's machine


async def test_a_backfill_takes_history_before_live_recording_once(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    cutoff = datetime(2026, 12, 23, tzinfo=UTC)
    await db.set_history_state(recorder.LIVE_SINCE, cutoff.isoformat())
    records = [
        _rec(key="old", at=(cutoff - timedelta(days=1)).isoformat(), working_dir="/tmp/x"),
        _rec(key="new", at=(cutoff + timedelta(minutes=1)).isoformat(), working_dir="/tmp/x"),
    ]

    async def history(ctx: UsageHistoryContext):
        for r in records:
            yield r

    for backend in ("claude-code", "codex", "antigravity"):
        _swap(monkeypatch, backend, usage_history=history if backend == "claude-code" else None)
    assert await backfill(db) == 1
    assert await backfill(db) == 0  # nothing twice
    row = await (await db.conn.execute(
        "SELECT source_key, placement, cost_basis, cost_usd FROM usage_records"
    )).fetchone()
    assert row[:3] == ("old", "outside", "list") and row[3] == pytest.approx(4 / 1e6)
    await backfill_once(db)
    assert await db.history_state(backfill_mod.DONE) is not None
    await db.close()


# ---------------------------------------------------------------- reading


async def _seed(db, rows):
    base = {
        "credential_id": None, "backend": "claude-code", "model": "claude-opus-5-5",
        "input_tokens": 0, "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 0,
        "cache_read_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        "cost_basis": "list", "source": "turn", "engine_session": None, "placement": "session",
    }
    await db.insert_usage([{**base, "source_key": f"k{i}", **r} for i, r in enumerate(rows)])


async def test_the_summary_splits_and_buckets_in_the_persons_calendar(world):  # noqa: F811
    db, c = world["db"], world["c"]
    a, v = world["archer"], world["vera"]
    uid, agent, bare = a["user"]["id"], a["agent"]["id"], a["bare"]["id"]
    sid = a["session"].id
    await _seed(db, [
        # Thursday 2026-12-17, 02:30 and 03:30 Los Angeles: either side of a 03:00 reset.
        {"user_id": uid, "session_id": sid, "agent_id": agent, "at": "2026-12-17T10:30:00+00:00",
         "output_tokens": 10, "cost_usd": 1.0},
        {"user_id": uid, "session_id": sid, "agent_id": agent, "at": "2026-12-17T11:30:00+00:00",
         "output_tokens": 20, "cost_usd": 2.0, "backend": "codex", "model": "gpt-6.1-sol"},
        {"user_id": uid, "session_id": None, "agent_id": None, "placement": "outside",
         "at": "2026-12-18T00:00:00+00:00", "cost_usd": 0.5},
        {"user_id": uid, "session_id": a["bare_session"].id, "agent_id": bare,
         "at": "2026-12-18T00:00:00+00:00", "cost_usd": 4.0},
        {"user_id": v["user"]["id"], "session_id": v["session"].id, "agent_id": v["agent"]["id"],
         "at": "2026-12-18T00:00:00+00:00", "cost_usd": 100.0},
    ])
    params = {"from": "2026-12-10T00:00:00Z", "to": "2026-12-24T00:00:00Z", "tz": "America/Los_Angeles",
              "per": "week", "week_start": "thu", "week_hour": "3"}
    r = await c.get(f"{PREFIX}/usage/summary", params={**params, "by": "backend"}, headers=_as(a["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["totals"]["cost_usd"] == pytest.approx(7.5)  # Vera's 100 is hers
    assert {g["key"]: g["label"] for g in body["groups"]} == {"claude-code": "Claude Code", "codex": "Codex"}
    starts = [(b["start"], b["cost_usd"]) for b in body["buckets"]]
    assert starts == [("2026-12-10T03:00:00-08:00", 1.0), ("2026-12-17T03:00:00-08:00", 6.5)]
    by_agent = (await c.get(f"{PREFIX}/usage/summary", params={**params, "by": "agent"}, headers=_as(a["token"]))).json()
    labels = {g["key"]: g["label"] for g in by_agent["groups"]}
    assert labels == {agent: "archer-agent", bare: "archer-bare", "~outside": "Outside Octopus"}


async def test_a_session_sees_the_agents_it_may_and_the_rest_as_one(world):  # noqa: F811
    db, c, a = world["db"], world["c"], world["archer"]
    uid, agent, bare = a["user"]["id"], a["agent"]["id"], a["bare"]["id"]
    await _seed(db, [
        {"user_id": uid, "session_id": a["session"].id, "agent_id": agent, "at": "2026-12-18T00:00:00+00:00", "cost_usd": 1.0},
        {"user_id": uid, "session_id": a["bare_session"].id, "agent_id": bare, "at": "2026-12-18T00:00:00+00:00", "cost_usd": 4.0},
    ])
    await db.conn.execute("UPDATE agents SET ledger_sees_others = 0 WHERE id = ?", (agent,))
    await db.conn.commit()
    token = mint(a["session"].id, None, uid)
    params = {"from": "2026-12-10T00:00:00Z", "to": "2026-12-24T00:00:00Z", "by": "agent"}
    body = (await c.get(f"{PREFIX}/usage/summary", params=params, headers=_as(token))).json()
    assert {g["key"]: g["cost_usd"] for g in body["groups"]} == {agent: 1.0, "~other": 4.0}
    assert body["totals"]["cost_usd"] == pytest.approx(5.0)
    sessions = (await c.get(f"{PREFIX}/usage/sessions", params=params, headers=_as(token))).json()
    assert [s["session_id"] for s in sessions] == [a["session"].id]
    mine = (await c.get(f"{PREFIX}/usage/sessions", params=params, headers=_as(a["token"]))).json()
    assert [s["session_id"] for s in mine] == [a["bare_session"].id, a["session"].id]
    assert mine[0]["agent_name"] == "archer-bare" and mine[0]["name"] == "archer's bare"


async def test_a_range_given_as_a_window_starts_where_its_week_does(world):  # noqa: F811
    c, a = world["c"], world["archer"]
    body = (await c.get(
        f"{PREFIX}/usage/summary",
        params={"since": "30d", "per": "week", "tz": "UTC", "week_start": "thu", "week_hour": "3"},
        headers=_as(a["token"]),
    )).json()
    start = datetime.fromisoformat(body["start"])
    assert start.weekday() == 3 and start.hour == 3 and start.minute == 0
    bad = await c.get(f"{PREFIX}/usage/summary", params={"tz": "Mars/Base"}, headers=_as(a["token"]))
    assert bad.status_code == 422


def test_usage_ships_for_every_account():
    app = next(b for b in BUNDLED_APPS if b.slug == "usage")
    assert app.pinned and not app.admin_only
    folder = Path(bundled_dir("usage"))
    for name in ("index.html", "app.js", "app.css", "icon.svg", "octopus.json"):
        assert (folder / name).is_file()
    manifest = json.loads((folder / "octopus.json").read_text())
    assert manifest["navigate"] == "hash" and manifest["links"]
    # It reads only the person's own usage, with the bearer it was opened with.
    script = (folder / "app.js").read_text()
    assert "/api/v1/usage/" in script and "octopus_app_token" in script


async def test_a_row_written_with_columns_left_out_is_kept_not_dropped(tmp_path):
    """A NULL in a NOT NULL column would make `INSERT OR IGNORE` drop the row
    without a word; left-out columns take their defaults instead."""
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    added = await db.insert_usage([{
        "user_id": "u", "backend": "codex", "at": "2026-12-01T00:00:00+00:00",
        "source": "turn", "source_key": "only-the-key", "output_tokens": 5,
    }])
    assert added == 1
    row = await (await db.conn.execute(
        "SELECT input_tokens, output_tokens, cost_basis, placement FROM usage_records"
    )).fetchone()
    assert tuple(row) == (0, 5, "unpriced", "session")
    await db.close()
