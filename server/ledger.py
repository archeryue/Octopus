"""The Ledger's writer (docs/plans/ledger-and-agentboard.md §3).

`LedgerManager` keeps one item per session — what it is, what state it is in,
what it last did — and a timeline of its events, written by the system from
the frames the SessionManager already broadcasts. No model writes it, and no
turn waits on it:

- `_on_broadcast` runs *inside* the turn (`_broadcast` awaits every
  subscriber), so it does no I/O. It keeps the frames it cares about, cut to
  what the Ledger stores, with the session's identity read from memory, on an
  in-memory queue, and returns.
- One writer task drains the queue, folds a batch of frames into whole item
  rows, and commits them at once. A failed write is logged and the batch
  dropped; it is never raised into anything.
- The same task backfills, in chunks between batches, every session that
  existed before the Ledger did (§3.3). Being the one task that writes means a
  backfilled row and a live one can never overwrite each other.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from .harness.registry import get_harness, has_backend
from .runtime import RuntimeOffline
from .sessions.base import NOT_A_FAILURE

if TYPE_CHECKING:
    from .database import Database
    from .sessions import SessionManager

logger = logging.getLogger(__name__)

# What an item and an event keep of any text (§3.1): enough to say what it is;
# the transcript is the record.
TEXT_CAP = 300
FILES_CAP = 50
# How many frames one commit takes at most, and how many sessions one backfill
# chunk reads, so neither starves the other.
BATCH_MAX = 500
BACKFILL_CHUNK = 20
# Tool calls whose result is still owed, kept so the result can confirm the
# write. Bounded: a result that never comes must not grow this forever.
_AWAITING_MAX = 4096

STATES = ("working", "needs_you", "idle", "archived")
EVENT_KINDS = (
    "turn_started", "turn_ended", "turn_failed", "turn_interrupted", "question",
    "bg_started", "bg_completed", "delegated", "archived", "unarchived",
    "renamed", "backfilled",
)

# The frames the Ledger reads. Everything else — deltas, sub-agent cards,
# cards, schedules — passes it by.
_FRAMES = frozenset({
    "user_message", "status", "assistant_text", "result", "error",
    "question_request", "question_answer", "question_withdrawn",
    "bg_started", "bg_completed", "session_archived", "session_unarchived", "session_forked",
    "session_renamed", "tool_use", "tool_result",
})


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def plain(content: Any) -> str:
    """A message's words: a string as it is, the text blocks of a list."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(b.get("text") or "") if isinstance(b, dict) else str(b) for b in content
        )
    return str(content)


# Markdown that only means something across lines (a heading, a list, a quote)
# or as a pair of marks: on one line it is noise (interaction-review.md §3).
_LINE_MARK = re.compile(r"^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)")
_FENCE = re.compile(r"^\s*(?:```|~~~)[^\n]*$", re.MULTILINE)
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_EMPHASIS = re.compile(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])")
_CODE = re.compile(r"`([^`\n]+)`")
# Where a sentence ends and the next begins.
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=\S)|(?<=[。！？])")


def unmark(text: str) -> str:
    """A text's words without its Markdown, keeping its lines."""
    s = _FENCE.sub("", text)
    s = "\n".join(_LINE_MARK.sub("", line) for line in s.splitlines())
    s = _IMAGE.sub(r"\1", s)
    s = _LINK.sub(r"\1", s)
    s = _STRONG.sub(r"\2", s)
    s = _EMPHASIS.sub(r"\1", s)
    return _CODE.sub(r"\1", s)


def _one_line(text: Any) -> str:
    return " ".join(unmark(plain(text)).split())


def head(text: Any, cap: int = TEXT_CAP) -> str:
    """The start of a text, on one line."""
    s = _one_line(text)
    return s if len(s) <= cap else s[: cap - 1] + "…"


