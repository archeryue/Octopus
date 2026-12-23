"""Outbound notifiers.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase


class NotifiersMixin(DatabaseBase):
    # --- Notifiers ---

    async def save_notifier(
        self,
        notifier_id: str,
        type: str,
        label: str,
        config: dict[str, Any],
        created_at: str,
        enabled: bool = True,
        *, user_id: str | None,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO notifiers "
            "(id, type, label, config, enabled, created_at, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                notifier_id,
                type,
                label,
                json.dumps(config),
                int(enabled),
                created_at,
                user_id,
            ),
        )
        await self.conn.commit()

    async def load_notifiers(
        self, user_id: str | None
    ) -> list[dict[str, Any]]:
        """Every notifier, or one account's. The owner is on the row because
        the manager needs it: an event must only reach its own account's
        targets (multi-tenancy.md §7)."""
        await self._ensure_connected()
        sql = (
            "SELECT id, type, label, config, enabled, created_at, user_id "
            "FROM notifiers"
        )
        params: list[Any] = []
        if user_id is not None:
            sql += " WHERE user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql + " ORDER BY created_at", params)
        rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "type": row[1],
                "label": row[2],
                "config": json.loads(row[3]) if row[3] else {},
                "enabled": bool(row[4]),
                "created_at": row[5],
                "user_id": row[6],
            }
            for row in rows
        ]

    async def delete_notifier(self, notifier_id: str) -> bool:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "DELETE FROM notifiers WHERE id = ?", (notifier_id,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def update_notifier(self, notifier_id: str, **fields: Any) -> None:
        await self._ensure_connected()
        allowed = {"label", "enabled", "config"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k == "enabled":
                updates[k] = int(bool(v))
            elif k == "config":
                updates[k] = json.dumps(v)
            else:
                updates[k] = v
        if not updates:
            return
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [notifier_id]
        await self.conn.execute(
            f"UPDATE notifiers SET {set_clause} WHERE id = ?", values
        )
        await self.conn.commit()

    async def vapid_key_once(self, encrypted_pem: str) -> str:
        """The stored VAPID key, storing `encrypted_pem` first if there is
        none. Two first pushes at once both read the one that won."""
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT OR IGNORE INTO web_push_keys (id, private_key, created_at) "
            "VALUES (1, ?, datetime('now'))",
            (encrypted_pem,),
        )
        await self.conn.commit()
        cursor = await self.conn.execute("SELECT private_key FROM web_push_keys WHERE id = 1")
        row = await cursor.fetchone()
        assert row is not None
        return str(row[0])

    async def notifier_by_endpoint(self, endpoint: str) -> dict[str, Any] | None:
        """The browser push target with this subscription endpoint, whoever's
        it is: one browser is one target, and signing in as someone else on
        it moves it to them."""
        for row in await self.load_notifiers(None):
            if row["type"] == "browser_push" and row["config"].get("endpoint") == endpoint:
                return row
        return None

    # --- What Agents told their person (agent-notify.md §4) ---

    async def record_agent_notification(
        self,
        *,
        notification_id: str,
        user_id: str | None,
        agent_id: str | None,
        session_id: str,
        schedule_id: str | None,
        title: str,
        body: str,
        quiet: bool,
        devices: int,
        created_at: str,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO agent_notifications (user_id, id, agent_id, session_id, "
            "schedule_id, title, body, quiet, devices, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id,
                notification_id,
                agent_id,
                session_id,
                schedule_id,
                title,
                body,
                int(quiet),
                devices,
                created_at,
            ),
        )
        await self.conn.commit()

    async def record_app_notification(
        self,
        *,
        notification_id: str,
        user_id: str | None,
        app_id: str,
        title: str,
        body: str,
        quiet: bool,
        devices: int,
        created_at: str,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO app_notifications (user_id, id, app_id, title, body, quiet, "
            "devices, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, notification_id, app_id, title, body, 1 if quiet else 0, devices, created_at),
        )
        await self.conn.commit()

    async def count_app_notifications_since(self, app_id: str, since: str) -> int:
        """How many times this app told its person at or after `since` (an ISO
        time), for its hourly cap."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM app_notifications WHERE app_id = ? AND created_at >= ?",
            (app_id, since),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_agent_notifications_since(self, agent_id: str, since: str) -> int:
        """How many times this Agent told its person at or after `since` (an
        ISO time), for the hourly cap."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM agent_notifications WHERE agent_id = ? AND created_at >= ?",
            (agent_id, since),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0
