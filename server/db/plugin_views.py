"""A Plugin's page, per tool call (mcp-apps-host.md §4, §7)."""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_COLS = (
    "id, session_id, user_id, installation_id, tool_name, tool, resource_uri, arguments, "
    "result, tool_use_id, height, model_context, context_sent, created_at, provider, provider_id"
)


def _row(r: Any) -> dict[str, Any]:
    return {
        "id": r[0],
        "session_id": r[1],
        "user_id": r[2],
        "installation_id": r[3],
        "tool_name": r[4],
        "tool": r[5],
        "resource_uri": r[6],
        "arguments": json.loads(r[7]),
        "result": json.loads(r[8]),
        "tool_use_id": r[9],
        "height": r[10],
        "model_context": json.loads(r[11]) if r[11] else None,
        "context_sent": bool(r[12]),
        "created_at": r[13],
        # Who brings the page (plugins.md §3). A row from before providers is
        # a Connector's, whose id is its installation.
        "provider": r[14] or "connector",
        "provider_id": r[15] or r[3],
    }


class PluginViewsMixin(DatabaseBase):
    async def save_plugin_view(self, view: dict[str, Any]) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            f"INSERT INTO plugin_views ({_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 1, ?, ?, ?)",
            (
                # `installation_id` is the column the release before providers
                # reads: a Connector's id, and '' for any other provider, which
                # that release finds gone and keeps as a place.
                view["id"], view["session_id"], view["user_id"],
                view["provider_id"] if view["provider"] == "connector" else "",
                view["tool_name"], view["tool"], view["resource_uri"],
                json.dumps(view["arguments"]), json.dumps(view["result"]),
                view["tool_use_id"], view["created_at"], view["provider"], view["provider_id"],
            ),
        )
        await self.conn.commit()

    async def get_plugin_view(self, view_id: str) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} FROM plugin_views WHERE id = ?", (view_id,)
        )
        row = await cursor.fetchone()
        return _row(row) if row else None

    async def list_plugin_views(self, session_id: str) -> list[dict[str, Any]]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} FROM plugin_views WHERE session_id = ? ORDER BY created_at, rowid",
            (session_id,),
        )
        return [_row(r) for r in await cursor.fetchall()]

    async def set_plugin_view_height(self, view_id: str, height: int) -> None:
        await self._ensure_connected()
        await self.conn.execute("UPDATE plugin_views SET height = ? WHERE id = ?", (height, view_id))
        await self.conn.commit()

    async def set_plugin_view_context(self, view_id: str, context: Any) -> None:
        """The latest a page gave the Agent; it goes with the next turn."""
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE plugin_views SET model_context = ?, context_sent = 0 WHERE id = ?",
            (json.dumps(context), view_id),
        )
        await self.conn.commit()

    async def take_plugin_contexts(self, session_id: str) -> list[dict[str, Any]]:
        """What pages gave the Agent since its last turn, marked as given."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} FROM plugin_views WHERE session_id = ? AND context_sent = 0 "
            "ORDER BY created_at, rowid",
            (session_id,),
        )
        rows = [_row(r) for r in await cursor.fetchall()]
        if rows:
            await self.conn.executemany(
                "UPDATE plugin_views SET context_sent = 1 WHERE id = ?", [(r["id"],) for r in rows]
            )
            await self.conn.commit()
        return rows
