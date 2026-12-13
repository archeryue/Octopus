"""The ids a browser gave the messages its person sent (interaction-review.md
§1.1): a message is taken once, however many times a weak network makes the
browser send it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .base import DatabaseBase

KEEP = timedelta(days=7)


class ClientMessagesMixin(DatabaseBase):
    async def claim_client_message(self, session_id: str, client_id: str) -> bool:
        """True the first time this message is seen; False for a repeat."""
        await self._ensure_connected()
        now = datetime.now(UTC)
        await self.conn.execute(
            "DELETE FROM client_messages WHERE created_at < ?", ((now - KEEP).isoformat(),)
        )
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO client_messages (session_id, client_id, created_at) VALUES (?, ?, ?)",
            (session_id, client_id, now.isoformat()),
        )
        await self.conn.commit()
        return cursor.rowcount == 1

    async def release_client_message(self, session_id: str, client_id: str) -> None:
        """A message Octopus refused is not taken: sending it again may work."""
        await self._ensure_connected()
        await self.conn.execute(
            "DELETE FROM client_messages WHERE session_id = ? AND client_id = ?", (session_id, client_id)
        )
        await self.conn.commit()

    async def taken_client_messages(self, session_id: str, client_ids: list[str]) -> list[str]:
        """Which of these messages Octopus has: a browser that reloaded before
        hearing back asks, so it neither shows a message twice nor drops one."""
        if not client_ids:
            return []
        await self._ensure_connected()
        marks = ",".join("?" * len(client_ids))
        cursor = await self.conn.execute(
            f"SELECT client_id FROM client_messages WHERE session_id = ? AND client_id IN ({marks})",
            (session_id, *client_ids),
        )
        have = {row[0] for row in await cursor.fetchall()}
        return [c for c in client_ids if c in have]
