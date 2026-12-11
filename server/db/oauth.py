"""Apps that sign in to a Channel, and what they hold (docs/plans/channels.md
§5). Digests only: nothing here can be read back into a token or a secret.
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_TOKEN = (
    "token_hash, kind, client_id, connection_id, user_id, resource, created_at, "
    "expires_at, replaced_at"
)


class OAuthMixin(DatabaseBase):
    async def create_oauth_client(
        self, *, client_id: str, metadata: dict[str, Any], secret_hash: str | None, now: str
    ) -> None:
        await self._write(
            "INSERT INTO oauth_clients (id, metadata, secret_hash, created_at) VALUES (?, ?, ?, ?)",
            (client_id, json.dumps(metadata), secret_hash, now),
        )

    async def get_oauth_client(self, client_id: str) -> dict[str, Any] | None:
        rows = await self._all(
            "SELECT id, metadata, secret_hash, approved_at FROM oauth_clients WHERE id = ?",
            (client_id,),
        )
        if not rows:
            return None
        cid, metadata, secret_hash, approved_at = rows[0]
        return {
            "id": cid,
            "metadata": json.loads(metadata),
            "secret_hash": secret_hash,
            "approved_at": approved_at,
        }

    async def approve_oauth_client(self, client_id: str, now: str) -> None:
        await self._write(
            "UPDATE oauth_clients SET approved_at = COALESCE(approved_at, ?) WHERE id = ?",
            (now, client_id),
        )

    async def prune_oauth(self, *, now: str, unapproved_before: str) -> None:
        """Tokens past their time, and apps that registered and were never
        allowed. An app somebody allowed once stays: it keeps its client id and
        cannot be told to register again."""
        await self._write("DELETE FROM oauth_tokens WHERE expires_at <= ?", (now,))
        await self._write(
            "DELETE FROM oauth_clients WHERE approved_at IS NULL AND created_at < ?",
            (unapproved_before,),
        )

    async def drop_oldest_unapproved_clients(self, keep: int) -> None:
        await self._write(
            "DELETE FROM oauth_clients WHERE approved_at IS NULL AND id NOT IN "
            "(SELECT id FROM oauth_clients WHERE approved_at IS NULL "
            "ORDER BY created_at DESC, id LIMIT ?)",
            (keep,),
        )

    async def store_oauth_token(
        self,
        *,
        token_hash: str,
        kind: str,
        client_id: str,
        channel_id: str,
        user_id: str,
        resource: str,
        created_at: str,
        expires_at: str,
    ) -> None:
        await self._write(
            f"INSERT INTO oauth_tokens ({_TOKEN}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (token_hash, kind, client_id, channel_id, user_id, resource, created_at, expires_at),
        )

    async def get_oauth_token(self, token_hash: str, kind: str) -> dict[str, Any] | None:
        rows = await self._all(
            f"SELECT {_TOKEN} FROM oauth_tokens WHERE token_hash = ? AND kind = ?",
            (token_hash, kind),
        )
        if not rows:
            return None
        # `connection_id` is the Channel (db/channels.py).
        names = ("channel_id" if n == "connection_id" else n for n in _TOKEN.split(", "))
        return dict(zip(names, rows[0], strict=True))

    async def replace_oauth_token(self, token_hash: str, now: str) -> None:
        await self._write(
            "UPDATE oauth_tokens SET replaced_at = COALESCE(replaced_at, ?) WHERE token_hash = ?",
            (now, token_hash),
        )

    async def extend_oauth_token(self, token_hash: str, expires_at: str) -> None:
        await self._write(
            "UPDATE oauth_tokens SET expires_at = ? WHERE token_hash = ?", (expires_at, token_hash)
        )

    async def end_account_sign_ins(self, user_id: str) -> None:
        """Every app signed in to one of this account's Channels."""
        await self._write("DELETE FROM oauth_tokens WHERE user_id = ?", (user_id,))

    async def end_channel_sign_in(self, channel_id: str, client_id: str) -> None:
        """One registration's. The same app on another machine registers for
        itself and shares the Channel, and keeps its own way in."""
        await self._write(
            "DELETE FROM oauth_tokens WHERE connection_id = ? AND client_id = ?",
            (channel_id, client_id),
        )

    async def signed_in_channels(self, now: str) -> set[str]:
        """The Channels whose app still holds a way in."""
        return {
            r[0]
            for r in await self._all(
                "SELECT DISTINCT connection_id FROM oauth_tokens WHERE kind = 'refresh' "
                "AND replaced_at IS NULL AND expires_at > ?",
                (now,),
            )
        }
