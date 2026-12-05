"""App cards: the card each app-tool call drew, at its latest version
(docs/plans/app-tools-and-cards.md §7).

The version is the concurrency control: an update names the version it
replaces, and the UPDATE matches only that row, so two writers cannot both
win and neither can silently undo the other.
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_COLS = "id, app_id, session_id, user_id, tool, state, shape, data, version, created_at, updated_at"


def _row(r: Any) -> dict[str, Any]:
    return {
        "id": r[0],
        "app_id": r[1],
        "session_id": r[2],
        "user_id": r[3],
        "tool": r[4],
        "state": r[5],
        "shape": json.loads(r[6]) if r[6] else None,
        "card": json.loads(r[7]) if r[7] else None,
        "version": r[8],
        "created_at": r[9],
        "updated_at": r[10],
    }


class AppCardsMixin(DatabaseBase):
    async def create_app_card(
        self,
        *,
        card_id: str,
        app_id: str,
        session_id: str,
        user_id: str | None,
        tool: str,
        now: str,
    ) -> None:
        """A card before its call has answered: `pending`, version 0, no
        data — so the app can update it while the call is still running."""
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO app_cards (id, app_id, session_id, user_id, tool, state, "
            "shape, data, version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL, 0, ?, ?)",
            (card_id, app_id, session_id, user_id, tool, now, now),
        )
        await self.conn.commit()

    async def get_app_card(self, card_id: str) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} FROM app_cards WHERE id = ?", (card_id,)
        )
        r = await cursor.fetchone()
        return _row(r) if r else None

    async def list_app_cards(self, session_id: str) -> list[dict[str, Any]]:
        """Every card in a session that has something to draw."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} FROM app_cards WHERE session_id = ? AND version > 0 "
            "ORDER BY created_at",
            (session_id,),
        )
        return [_row(r) for r in await cursor.fetchall()]

    async def write_app_card(
        self,
        card_id: str,
        *,
        expected_version: int,
        state: str,
        card: dict[str, Any] | None,
        shape: dict[str, Any] | None,
        now: str,
    ) -> bool:
        """Version `expected_version + 1`, written only if the row is still at
        `expected_version`. False when another writer got there first. The
        shape is set by the first write and never replaced."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "UPDATE app_cards SET state = ?, data = ?, shape = COALESCE(shape, ?), "
            "version = version + 1, updated_at = ? WHERE id = ? AND version = ?",
            (
                state,
                json.dumps(card, ensure_ascii=False) if card is not None else None,
                json.dumps(shape) if shape is not None else None,
                now,
                card_id,
                expected_version,
            ),
        )
        await self.conn.commit()
        return cursor.rowcount == 1

    async def delete_app_card(self, card_id: str) -> None:
        await self._ensure_connected()
        await self.conn.execute("DELETE FROM app_cards WHERE id = ?", (card_id,))
        await self.conn.commit()
