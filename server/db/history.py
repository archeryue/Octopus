"""A session's history, kept in its owner's runtime (runtime-providers.md §14).

The site database keeps what the site needs — sessions, agents, the ledger,
indexes it can rebuild — and no longer the transcripts themselves: every
message row is appended to and read from the session owner's runtime
(`get_runtime().history_*`), which under `LocalRuntime` is one SQLite file per
account. The methods keep the names and shapes the rest of the server has
always called, so no caller changed.

**The shared `messages` table is the legacy store, and it is kept.** On the
first start of this build every row it holds is copied into its owner's
runtime, session by session (`migrate_history`); the table itself is left as
it was. That is the rollback path: the previous build reads `messages` and
finds every conversation as of the upgrade. `octopus history rollback` adds
what this build wrote since, so a planned rollback loses nothing; an
unplanned one (the deploy pipeline swapping images back) loses only what the
newer build wrote, and nothing the older one writes in the meantime — on the
next upgrade those rows are migrated too, renumbered after what this build
had already written.

A passive process (deploy-pipeline.md §7.2) never migrates: it serves a copy,
and a copy that has never been migrated is read from `messages`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from ..auto_answer import is_auto_answer
from ..config import settings
from ..runtime import HistoryRow, TenantId, get_runtime
from .base import DatabaseBase

logger = logging.getLogger(__name__)

_LEGACY_COLUMNS = (
    "seq, role, type, content, tool_name, tool_input, tool_use_id, is_error, "
    "session_id_ref, cost, attachments, git_head, git_status_clean, created_at"
)

#: Rows per round trip when moving a session's history.
_BATCH = 500

_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_migrated (
    session_id TEXT PRIMARY KEY,
    -- The highest `messages.id` of this session already in its runtime.
    through_id INTEGER NOT NULL,
    -- Set while a session's rows are being appended: the first seq written.
    -- A start that finds it set deletes from there and appends again, so a
    -- crash part-way through a session can never leave its rows twice.
    pending_from_seq INTEGER
);
CREATE TABLE IF NOT EXISTS history_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _row_from_legacy(r: Sequence[Any]) -> HistoryRow:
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


def _legacy_params(session_id: str, row: HistoryRow) -> tuple[Any, ...]:
    return (
        session_id,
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


def _as_message(row: HistoryRow) -> dict[str, Any]:
    """The dict `load_messages` has always returned. `session_id` is the row's
    `session_id_ref` — the CLI session a `result` row names — as it always was."""
    return {
        "seq": row.seq,
        "role": row.role,
        "type": row.type,
        "content": row.content,
        "tool_name": row.tool_name,
        "tool_input": row.tool_input,
        "tool_use_id": row.tool_use_id,
        "is_error": row.is_error,
        "session_id": row.session_id_ref,
        "cost": row.cost,
        "attachments": list(row.attachments),
        "git_head": row.git_head,
        "git_status_clean": row.git_status_clean,
        "created_at": row.created_at,
        "octo": _octo_call(row),
        "auto": True if is_auto_answer(row.type, row.content) else None,
    }


def _octo_call(row: HistoryRow) -> dict[str, Any] | None:
    """The `octox` command a stored tool call ran, read by the harness that
    knows shell calls (octo-cli.md §8.4). Imported here, not at the top: the
    harness package reaches back into the database layer."""
    if row.type != "tool_use":
        return None
    from ..harness import octo_call

    return octo_call.of_message(row.tool_name, row.tool_input)


def _ends_a_turn(row: HistoryRow) -> bool:
    return row.role == "system" and row.type in ("result", "error")


class HistoryMixin(DatabaseBase):
    # ------------------------------------------------------------ owners

    async def _owner(self, session_id: str) -> TenantId:
        """Whose runtime holds this session's history: the session's owner.
        Cached — ownership changes only through `move_history`, which updates
        the cache itself."""
        if session_id in self._owners:
            return self._owners[session_id]
        await self._ensure_connected()
        cursor = await self.conn.execute("SELECT user_id FROM sessions WHERE id = ?", (session_id,))
        row = await cursor.fetchone()
        if row is None:
            # No session row (yet): the install's. Not cached, so a row
            # written later is found.
            return None
        self._owners[session_id] = row[0]
        return row[0]

    async def session_owner(self, session_id: str) -> TenantId:
        """The account a session belongs to — whose runtime holds its files
        and history. None for the pre-accounts install, or no such session."""
        return await self._owner(session_id)

    async def _history_tenants(self) -> list[TenantId]:
        await self._ensure_connected()
        cursor = await self.conn.execute("SELECT DISTINCT user_id FROM sessions")
        return [r[0] for r in await cursor.fetchall()]

    # ----------------------------------------------------- the operations

    async def append_message(
        self,
        session_id: str,
        seq: int,
        role: str,
        type: str,
        content: Any = None,
        tool_name: str | None = None,
        tool_input: dict[str, Any] | None = None,
        tool_use_id: str | None = None,
        is_error: bool | None = None,
        session_id_ref: str | None = None,
        cost: float | None = None,
        attachments: list[dict[str, Any]] | None = None,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
        created_at: str | None = None,
    ) -> None:
        await self._ensure_connected()
        row = HistoryRow(
            seq=seq,
            role=role,
            type=type,
            content=content,
            tool_name=tool_name,
            tool_input=tool_input,
            tool_use_id=tool_use_id,
            is_error=is_error,
            session_id_ref=session_id_ref,
            cost=cost,
            attachments=list(attachments or []),
            git_head=git_head,
            git_status_clean=git_status_clean,
            created_at=created_at or datetime.now(UTC).isoformat(),
        )
        await get_runtime().history_append(await self._owner(session_id), session_id, [row])

    async def load_messages(
        self,
        session_id: str,
        limit: int = 0,
        offset: int = 0,
        *,
        max_seq: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        """Messages for a session, oldest first.

        `max_seq` bounds the range in the store rather than in Python (a
        prefix of the largest session here is a handful of its 4,600 rows —
        polish-2026-09.md §4 B3). `newest_first` is for windowing: the store
        takes the most recent `limit` and the list still comes back oldest
        first, so no caller cares which direction it was fetched in."""
        await self._ensure_connected()
        if self._history_legacy:
            return [_as_message(r) for r in await self._legacy_read(
                session_id, limit=limit, offset=offset, max_seq=max_seq, newest_first=newest_first
            )]
        rows = await get_runtime().history_read(
            await self._owner(session_id),
            session_id,
            max_seq=max_seq,
            limit=limit,
            offset=offset,
            newest_first=newest_first,
        )
        return [_as_message(r) for r in rows]

    async def count_messages(self, session_id: str) -> int:
        await self._ensure_connected()
        if self._history_legacy:
            return await self._count("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,))
        return await get_runtime().history_count(await self._owner(session_id), session_id)

    async def load_unfinished_turns(self) -> list[tuple[str, int]]:
        """(session id, last seq) for every session whose newest message does
        not end a turn. A turn always ends with a system `result` or `error`
        row, so anything else last means the process stopped mid-turn
        (deploy-pipeline.md §7.4)."""
        out: list[tuple[str, int]] = []
        for tenant in await self._history_tenants():
            for session_id, row in (await get_runtime().history_last(tenant)).items():
                if not _ends_a_turn(row):
                    out.append((session_id, row.seq))
        return sorted(out)

    async def newest_message_at(self) -> str | None:
        """When the newest message was written — what "data as of" means for a
        passive copy (deploy-pipeline.md §6)."""
        if self._history_legacy:
            cursor = await self.conn.execute("SELECT MAX(created_at) FROM messages")
            row = await cursor.fetchone()
            return row[0] if row else None
        newest: str | None = None
        for tenant in await self._history_tenants():
            for last in (await get_runtime().history_last(tenant)).values():
                if last.created_at and (newest is None or last.created_at > newest):
                    newest = last.created_at
        return newest

    async def copy_history(self, src: str, dst: str, *, max_seq: int) -> int:
        """The rows of `src` with `seq <= max_seq`, verbatim, into `dst` — a
        fork's prefix of its parent. Both sessions have one owner (a fork is
        its parent's owner's)."""
        owner = await self._owner(src)
        return await get_runtime().history_copy(owner, src, dst, max_seq=max_seq)

    async def delete_history(self, session_id: str) -> None:
        owner = await self._owner(session_id)
        await get_runtime().history_delete(owner, session_id)
        await self.conn.execute("DELETE FROM history_migrated WHERE session_id = ?", (session_id,))
        await self.conn.commit()

    async def move_history(self, session_ids: Sequence[str], dst: TenantId) -> None:
        """Hand these sessions' history to another tenant — the first account
        adopting the install's conversations (multi-tenancy.md §9). Copied into
        `dst` first and deleted from the source only after, so a failure part-way
        leaves every conversation readable where its row says it is."""
        rt = get_runtime()
        sources: dict[str, TenantId] = {}
        for sid in session_ids:
            src = sources[sid] = await self._owner(sid)
            if src == dst:
                continue
            rows = await rt.history_read(src, sid)
            await rt.history_delete(dst, sid)
            for i in range(0, len(rows), _BATCH):
                await rt.history_append(dst, sid, rows[i : i + _BATCH])
            await rt.history_flush(dst)
            if await rt.history_count(dst, sid) != len(rows):
                raise RuntimeError(f"history of {sid} did not arrive whole in its new runtime")
        for sid, src in sources.items():
            if src != dst:
                await rt.history_delete(src, sid)
            self._owners[sid] = dst

    def forget_owners(self) -> None:
        """Drop the owner cache — after the sessions table's owners change
        wholesale (adoption)."""
        self._owners.clear()

    async def image_attachment_rows(self) -> list[tuple[str, int, list[dict[str, Any]]]]:
        """`(session id, seq, attachments)` for every message carrying an image
        attachment — what the one-time dimensions backfill walks."""
        out = []
        await self._ensure_connected()
        cursor = await self.conn.execute("SELECT id, user_id FROM sessions")
        for session_id, owner in await cursor.fetchall():
            for row in await get_runtime().history_read(owner, session_id):
                if any(str(a.get("mime_type", "")).startswith("image/") for a in row.attachments):
                    out.append((session_id, row.seq, [dict(a) for a in row.attachments]))
        return out

    async def set_message_attachments(
        self, session_id: str, seq: int, attachments: list[dict[str, Any]]
    ) -> None:
        await get_runtime().history_set_attachments(
            await self._owner(session_id), session_id, seq, attachments
        )

    # ------------------------------------------------------- one-off state

    async def history_state(self, key: str) -> str | None:
        cursor = await self.conn.execute("SELECT value FROM history_state WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return row[0] if row else None

    async def set_history_state(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO history_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()

    # --------------------------------------------------------- the legacy table

    async def _legacy_read(
        self,
        session_id: str,
        *,
        limit: int = 0,
        offset: int = 0,
        max_seq: int | None = None,
        newest_first: bool = False,
    ) -> list[HistoryRow]:
        query = f"SELECT {_LEGACY_COLUMNS} FROM messages WHERE session_id = ?"
        params: list[Any] = [session_id]
        if max_seq is not None:
            query += " AND seq <= ?"
            params.append(max_seq)
        query += " ORDER BY seq DESC, id DESC" if newest_first else " ORDER BY seq, id"
        if limit > 0:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        cursor = await self.conn.execute(query, params)
        rows = [_row_from_legacy(r) for r in await cursor.fetchall()]
        if newest_first:
            rows.reverse()
        return rows

    async def _prepare_history(self) -> None:
        """At startup: the bookkeeping tables, then either the migration (an
        active process) or the choice of where a passive one reads from."""
        await self.conn.executescript(_HISTORY_SCHEMA)
        await self.conn.commit()
        if settings.passive:
            self._history_legacy = await self.history_state("migrated_at") is None and bool(
                await self._count("SELECT COUNT(*) FROM messages")
            )
            if self._history_legacy:
                logger.warning(
                    "passive: this copy's history has not been migrated to the runtime; "
                    "reading the legacy messages table"
                )
            return
        await self.migrate_history()

    async def migrate_history(self) -> dict[str, int]:
        """Copy every legacy row not yet in its owner's runtime there. Returns
        rows moved per session. Idempotent and crash-safe (`pending_from_seq`)."""
        rt = get_runtime()
        cursor = await self.conn.execute(
            "SELECT m.session_id, MAX(m.id), COALESCE(h.through_id, 0), h.pending_from_seq "
            "FROM messages m LEFT JOIN history_migrated h ON h.session_id = m.session_id "
            "GROUP BY m.session_id HAVING MAX(m.id) > COALESCE(h.through_id, 0) "
            "   OR h.pending_from_seq IS NOT NULL"
        )
        todo = await cursor.fetchall()
        moved: dict[str, int] = {}
        for session_id, top_id, through_id, pending in todo:
            owner = await self._owner(session_id)
            if pending is not None:
                await rt.history_delete(owner, session_id, from_seq=pending)
            cursor = await self.conn.execute(
                f"SELECT {_LEGACY_COLUMNS} FROM messages "
                "WHERE session_id = ? AND id > ? AND id <= ? ORDER BY seq, id",
                (session_id, through_id, top_id),
            )
            rows = [_row_from_legacy(r) for r in await cursor.fetchall()]
            if not rows:
                await self._mark_migrated(session_id, top_id)
                continue
            existing = await rt.history_read(owner, session_id, limit=1, newest_first=True)
            after = existing[0].seq if existing else None
            if through_id == 0:
                # First time for this session: what it has in the runtime is
                # only ever an earlier attempt at this, so it goes.
                start = 0
                await self._mark_pending(session_id, through_id, start)
                await rt.history_delete(owner, session_id)
            elif after is not None and rows[0].seq <= after:
                # Rows an older build wrote after this one had migrated the
                # session (a rollback): they follow what this build wrote.
                start = after + 1
                rows = [
                    HistoryRow(**{**r.__dict__, "seq": start + i}) for i, r in enumerate(rows)
                ]
                await self._mark_pending(session_id, through_id, start)
            else:
                start = rows[0].seq
                await self._mark_pending(session_id, through_id, start)
            for i in range(0, len(rows), _BATCH):
                await rt.history_append(owner, session_id, rows[i : i + _BATCH])
            await rt.history_flush(owner)
            await self._mark_migrated(session_id, top_id)
            moved[session_id] = len(rows)
        if moved:
            logger.info(
                "history: moved %d rows of %d sessions into their runtimes",
                sum(moved.values()), len(moved),
            )
        if await self.history_state("migrated_at") is None:
            await self.set_history_state("migrated_at", datetime.now(UTC).isoformat())
        return moved

    async def _mark_pending(self, session_id: str, through_id: int, from_seq: int) -> None:
        await self.conn.execute(
            "INSERT INTO history_migrated (session_id, through_id, pending_from_seq) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET pending_from_seq = excluded.pending_from_seq",
            (session_id, through_id, from_seq),
        )
        await self.conn.commit()

    async def _mark_migrated(self, session_id: str, through_id: int) -> None:
        await self.conn.execute(
            "INSERT INTO history_migrated (session_id, through_id, pending_from_seq) VALUES (?, ?, NULL) "
            "ON CONFLICT(session_id) DO UPDATE SET through_id = excluded.through_id, "
            "pending_from_seq = NULL",
            (session_id, through_id),
        )
        await self.conn.commit()

    async def rollback_history(self) -> dict[str, int]:
        """Before running an older build: put what this build wrote back into
        `messages`, so the older one finds every conversation. The rows go in
        after the session's legacy rows, and are recorded as already migrated,
        so the next upgrade does not move them a second time."""
        rt = get_runtime()
        added: dict[str, int] = {}
        cursor = await self.conn.execute("SELECT id, user_id FROM sessions")
        for session_id, owner in await cursor.fetchall():
            legacy_top = await self.conn.execute(
                "SELECT MAX(seq) FROM messages WHERE session_id = ?", (session_id,)
            )
            top_row = await legacy_top.fetchone()
            top = top_row[0] if top_row else None
            rows = [
                r for r in await rt.history_read(owner, session_id)
                if top is None or r.seq > top
            ]
            if not rows:
                continue
            await self.conn.executemany(
                f"INSERT INTO messages (session_id, {_LEGACY_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [_legacy_params(session_id, r) for r in rows],
            )
            id_cursor = await self.conn.execute(
                "SELECT MAX(id) FROM messages WHERE session_id = ?", (session_id,)
            )
            new_top_row = await id_cursor.fetchone()
            new_top = new_top_row[0] if new_top_row else 0
            await self.conn.execute(
                "INSERT INTO history_migrated (session_id, through_id, pending_from_seq) "
                "VALUES (?, ?, NULL) ON CONFLICT(session_id) DO UPDATE SET "
                "through_id = excluded.through_id, pending_from_seq = NULL",
                (session_id, new_top),
            )
            await self.conn.commit()
            added[session_id] = len(rows)
        return added

    async def drop_legacy_history(self) -> int:
        """Delete the legacy rows already in their runtimes — once the operator
        no longer wants a rollback to the build before runtime history. After
        this, a rollback needs `rollback_history` first, which then writes every
        row back."""
        cursor = await self.conn.execute(
            "DELETE FROM messages WHERE id <= COALESCE("
            "  (SELECT through_id FROM history_migrated h "
            "   WHERE h.session_id = messages.session_id AND h.pending_from_seq IS NULL), 0)"
        )
        await self.conn.commit()
        return cursor.rowcount or 0
