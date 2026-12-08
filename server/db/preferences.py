"""A person's preferences (docs/plans/schedule-tool.md §10).

One slice of the persistence layer: a row per account, or the install's one
row before accounts exist (`user_id IS NULL`, adopted by the first account like
every other owned row).
"""

from __future__ import annotations

from datetime import UTC, datetime

from .base import DatabaseBase


class PreferencesMixin(DatabaseBase):
    async def get_timezone(self, user_id: str | None) -> str | None:
        """The IANA zone this person's browser last reported, if any."""
        await self._ensure_connected()
        cur = await self.conn.execute(
            "SELECT timezone FROM preferences WHERE user_id IS ?", (user_id,)
        )
        row = await cur.fetchone()
        return row[0] if row and row[0] else None

    async def set_timezone(self, user_id: str | None, timezone: str) -> None:
        """Record the zone; the caller has validated it."""
        await self._ensure_connected()
        now = datetime.now(UTC).isoformat()
        cur = await self.conn.execute(
            "UPDATE preferences SET timezone = ?, updated_at = ? WHERE user_id IS ?",
            (timezone, now, user_id),
        )
        if not cur.rowcount:
            await self.conn.execute(
                "INSERT INTO preferences (user_id, timezone, updated_at) VALUES (?, ?, ?)",
                (user_id, timezone, now),
            )
        await self.conn.commit()
