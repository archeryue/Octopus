"""LocalRuntime's session history (runtime-providers.md §14): one SQLite file
per tenant.

The rows are the ones the shared `messages` table held, column for column, so
nothing about what a transcript is changes — only whose file it is in. One
file per account is also the single box's first physical isolation between
accounts: deleting an account's directory deletes its conversations, and no
query can reach across two files by forgetting a `WHERE user_id`.

Commits are batched exactly as the shared table's were (polish-2026-09.md §4
B4): an append marks the file dirty and commits once 32 rows or half a second
have piled up, and every read commits first, so a reader always sees what was
appended before it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

from .base import HistoryRow, TenantId

logger = logging.getLogger(__name__)

T = TypeVar("T")

FLUSH_AFTER_SECONDS = 0.5
FLUSH_EVERY_APPENDS = 32

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    type TEXT NOT NULL,
    content TEXT,
    tool_name TEXT,
    tool_input TEXT,
    tool_use_id TEXT,
    is_error INTEGER,
    session_id_ref TEXT,
    cost REAL,
    attachments TEXT,
    created_at TEXT,
    git_head TEXT,
    git_status_clean INTEGER
);
CREATE INDEX IF NOT EXISTS idx_history_session ON history(session_id, seq);
"""

_COLUMNS = (
    "seq, role, type, content, tool_name, tool_input, tool_use_id, is_error, "
    "session_id_ref, cost, attachments, git_head, git_status_clean, created_at"
)


def _encode(row: HistoryRow) -> tuple[Any, ...]:
    return (
        row.seq,
        row.role,
        row.type,
        json.dumps(row.content) if row.content is not None else None,
        row.tool_name,
        json.dumps(row.tool_input) if row.tool_input is not None else None,
        row.tool_use_id,
        int(row.is_error) if row.is_error is not None else None,
        row.session_id_ref,
        row.cost,
        json.dumps(row.attachments) if row.attachments else None,
        row.git_head,
        int(row.git_status_clean) if row.git_status_clean is not None else None,
        row.created_at,
    )


def _decode(r: Sequence[Any]) -> HistoryRow:
    return HistoryRow(
        seq=r[0],
        role=r[1],
        type=r[2],
        content=json.loads(r[3]) if r[3] is not None else None,
        tool_name=r[4],
        tool_input=json.loads(r[5]) if r[5] is not None else None,
        tool_use_id=r[6],
        is_error=bool(r[7]) if r[7] is not None else None,
        session_id_ref=r[8],
        cost=r[9],
        attachments=json.loads(r[10]) if r[10] is not None else [],
        git_head=r[11],
        git_status_clean=bool(r[12]) if r[12] is not None else None,
        created_at=r[13],
    )


