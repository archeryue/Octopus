"""Connector installations, their secrets, OAuth clients and custom kinds.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .base import DatabaseBase


class ConnectorsMixin(DatabaseBase):


    async def save_connector_installation(
        self,
        *,
        installation_id: str,
        kind: str,
        label: str,
        auth_type: str,
        secret_encrypted: str,
        created_at: str,
        external_account_id: str | None = None,
        scopes: list[str] | None = None,
        token_expires_at: str | None = None,
        user_id: str | None,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO connector_installations "
            "(id, kind, label, auth_type, external_account_id, scopes, "
            " needs_reconnect, token_expires_at, created_at, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
            (
                installation_id, kind, label, auth_type, external_account_id,
                json.dumps(scopes) if scopes is not None else None,
                token_expires_at, created_at, user_id,
            ),
        )
        await self.conn.execute(
            "INSERT OR REPLACE INTO connector_installation_secrets "
            "(installation_id, secret_encrypted) VALUES (?, ?)",
            (installation_id, secret_encrypted),
        )
        await self.conn.commit()

    async def load_connector_installations(
        self, user_id: str | None
    ) -> list[dict[str, Any]]:
        """Every installation, or one account's (multi-tenancy.md §5).

        `user_id=None` is "no scoping asked for" — the token-refresh sweep at
        boot, which walks everybody's.
        """
        await self._ensure_connected()
        sql = f"SELECT {self._CONNECTOR_COLS} FROM connector_installations"
        params: list[Any] = []
        if user_id is not None:
            sql += " WHERE user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql + " ORDER BY created_at", params)
        rows = await cursor.fetchall()
        return [self._row_to_connector(row) for row in rows]

    async def get_connector_installation(
        self, installation_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """One installation — `None` for "belongs to someone else" as much as
        for "does not exist"."""
        await self._ensure_connected()
        sql = (
            f"SELECT {self._CONNECTOR_COLS} FROM connector_installations "
            "WHERE id = ?"
        )
        params: list[Any] = [installation_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return self._row_to_connector(row) if row else None

    async def get_connector_installation_by_account(
        self, kind: str, external_account_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """Look up by (kind, external account) — the dedup key the install
        flow upserts on. Per account, matching the unique index: two people
        connecting the same GitHub account each get their own installation,
        because the tokens are theirs separately (multi-tenancy.md §5)."""
        await self._ensure_connected()
        sql = (
            f"SELECT {self._CONNECTOR_COLS} FROM connector_installations "
            "WHERE kind = ? AND external_account_id = ?"
        )
        params: list[Any] = [kind, external_account_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return self._row_to_connector(row) if row else None

    async def get_connector_secret(self, installation_id: str) -> str | None:
        """The encrypted token blob — only the internal /token route reads
        this."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT secret_encrypted FROM connector_installation_secrets "
            "WHERE installation_id = ?",
            (installation_id,),
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def update_connector_installation(
        self, installation_id: str, **fields: Any
    ) -> None:
        await self._ensure_connected()
        meta_allowed = {
            "label",
            "external_account_id",
            "scopes",
            "needs_reconnect",
            "token_expires_at",
            "last_refresh_error_code",
        }
        # Nullable columns must be writable to NULL (e.g. clearing a stale
        # last_refresh_error_code after a good refresh). Columns omitted by
        # the caller are left untouched.
        nullable_meta = {
            "external_account_id",
            "scopes",
            "token_expires_at",
            "last_refresh_error_code",
        }
        meta_updates = {
            k: v
            for k, v in fields.items()
            if k in meta_allowed and (v is not None or k in nullable_meta)
        }
        if "scopes" in meta_updates and meta_updates["scopes"] is not None:
            meta_updates["scopes"] = json.dumps(meta_updates["scopes"])
        for boolish in ("needs_reconnect",):
            if boolish in meta_updates and meta_updates[boolish] is not None:
                meta_updates[boolish] = int(bool(meta_updates[boolish]))

        secret_value = fields.get("secret_encrypted")

        if meta_updates:
            set_clause = ", ".join(f"{k} = ?" for k in meta_updates)
            values = list(meta_updates.values()) + [installation_id]
            await self.conn.execute(
                f"UPDATE connector_installations SET {set_clause} WHERE id = ?",
                values,
            )

        if secret_value is not None:
            await self.conn.execute(
                "INSERT OR REPLACE INTO connector_installation_secrets "
                "(installation_id, secret_encrypted) VALUES (?, ?)",
                (installation_id, secret_value),
            )

        if meta_updates or secret_value is not None:
            await self.conn.commit()

    # --- application-scoped enablement (endlexapi-connector.md §6) ---------

    async def get_app_connector_ids(self, app_id: str) -> list[str]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT installation_id FROM app_connectors WHERE app_id = ? "
            "ORDER BY installation_id",
            (app_id,),
        )
        return [row[0] for row in await cursor.fetchall()]

    async def set_app_connector_ids(self, app_id: str, installation_ids: list[str]) -> None:
        """Replace an application's enabled installations, in one commit."""
        await self._ensure_connected()
        await self.conn.execute("DELETE FROM app_connectors WHERE app_id = ?", (app_id,))
        await self.conn.executemany(
            "INSERT OR IGNORE INTO app_connectors (app_id, installation_id) VALUES (?, ?)",
            [(app_id, iid) for iid in installation_ids],
        )
        await self.conn.commit()

    async def get_enabled_connectors_for_app(self, app_id: str) -> list[dict[str, Any]]:
        """An application's enabled installations — only its owner's, checked
        again on use as for agents (`ci.user_id IS a.user_id`)."""
        await self._ensure_connected()
        cols = ", ".join(f"ci.{c}" for c in self._CONNECTOR_COLS.split(", "))
        cursor = await self.conn.execute(
            f"SELECT {cols} FROM connector_installations ci "
            "JOIN app_connectors ac ON ac.installation_id = ci.id "
            "JOIN applications a ON a.id = ac.app_id "
            "WHERE ac.app_id = ? AND ci.user_id IS a.user_id "
            "ORDER BY ci.created_at",
            (app_id,),
        )
        return [self._row_to_connector(row) for row in await cursor.fetchall()]

    async def delete_connector_installation(self, installation_id: str) -> bool:
        await self._ensure_connected()
        # ON DELETE CASCADE drops the secret row and any agent_connectors and
        # app_connectors links.
        cursor = await self.conn.execute(
            "DELETE FROM connector_installations WHERE id = ?", (installation_id,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0
    # --- per-kind OAuth client credentials (in-app config) ----------------

    async def set_connector_oauth_client(
        self, kind: str, client_id: str, client_secret_encrypted: str, now: str
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO connector_oauth_clients "
            "(kind, client_id, client_secret_encrypted, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET "
            "client_id=excluded.client_id, "
            "client_secret_encrypted=excluded.client_secret_encrypted, "
            "updated_at=excluded.updated_at",
            (kind, client_id, client_secret_encrypted, now, now),
        )
        await self.conn.commit()

    async def get_connector_oauth_client(
        self, kind: str
    ) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT kind, client_id, client_secret_encrypted "
            "FROM connector_oauth_clients WHERE kind = ?",
            (kind,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "kind": row[0],
            "client_id": row[1],
            "client_secret_encrypted": row[2],
        }

    async def delete_connector_oauth_client(self, kind: str) -> bool:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "DELETE FROM connector_oauth_clients WHERE kind = ?", (kind,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def delete_connector_installations_by_kind(self, kind: str) -> int:
        """Delete every installation of a kind (cascades to secrets +
        agent_connectors). Used when a custom connector is removed."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "DELETE FROM connector_installations WHERE kind = ?", (kind,)
        )
        await self.conn.commit()
        return cursor.rowcount
    # --- custom (user-defined) connector definitions ----------------------

    @staticmethod
    def _row_to_custom(row: sqlite3.Row) -> dict[str, Any]:
        # Columns: kind, display_name, authorize_url, token_url, scopes, pkce,
        # api_base, created_at, updated_at.
        try:
            scopes = json.loads(row[4]) if row[4] else []
        except (json.JSONDecodeError, TypeError):
            scopes = []
        return {
            "kind": row[0],
            "display_name": row[1],
            "authorize_url": row[2],
            "token_url": row[3],
            "scopes": scopes,
            "pkce": bool(row[5]),
            "api_base": row[6],
            "created_at": row[7],
            "updated_at": row[8],
            "revoke_url": row[9],
        }

    async def save_custom_connector(
        self,
        *,
        kind: str,
        display_name: str,
        authorize_url: str,
        token_url: str,
        scopes: list[str],
        pkce: bool,
        api_base: str,
        now: str,
        revoke_url: str | None = None,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO custom_connectors "
            "(kind, display_name, authorize_url, token_url, scopes, pkce, "
            " api_base, created_at, updated_at, revoke_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET "
            "display_name=excluded.display_name, "
            "authorize_url=excluded.authorize_url, token_url=excluded.token_url, "
            "scopes=excluded.scopes, pkce=excluded.pkce, "
            "api_base=excluded.api_base, updated_at=excluded.updated_at, "
            "revoke_url=excluded.revoke_url",
            (
                kind, display_name, authorize_url, token_url,
                json.dumps(scopes), int(bool(pkce)), api_base, now, now, revoke_url,
            ),
        )
        await self.conn.commit()

    async def get_custom_connector(self, kind: str) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {self._CUSTOM_COLS} FROM custom_connectors WHERE kind = ?",
            (kind,),
        )
        row = await cursor.fetchone()
        return self._row_to_custom(row) if row else None

    async def list_custom_connectors(self) -> list[dict[str, Any]]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {self._CUSTOM_COLS} FROM custom_connectors ORDER BY created_at"
        )
        rows = await cursor.fetchall()
        return [self._row_to_custom(row) for row in rows]

    async def delete_custom_connector(self, kind: str) -> bool:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "DELETE FROM custom_connectors WHERE kind = ?", (kind,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0