def tail(text: Any, cap: int = TEXT_CAP) -> str:
    """The end of a text, on one line — where a reply says what it concluded —
    starting at a sentence when one starts in the first two thirds of what
    fits, rather than in the middle of one."""
    s = _one_line(text)
    if len(s) <= cap:
        return s
    end = s[-(cap - 1):]
    found = _SENTENCE.search(end, 0, (2 * len(end)) // 3)
    if found and found.end() > 0:
        return "… " + end[found.end():]
    return "…" + end


def derive_state(item: dict[str, Any]) -> str:
    """`state` from the counters, never guessed (§3.1). A waiting question
    outranks a running turn: the turn is waiting on the person."""
    if item.get("archived_at"):
        return "archived"
    if item.get("questions_pending", 0) > 0:
        return "needs_you"
    if item.get("turn_running") or item.get("bg_running", 0) > 0:
        return "working"
    return "idle"


def add_files(files: list[str], paths: list[str]) -> list[str]:
    """Newest last, each path once, at most FILES_CAP."""
    out = [f for f in files if f not in paths]
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out[-FILES_CAP:]


def _value(v: Any) -> Any:
    return v.value if isinstance(v, Enum) else v


@dataclass(frozen=True)
class _Ctx:
    """Who a session is, read from memory when the frame was sent."""

    user_id: str | None
    agent_id: str | None
    origin: str
    parent_session_id: str | None
    name: str
    created_at: str
    delegation_request: str | None


@dataclass(frozen=True)
class _Rec:
    """One frame, as much of it as the Ledger keeps."""

    at: str
    session_id: str
    type: str
    data: dict[str, Any]
    ctx: _Ctx | None


def _ctx_of(session: Any) -> _Ctx:
    return _Ctx(
        user_id=session.user_id,
        agent_id=session.agent_id,
        origin=session.origin or "user",
        parent_session_id=session.parent_session_id or session.forked_from_session_id,
        name=session.name,
        created_at=session.created_at,
        delegation_request=session.delegation_request,
    )


def _ctx_of_row(row: dict[str, Any]) -> _Ctx:
    return _Ctx(
        user_id=row.get("user_id"),
        agent_id=row.get("agent_id"),
        origin=row.get("origin") or "user",
        parent_session_id=row.get("parent_session_id") or row.get("forked_from_session_id"),
        name=row.get("name") or "",
        created_at=row.get("created_at") or now_iso(),
        delegation_request=row.get("delegation_request"),
    )


def new_item(session_id: str, ctx: _Ctx, at: str) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "user_id": ctx.user_id,
        "agent_id": ctx.agent_id,
        "origin": ctx.origin,
        "parent_session_id": ctx.parent_session_id,
        "title": ctx.name,
        "state": "idle",
        "summary": "",
        "last_prompt": "",
        "files_touched": [],
        "turns": 0,
        "errors": 0,
        "bg_running": 0,
        "questions_pending": 0,
        "turn_running": 0,
        "created_at": ctx.created_at,
        "last_activity_at": at,
        "archived_at": None,
        "updated_at": at,
    }


