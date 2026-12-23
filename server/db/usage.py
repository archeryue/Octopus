"""Usage records (docs/plans/usage.md §3).

Written by `server/usage/recorder.py` (live turns) and `server/usage/backfill.py`
(history); read by `/api/v1/usage`. Reads aggregate in SQL to the hour and
leave the person's calendar (their time zone, their week's start) to the
caller, so the database never needs to know either.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import Any

from .base import DatabaseBase

_INSERT_COLS = (
    "user_id", "session_id", "agent_id", "credential_id", "backend", "model", "at",
    "input_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
    "cache_read_tokens", "output_tokens", "reasoning_tokens",
    "cost_usd", "cost_basis", "source", "source_key", "engine_session",
    "placement", "cumulative",
)

# What a row is when a writer leaves a column out — never NULL into a NOT NULL
# column, which `INSERT OR IGNORE` would drop without a word.
_DEFAULTS: dict[str, Any] = {
    "input_tokens": 0, "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 0,
    "cache_read_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
    "cost_basis": "unpriced", "placement": "session",
}

_SUMS = (
    "COUNT(*), SUM(input_tokens), SUM(cache_write_5m_tokens), SUM(cache_write_1h_tokens), "
    "SUM(cache_read_tokens), SUM(output_tokens), SUM(reasoning_tokens), "
    "SUM(COALESCE(cost_usd, 0)), SUM(cost_usd IS NULL)"
)
_SUM_FIELDS = (
    "records", "input_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
    "cache_read_tokens", "output_tokens", "reasoning_tokens", "cost_usd", "unpriced_records",
)

# The groupings a read may ask for, each a column (or expression) of the table.
GROUP_COLUMNS: dict[str, str] = {
    "backend": "backend",
    # A record with no Agent is grouped by why it has none: `~outside`
    # (Octopus ran nothing there) or `~unplaced` (usage.md §6.3).
    "agent": "COALESCE(agent_id, '~' || placement)",
    "model": "COALESCE(model, '')",
    "session": "session_id",
}


def _sums(row: Sequence[Any]) -> dict[str, Any]:
    out = dict(zip(_SUM_FIELDS, row, strict=True))
    for k in _SUM_FIELDS:
        out[k] = out[k] or 0
    out["cost_usd"] = float(out["cost_usd"])
    return out


class UsageMixin(DatabaseBase):
    async def insert_usage(self, rows: Iterable[dict[str, Any]]) -> int:
        """Add `rows`, skipping any whose `(source, source_key)` is already
        here. Returns how many were added."""
        await self._ensure_connected()
        values = []
        for r in rows:
            row = {**_DEFAULTS, **{k: v for k, v in r.items() if v is not None}}
            if row.get("cumulative") is not None:
                row["cumulative"] = json.dumps(row["cumulative"])
            values.append(tuple(row.get(k) for k in _INSERT_COLS))
        if not values:
            return 0
        before = self.conn.total_changes
        await self.conn.executemany(
            f"INSERT OR IGNORE INTO usage_records ({', '.join(_INSERT_COLS)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in _INSERT_COLS)})",
            values,
        )
        await self.conn.commit()
        return self.conn.total_changes - before

    async def last_usage_cumulative(
        self, backend: str, engine_session: str
    ) -> dict[str, Any] | None:
        """The running totals the latest `turn` row of this engine session
        stored, or None when it has none."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT cumulative FROM usage_records WHERE backend = ? AND engine_session = ? "
            "AND source = 'turn' AND cumulative IS NOT NULL ORDER BY id DESC LIMIT 1",
            (backend, engine_session),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0])
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _owner_clause(self, user_id: str | None) -> tuple[str, list[Any]]:
        if user_id is None:
            return "user_id IS NULL", []
        return "user_id = ?", [user_id]

    async def usage_hourly(
        self,
        user_id: str | None,
        start: str | None,
        end: str | None,
        group_by: str | None,
    ) -> list[dict[str, Any]]:
        """Sums per UTC hour (`hour`, `YYYY-MM-DDTHH`) and, with `group_by`,
        per group (`key`), in [start, end)."""
        await self._ensure_connected()
        where, params = self._owner_clause(user_id)
        if start:
            where += " AND at >= ?"
            params.append(start)
        if end:
            where += " AND at < ?"
            params.append(end)
        key = GROUP_COLUMNS[group_by] if group_by else "NULL"
        cursor = await self.conn.execute(
            f"SELECT substr(at, 1, 13), {key}, {_SUMS} FROM usage_records "  # noqa: S608
            f"WHERE {where} GROUP BY 1, 2",
            params,
        )
        return [
            {"hour": r[0], "key": r[1], **_sums(r[2:])} for r in await cursor.fetchall()
        ]

    async def usage_groups(
        self,
        user_id: str | None,
        start: str | None,
        end: str | None,
        group_by: str,
    ) -> list[dict[str, Any]]:
        """Sums per group in [start, end), with each group's first and last
        record time."""
        await self._ensure_connected()
        where, params = self._owner_clause(user_id)
        if start:
            where += " AND at >= ?"
            params.append(start)
        if end:
            where += " AND at < ?"
            params.append(end)
        key = GROUP_COLUMNS[group_by]
        cursor = await self.conn.execute(
            f"SELECT {key}, MIN(at), MAX(at), {_SUMS} FROM usage_records "  # noqa: S608
            f"WHERE {where} GROUP BY 1",
            params,
        )
        return [
            {"key": r[0], "first_at": r[1], "last_at": r[2], **_sums(r[3:])}
            for r in await cursor.fetchall()
        ]

    async def usage_session_agents(
        self, user_id: str | None, session_ids: Sequence[str]
    ) -> dict[str, tuple[str | None, str]]:
        """For each session id among `session_ids` that has records: the agent
        and the backend of its latest record."""
        if not session_ids:
            return {}
        await self._ensure_connected()
        where, params = self._owner_clause(user_id)
        marks = ", ".join("?" for _ in session_ids)
        cursor = await self.conn.execute(
            f"SELECT session_id, agent_id, backend FROM usage_records "  # noqa: S608
            f"WHERE {where} AND session_id IN ({marks}) ORDER BY id",
            [*params, *session_ids],
        )
        out: dict[str, tuple[str | None, str]] = {}
        for sid, agent, backend in await cursor.fetchall():
            out[sid] = (agent, backend)
        return out

    async def usage_bounds(self, user_id: str | None) -> tuple[str | None, str | None]:
        """The first and the last record time of an owner."""
        await self._ensure_connected()
        where, params = self._owner_clause(user_id)
        cursor = await self.conn.execute(
            f"SELECT MIN(at), MAX(at) FROM usage_records WHERE {where}",  # noqa: S608
            params,
        )
        row = await cursor.fetchone()
        return (row[0], row[1]) if row else (None, None)

    # -- what a backfill places records by (usage.md §6.3) ------------------

    async def usage_placement_sessions(self) -> list[dict[str, Any]]:
        """Every session, with its life as the Ledger saw it: what a history
        record is placed by."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT s.id, s.user_id, s.agent_id, s.backend, s.working_dir, "
            "s.claude_session_id, s.credential_id, s.created_at, l.last_activity_at "
            "FROM sessions s LEFT JOIN ledger_items l ON l.session_id = s.id"
        )
        cols = (
            "id", "user_id", "agent_id", "backend", "working_dir", "claude_session_id",
            "credential_id", "created_at", "last_activity_at",
        )
        return [dict(zip(cols, r, strict=True)) for r in await cursor.fetchall()]

    async def usage_placement_credentials(self) -> list[dict[str, Any]]:
        """Every stored sign-in: whose, and for which engine."""
        await self._ensure_connected()
        cursor = await self.conn.execute("SELECT id, user_id, backend FROM backend_credentials")
        return [
            {"id": r[0], "user_id": r[1], "backend": r[2]} for r in await cursor.fetchall()
        ]

    async def usage_placement_people(self) -> tuple[list[str], str | None]:
        """Every account id, and the first admin's — whose machine a record
        nothing else places ran on."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id, is_admin FROM users ORDER BY is_admin DESC, created_at, id"
        )
        rows = await cursor.fetchall()
        ids = [r[0] for r in rows]
        admin = next((r[0] for r in rows if r[1]), ids[0] if ids else None)
        return ids, admin

    async def usage_session_names(self, session_ids: Sequence[str]) -> dict[str, str]:
        """The name of each of `session_ids` that still exists."""
        if not session_ids:
            return {}
        await self._ensure_connected()
        marks = ", ".join("?" for _ in session_ids)
        cursor = await self.conn.execute(
            f"SELECT id, name FROM sessions WHERE id IN ({marks})",  # noqa: S608
            list(session_ids),
        )
        return {r[0]: r[1] for r in await cursor.fetchall()}
