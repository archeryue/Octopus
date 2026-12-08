"""The Ledger: one item per session, and its timeline
(docs/plans/ledger-and-agentboard.md §3).

Only `LedgerManager` writes here, from its one writer task, so a write is a
whole folded row rather than a read-modify-write that two writers could race.
Reads are what `/api/v1/ledger` serves.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from .base import DatabaseBase

_ITEM_COLS = (
    "session_id, user_id, agent_id, origin, parent_session_id, title, state, "
    "summary, last_prompt, files_touched, turns, errors, bg_running, "
    "questions_pending, turn_running, created_at, last_activity_at, "
    "archived_at, updated_at"
)
_ITEM_FIELDS = tuple(_ITEM_COLS.split(", "))
_EVENT_COLS = "id, session_id, user_id, agent_id, at, kind, text, ref"


def _item(row: Any) -> dict[str, Any]:
    item = dict(zip(_ITEM_FIELDS, row, strict=True))
    try:
        files = json.loads(item["files_touched"] or "[]")
    except (json.JSONDecodeError, TypeError):
        files = []
    item["files_touched"] = files if isinstance(files, list) else []
    return item


def _event(row: Any) -> dict[str, Any]:
    return dict(zip(_EVENT_COLS.split(", "), row, strict=True))


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class LedgerMixin(DatabaseBase):
    # -- the writer's side ---------------------------------------------------

    async def load_ledger_items(self, session_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The items of these sessions that exist, by session id."""
        await self._ensure_connected()
        ids = list(dict.fromkeys(session_ids))
        out: dict[str, dict[str, Any]] = {}
        # SQLite's bound-parameter limit is 32766 on current builds; a batch is
        # far smaller, but chunk so a backlog after a stall cannot trip it.
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ", ".join("?" for _ in chunk)
            cursor = await self.conn.execute(
                f"SELECT {_ITEM_COLS} FROM ledger_items WHERE session_id IN ({marks})",  # noqa: S608
                chunk,
            )
            for row in await cursor.fetchall():
                item = _item(row)
                out[item["session_id"]] = item
        return out

    async def write_ledger(
        self, items: list[dict[str, Any]], events: list[dict[str, Any]]
    ) -> None:
        """Upsert whole items, then append events, in one commit.

        An item whose session no longer exists is skipped (`WHERE EXISTS`),
        not an error: a session deleted between a frame and its write takes
        its item with it, which is the cascade's job anyway. Likewise an event
        whose item did not land.
        """
        await self._ensure_connected()
        if items:
            cols = ", ".join(_ITEM_FIELDS)
            marks = ", ".join("?" for _ in _ITEM_FIELDS)
            updates = ", ".join(
                f"{c} = excluded.{c}" for c in _ITEM_FIELDS if c != "session_id"
            )
            await self.conn.executemany(
                f"INSERT INTO ledger_items ({cols}) SELECT {marks} "  # noqa: S608
                "WHERE EXISTS (SELECT 1 FROM sessions WHERE id = ?) "
                f"ON CONFLICT(session_id) DO UPDATE SET {updates}",
                [
                    (
                        *(
                            json.dumps(it[c]) if c == "files_touched" else it[c]
                            for c in _ITEM_FIELDS
                        ),
                        it["session_id"],
                    )
                    for it in items
                ],
            )
        if events:
            await self.conn.executemany(
                "INSERT INTO ledger_events (session_id, user_id, agent_id, at, kind, text, ref) "
                "SELECT ?, ?, ?, ?, ?, ?, ? "
                "WHERE EXISTS (SELECT 1 FROM ledger_items WHERE session_id = ?)",
                [
                    (
                        e["session_id"], e.get("user_id"), e.get("agent_id"), e["at"],
                        e["kind"], e.get("text") or "", e.get("ref"), e["session_id"],
                    )
                    for e in events
                ],
            )
        await self.conn.commit()

    async def session_ids_without_ledger_item(self) -> list[str]:
        """Sessions that have no item yet — the backfill's work list. Oldest
        first, so the work goes in the order the sessions happened."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id FROM sessions s WHERE NOT EXISTS "
            "(SELECT 1 FROM ledger_items li WHERE li.session_id = s.id) "
            "ORDER BY s.created_at, s.id"
        )
        return [r[0] for r in await cursor.fetchall()]

    async def count_running_bg_tasks(self, session_id: str) -> int:
        return await self._count(
            "SELECT COUNT(*) FROM bg_tasks WHERE session_id = ? AND status IN ('pending', 'running')",
            (session_id,),
        )

    async def reset_ledger_live_state(self, now: str) -> int:
        """After a restart nothing is mid-turn and no question is waiting —
        both lived in the process that ended — and a bg task is running only
        if its row says so. Re-derive the state from that. Returns how many
        items changed."""
        await self._ensure_connected()
        running = (
            "(SELECT COUNT(*) FROM bg_tasks b WHERE b.session_id = "
            "ledger_items.session_id AND b.status IN ('pending', 'running'))"
        )
        # One statement: SET reads the row's old values, so the state is
        # computed from the bg count directly rather than from `bg_running`.
        cursor = await self.conn.execute(
            f"UPDATE ledger_items SET turn_running = 0, questions_pending = 0, "  # noqa: S608
            f"bg_running = {running}, "
            "state = CASE WHEN archived_at IS NOT NULL THEN 'archived' "
            f" WHEN {running} > 0 THEN 'working' ELSE 'idle' END, "
            "updated_at = ? "
            "WHERE state IN ('working', 'needs_you') OR turn_running != 0 "
            f"OR questions_pending != 0 OR bg_running != {running}",
            (now,),
        )
        changed = cursor.rowcount
        await self.conn.commit()
        return changed

    # -- the readers' side ---------------------------------------------------

    async def get_ledger_item(self, session_id: str) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_ITEM_COLS} FROM ledger_items WHERE session_id = ?",  # noqa: S608
            (session_id,),
        )
        row = await cursor.fetchone()
        return _item(row) if row else None

    async def list_ledger_items(
        self,
        *,
        user_id: str | None,
        scoped: bool,
        agent_ids: set[str] | None = None,
        include_agentless: bool = True,
        states: list[str] | None = None,
        origins: list[str] | None = None,
        q: str | None = None,
        active_since: str | None = None,
        changed_since: str | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Items, most recently active first, after the keyset `after`
        (`(last_activity_at, session_id)` of the last row handed out).

        `scoped` says whether `user_id` names the owner (an account's caller,
        or the install's NULL once nothing else is possible) or nothing was
        asked for; `agent_ids` is the set of agents the caller may read, None
        for all of them."""
        await self._ensure_connected()
        clauses: list[str] = []
        params: list[Any] = []
        if scoped:
            clauses.append("user_id IS ?")
            params.append(user_id)
        if agent_ids is not None:
            parts = []
            if agent_ids:
                parts.append(f"agent_id IN ({', '.join('?' for _ in agent_ids)})")
                params.extend(sorted(agent_ids))
            if include_agentless:
                parts.append("agent_id IS NULL")
            clauses.append("(" + " OR ".join(parts) + ")" if parts else "0")
        if states:
            clauses.append(f"state IN ({', '.join('?' for _ in states)})")
            params.extend(states)
        if origins:
            clauses.append(f"origin IN ({', '.join('?' for _ in origins)})")
            params.extend(origins)
        if q:
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' "
                "OR last_prompt LIKE ? ESCAPE '\\')"
            )
            params.extend([_like(q)] * 3)
        if active_since is not None:
            clauses.append("last_activity_at >= ?")
            params.append(active_since)
        if changed_since is not None:
            clauses.append("updated_at > ?")
            params.append(changed_since)
        if after is not None:
            clauses.append("(last_activity_at, session_id) < (?, ?)")
            params.extend(after)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cursor = await self.conn.execute(
            f"SELECT {_ITEM_COLS} FROM ledger_items{where} "  # noqa: S608
            "ORDER BY last_activity_at DESC, session_id DESC LIMIT ?",
            (*params, limit),
        )
        return [_item(r) for r in await cursor.fetchall()]

    async def list_ledger_events(
        self, session_id: str, *, before: int | None, limit: int
    ) -> list[dict[str, Any]]:
        """An item's timeline, newest first, older than event id `before`."""
        await self._ensure_connected()
        query = f"SELECT {_EVENT_COLS} FROM ledger_events WHERE session_id = ?"  # noqa: S608
        params: list[Any] = [session_id]
        if before is not None:
            query += " AND id < ?"
            params.append(before)
        cursor = await self.conn.execute(
            query + " ORDER BY id DESC LIMIT ?", (*params, limit)
        )
        return [_event(r) for r in await cursor.fetchall()]