class LedgerManager:
    BROADCAST_KEY = "__ledger__"

    def __init__(self) -> None:
        self.session_mgr: SessionManager | None = None
        self.db: Database | None = None
        self._queue: deque[_Rec] = deque()
        # Made again by `start`: an asyncio primitive binds to the loop that
        # first waits on it, and a process (or a test run) may start this on
        # more than one.
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Writing tool calls whose result has not come back: tool_use_id →
        # (session id, paths). Filled by the callback, so a result can never
        # overtake the call it confirms.
        self._awaiting: OrderedDict[str, tuple[str, list[str]]] = OrderedDict()
        # Frames enqueued and frames written, so `drain` can wait for "all
        # that was sent before I asked".
        self._enqueued = 0
        self._written = 0
        self._progress = asyncio.Condition()
        self._backfill_ids: deque[str] | None = None
        self.backfill_done = asyncio.Event()

    # ------------------------------------------------------------ lifecycle

    def bind(self, session_mgr: SessionManager, db: Database) -> None:
        self.session_mgr = session_mgr
        self.db = db
        session_mgr.on_broadcast(self.BROADCAST_KEY, self._on_broadcast)

    async def start(self, *, backfill: bool = True) -> None:
        """Re-derive live state a restart ended, then start the writer."""
        assert self.db is not None, "bind() first"
        self._wake = asyncio.Event()
        self._progress = asyncio.Condition()
        self.backfill_done = asyncio.Event()
        self._written = self._enqueued - len(self._queue)
        try:
            changed = await self.db.reset_ledger_live_state(now_iso())
            if changed:
                logger.info("Ledger: %d item(s) were mid-work when the last process ended", changed)
        except Exception:
            logger.exception("Ledger: could not reset live state")
        if backfill:
            self._backfill_ids = deque()
            try:
                self._backfill_ids.extend(await self.db.session_ids_without_ledger_item())
            except Exception:
                logger.exception("Ledger: could not list sessions to backfill")
            if self._backfill_ids:
                logger.info("Ledger: backfilling %d session(s)", len(self._backfill_ids))
        if not self._backfill_ids:
            self.backfill_done.set()
        self._task = asyncio.create_task(self._run(), name="ledger-writer")
        self._wake.set()

    async def stop(self) -> None:
        """Write what is queued, then stop."""
        if self.session_mgr is not None:
            self.session_mgr.remove_broadcast(self.BROADCAST_KEY)
        task, self._task = self._task, None
        if task is None:
            return
        try:
            await asyncio.wait_for(self.drain(), timeout=5)
        except TimeoutError:
            logger.warning("Ledger: %d frame(s) unwritten at shutdown", len(self._queue))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def drain(self) -> None:
        """Return once every frame enqueued before the call is written."""
        target = self._enqueued
        async with self._progress:
            await self._progress.wait_for(lambda: self._written >= target)

    # ------------------------------------------------------------- the bus

    async def _on_broadcast(self, msg: dict[str, Any]) -> None:
        """On the turn's path: no I/O, no awaits — keep and return."""
        kind = msg.get("type")
        if kind not in _FRAMES:
            return
        rec = self._record(kind, msg)
        if rec is None:
            return
        self._queue.append(rec)
        self._enqueued += 1
        self._wake.set()

    def _record(self, kind: str, msg: dict[str, Any]) -> _Rec | None:
        at = now_iso()
        if kind == "session_archived":
            sid = msg.get("old_session_id")
        elif kind == "session_forked":
            sid = msg.get("fork_session_id")
        else:
            sid = msg.get("session_id")
        if not isinstance(sid, str) or not sid:
            return None

        data: dict[str, Any]
        if kind == "tool_use":
            paths = [p for p in msg.get("paths_written") or [] if isinstance(p, str)]
            tid = msg.get("tool_use_id")
            if not paths or not isinstance(tid, str):
                return None
            self._awaiting[tid] = (sid, paths)
            while len(self._awaiting) > _AWAITING_MAX:
                self._awaiting.popitem(last=False)
            return None  # nothing is written until the result confirms it
        if kind == "tool_result":
            owed = self._awaiting.pop(msg.get("tool_use_id") or "", None)
            if owed is None or msg.get("is_error"):
                return None
            data = {"paths": owed[1]}
        elif kind == "assistant_text":
            paths = [p for p in msg.get("paths_written") or [] if isinstance(p, str)]
            # A text that reports a file change is the change, not the reply.
            data = {"paths": paths} if paths else {"text": tail(msg.get("content"))}
        elif kind == "user_message":
            data = {"text": head(msg.get("content"))}
        elif kind == "status":
            data = {"status": msg.get("status")}
        elif kind == "result":
            data = {"is_error": bool(msg.get("is_error"))}
        elif kind == "error":
            data = {"text": head(msg.get("message")), "code": msg.get("code")}
        elif kind == "question_request":
            questions = msg.get("questions") or []
            first = questions[0] if questions and isinstance(questions[0], dict) else {}
            data = {"text": head(first.get("question") or first.get("header")), "ref": msg.get("question_id")}
        elif kind == "bg_started":
            data = {
                "text": head(msg.get("description") or msg.get("command")),
                "ref": msg.get("task_id"),
            }
        elif kind == "bg_completed":
            code = msg.get("exit_code")
            text = str(msg.get("status") or "")
            if code is not None:
                text += f" (exit {code})"
            data = {"text": text, "ref": msg.get("task_id")}
        elif kind == "session_renamed":
            data = {"name": msg.get("name"), "previous": msg.get("previous")}
        elif kind in ("session_unarchived", "session_forked"):
            data = {"name": msg.get("name")}
        else:  # question_answer, question_withdrawn, session_archived
            data = {"name": msg.get("name")} if kind == "session_archived" else {}

        session = self.session_mgr.sessions.get(sid) if self.session_mgr else None
        return _Rec(at, sid, kind, data, _ctx_of(session) if session is not None else None)

    # ----------------------------------------------------------- the writer

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._queue:
                batch = [self._queue.popleft() for _ in range(min(BATCH_MAX, len(self._queue)))]
                try:
                    await self._write(batch)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Ledger: a batch of %d frame(s) was not written", len(batch))
                async with self._progress:
                    self._written += len(batch)
                    self._progress.notify_all()
            if self._backfill_ids:
                try:
                    await self._backfill_chunk()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Ledger: a backfill chunk failed")
                if self._backfill_ids:
                    self._wake.set()  # more to do, after whatever queued meanwhile
                else:
                    logger.info("Ledger: backfill complete")
                    self.backfill_done.set()

    async def _write(self, batch: list[_Rec]) -> None:
        assert self.db is not None
        items = await self.db.load_ledger_items({r.session_id for r in batch})
        events: list[dict[str, Any]] = []
        touched: set[str] = set()
        for rec in batch:
            item = items.get(rec.session_id)
            if item is None:
                ctx = rec.ctx
                if ctx is None:
                    row = await self.db.get_session_row(rec.session_id)
                    if row is None:
                        continue  # deleted since; its frames have nothing to describe
                    ctx = _ctx_of_row(row)
                    if row.get("archived"):
                        # Archived before it ever had an item: begin it archived.
                        item = new_item(rec.session_id, ctx, rec.at)
                        item["archived_at"] = rec.at
                if item is None:
                    item = new_item(rec.session_id, ctx, rec.at)
                items[rec.session_id] = item
                if ctx.origin == "delegation" and ctx.parent_session_id:
                    parent = (
                        self.session_mgr.sessions.get(ctx.parent_session_id)
                        if self.session_mgr is not None else None
                    )
                    events.append(self._event(
                        {
                            "session_id": ctx.parent_session_id,
                            "user_id": ctx.user_id,
                            "agent_id": parent.agent_id if parent is not None else None,
                        },
                        rec.at, "delegated", head(ctx.delegation_request), rec.session_id,
                    ))
            self._fold(item, rec, events)
            if rec.ctx is not None:
                # Followed live, after the fold so a rename is seen as one.
                item["title"] = rec.ctx.name
                item["agent_id"] = rec.ctx.agent_id
            item["state"] = derive_state(item)
            item["updated_at"] = now_iso()
            touched.add(rec.session_id)
        await self.db.write_ledger([items[s] for s in touched], events)

    @staticmethod
    def _event(item: dict[str, Any], at: str, kind: str, text: str, ref: str | None = None) -> dict[str, Any]:
        return {
            "session_id": item["session_id"],
            "user_id": item.get("user_id"),
            "agent_id": item.get("agent_id"),
            "at": at,
            "kind": kind,
            "text": text,
            "ref": ref,
        }

    def _fold(self, item: dict[str, Any], rec: _Rec, events: list[dict[str, Any]]) -> None:
        d, at, kind = rec.data, rec.at, rec.type
        ev = self._event
        if kind == "user_message":
            item["last_prompt"] = d["text"]
            item["turns"] += 1
            item["last_activity_at"] = at
            events.append(ev(item, at, "turn_started", d["text"]))
        elif kind == "status":
            if d["status"] == "running":
                item["turn_running"] = 1
            elif d["status"] == "idle":
                # Not the questions: an agent's own `octox ask` outlives the
                # turn that asked (its answer is the next turn), and every
                # question that does end with its turn says so first
                # (`question_withdrawn`).
                item["turn_running"] = 0
            item["last_activity_at"] = at
        elif kind == "assistant_text":
            if "paths" in d:
                item["files_touched"] = add_files(item["files_touched"], d["paths"])
            else:
                item["summary"] = d["text"]
            item["last_activity_at"] = at
        elif kind == "tool_result":
            item["files_touched"] = add_files(item["files_touched"], d["paths"])
            item["last_activity_at"] = at
        elif kind == "result":
            if d["is_error"]:
                item["errors"] += 1
                events.append(ev(item, at, "turn_failed", item["summary"]))
            else:
                events.append(ev(item, at, "turn_ended", item["summary"]))
            item["last_activity_at"] = at
        elif kind == "error":
            if d.get("code") == "interrupted":
                events.append(ev(item, at, "turn_interrupted", ""))
            elif d.get("code") != "auto_resumed":
                item["errors"] += 1
                events.append(ev(item, at, "turn_failed", d["text"]))
            item["last_activity_at"] = at
        elif kind == "question_request":
            item["questions_pending"] += 1
            item["last_activity_at"] = at
            events.append(ev(item, at, "question", d["text"], d.get("ref")))
        elif kind in ("question_answer", "question_withdrawn"):
            item["questions_pending"] = max(0, item["questions_pending"] - 1)
            item["last_activity_at"] = at
        elif kind == "bg_started":
            item["bg_running"] += 1
            item["last_activity_at"] = at
            events.append(ev(item, at, "bg_started", d["text"], d.get("ref")))
        elif kind == "bg_completed":
            item["bg_running"] = max(0, item["bg_running"] - 1)
            item["last_activity_at"] = at
            events.append(ev(item, at, "bg_completed", d["text"], d.get("ref")))
        elif kind == "session_archived":
            if not item["archived_at"]:
                item["archived_at"] = at
                events.append(ev(item, at, "archived", ""))
        elif kind == "session_unarchived":
            if item["archived_at"]:
                item["archived_at"] = None
                events.append(ev(item, at, "unarchived", ""))
        elif kind == "session_renamed":
            # From the name the frame says it had: when the rename is the
            # first thing the Ledger hears of a session, the item was just made
            # under the new name already.
            name = d.get("name") or ""
            before = d.get("previous") or item["title"]
            if name and name != before:
                events.append(ev(item, at, "renamed", head(f"{before} → {name}")))
            if name:
                item["title"] = name
        # session_forked: creating the item was the point.

    # --------------------------------------------------------- the backfill

    async def _backfill_chunk(self) -> None:
        assert self.db is not None and self._backfill_ids is not None
        items: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        for _ in range(min(BACKFILL_CHUNK, len(self._backfill_ids))):
            sid = self._backfill_ids.popleft()
            try:
                built = await self._backfill_one(sid)
            except RuntimeOffline as offline:
                # Its history is out of reach for now; the next start tries again.
                logger.warning("Ledger: backfill of %s skipped: %s", sid, offline.reason)
                continue
            if built is not None:
                items.append(built[0])
                events.append(built[1])
        if items:
            await self.db.write_ledger(items, events)

    async def _backfill_one(self, sid: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """An item from what is stored: the row and its history (§3.3)."""
        assert self.db is not None
        if (await self.db.load_ledger_items([sid])).get(sid) is not None:
            return None  # made live since the list was taken
        row = await self.db.get_session_row(sid)
        if row is None:
            return None
        backend = row.get("backend")
        profile = get_harness(backend).profile if has_backend(backend) else None
        item = new_item(sid, _ctx_of_row(row), row.get("created_at") or now_iso())
        written: dict[str, list[str]] = {}
        last_at = row.get("created_at")
        for m in await self.db.load_messages(sid):
            role, mtype = _value(m.get("role")), m.get("type")
            last_at = m.get("created_at") or last_at
            paths = profile.history_written_paths(m) if profile is not None else []
            if mtype == "tool_use" and paths and m.get("tool_use_id"):
                written[m["tool_use_id"]] = paths
            elif mtype == "tool_result":
                owed = written.pop(m.get("tool_use_id") or "", None)
                if owed and not m.get("is_error"):
                    item["files_touched"] = add_files(item["files_touched"], owed)
            elif paths:
                item["files_touched"] = add_files(item["files_touched"], paths)
            elif role == "user" and mtype == "text":
                item["turns"] += 1
                item["last_prompt"] = head(m.get("content"))
            elif role == "assistant" and mtype == "text":
                item["summary"] = tail(m.get("content"))
            elif mtype == "error" and m.get("content") not in NOT_A_FAILURE:
                item["errors"] += 1
        item["last_activity_at"] = last_at or item["created_at"]
        item["bg_running"] = await self.db.count_running_bg_tasks(sid)
        if row.get("archived"):
            item["archived_at"] = item["last_activity_at"]
        item["state"] = derive_state(item)
        item["updated_at"] = now_iso()
        event = self._event(
            item, item["updated_at"], "backfilled",
            "Recorded from the transcript when the Ledger began; earlier events are not replayed.",
        )
        return item, event


ledger_manager = LedgerManager()