class _TenantFile:
    """One tenant's history file and its pending batch.

    Plain `sqlite3` on a worker thread rather than aiosqlite: an aiosqlite
    connection owns a thread bound to the loop that opened it, and the runtime
    outlives any one loop (a test suite runs hundreds). A `sqlite3` connection
    is an object any thread may use under `lock`, and can be closed from
    anywhere."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level="DEFERRED")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()
        self.dirty = False
        self.pending = 0
        self.last_flush = time.monotonic()
        self.lock = threading.Lock()

    def flush_locked(self) -> None:
        if self.dirty:
            self.conn.commit()
            self.dirty = False
            self.pending = 0
            self.last_flush = time.monotonic()

    def maybe_flush_locked(self) -> None:
        if self.dirty and (
            self.pending >= FLUSH_EVERY_APPENDS
            or time.monotonic() - self.last_flush >= FLUSH_AFTER_SECONDS
        ):
            self.flush_locked()

    def run(self, fn: Callable[[sqlite3.Connection], T], *, write: bool = False) -> T:
        """`fn(conn)` under the lock. A read commits the pending batch first,
        so it sees every append made before it; a write commits at once."""
        with self.lock:
            self.flush_locked()
            result = fn(self.conn)
            if write:
                self.conn.commit()
            return result

    def close(self) -> None:
        with self.lock:
            try:
                self.flush_locked()
            finally:
                self.conn.close()


class LocalHistory:
    """Every tenant's history file on this box, opened on first use."""

    def __init__(self, path_for: Callable[[TenantId], Path]) -> None:
        self._path_for = path_for
        self._files: dict[str, _TenantFile] = {}
        self._guard = threading.Lock()

    def _file_sync(self, tenant: TenantId) -> _TenantFile:
        path = self._path_for(tenant)
        key = str(path)
        with self._guard:
            f = self._files.get(key)
            if f is None:
                f = self._files[key] = _TenantFile(path)
            return f

    async def _call(
        self, tenant: TenantId, fn: Callable[[sqlite3.Connection], T], *, write: bool = False
    ) -> T:
        def work() -> T:
            return self._file_sync(tenant).run(fn, write=write)

        return await asyncio.to_thread(work)

    async def append(self, tenant: TenantId, session_id: str, rows: Sequence[HistoryRow]) -> None:
        if not rows:
            return
        params = [(session_id, *_encode(r)) for r in rows]

        def work() -> None:
            f = self._file_sync(tenant)
            with f.lock:
                f.conn.executemany(
                    f"INSERT INTO history (session_id, {_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    params,
                )
                f.dirty = True
                f.pending += len(params)
                f.maybe_flush_locked()

        await asyncio.to_thread(work)

    async def read(
        self,
        tenant: TenantId,
        session_id: str,
        *,
        max_seq: int | None = None,
        limit: int = 0,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[HistoryRow]:
        query = f"SELECT {_COLUMNS} FROM history WHERE session_id = ?"
        params: list[Any] = [session_id]
        if max_seq is not None:
            query += " AND seq <= ?"
            params.append(max_seq)
        # `id` breaks a tie between two rows of one seq the way the shared
        # table's rowid order did: in the order they were written.
        query += " ORDER BY seq DESC, id DESC" if newest_first else " ORDER BY seq, id"
        if limit > 0:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        raw = await self._call(tenant, lambda c: c.execute(query, params).fetchall())
        rows = [_decode(r) for r in raw]
        if newest_first:
            rows.reverse()
        return rows

    async def count(self, tenant: TenantId, session_id: str) -> int:
        row = await self._call(
            tenant,
            lambda c: c.execute(
                "SELECT COUNT(*) FROM history WHERE session_id = ?", (session_id,)
            ).fetchone(),
        )
        return int(row[0]) if row else 0

    async def last(self, tenant: TenantId) -> dict[str, HistoryRow]:
        cols = ", ".join("h." + c.strip() for c in _COLUMNS.split(","))
        query = (
            "WITH top AS (SELECT session_id, MAX(seq) AS seq FROM history GROUP BY session_id), "
            "     pick AS (SELECT h.session_id, MAX(h.id) AS id FROM history h "
            "              JOIN top ON top.session_id = h.session_id AND top.seq = h.seq "
            "              GROUP BY h.session_id) "
            f"SELECT h.session_id, {cols} FROM history h JOIN pick ON pick.id = h.id"
        )
        raw = await self._call(tenant, lambda c: c.execute(query).fetchall())
        return {r[0]: _decode(r[1:]) for r in raw}

    async def copy(self, tenant: TenantId, src: str, dst: str, *, max_seq: int) -> int:
        query = (
            f"INSERT INTO history (session_id, {_COLUMNS}) "
            f"SELECT ?, {_COLUMNS} FROM history WHERE session_id = ? AND seq <= ? ORDER BY seq, id"
        )
        return await self._call(
            tenant, lambda c: c.execute(query, (dst, src, max_seq)).rowcount or 0, write=True
        )

    async def set_attachments(
        self, tenant: TenantId, session_id: str, seq: int, attachments: list[dict[str, Any]]
    ) -> None:
        value = json.dumps(attachments) if attachments else None
        await self._call(
            tenant,
            lambda c: c.execute(
                "UPDATE history SET attachments = ? WHERE session_id = ? AND seq = ?",
                (value, session_id, seq),
            ),
            write=True,
        )

    async def delete(
        self, tenant: TenantId, session_id: str, *, from_seq: int | None = None
    ) -> None:
        """Every row of the session, or — with `from_seq` — the rows from that
        seq on."""
        if from_seq is None:
            query, params = "DELETE FROM history WHERE session_id = ?", (session_id,)
        else:
            query = "DELETE FROM history WHERE session_id = ? AND seq >= ?"
            params = (session_id, from_seq)  # type: ignore[assignment]
        await self._call(tenant, lambda c: c.execute(query, params), write=True)

    async def sessions(self, tenant: TenantId) -> list[str]:
        raw = await self._call(
            tenant,
            lambda c: c.execute(
                "SELECT DISTINCT session_id FROM history ORDER BY session_id"
            ).fetchall(),
        )
        return [r[0] for r in raw]

    async def flush(self, tenant: TenantId) -> None:
        f = self._files.get(str(self._path_for(tenant)))
        if f is not None:
            await asyncio.to_thread(lambda: f.run(lambda c: None))

    def close_sync(self) -> None:
        """Commit every pending batch and close every file. Synchronous, so a
        test harness can call it between tests whatever loop is running."""
        with self._guard:
            files, self._files = list(self._files.values()), {}
        for f in files:
            try:
                f.close()
            except Exception:
                logger.exception("closing a history file failed")

    async def close(self) -> None:
        await asyncio.to_thread(self.close_sync)
