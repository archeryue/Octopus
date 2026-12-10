"""Channels: the object, the connections on it, their conversations, and the
outbox every answer goes through (docs/plans/channels.md §10).
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_CHANNEL = "id, user_id, name, agents, created_at"
_CONNECTION = (
    "id, channel_id, user_id, kind, label, config, pairing_link, status, error, "
    "strangers, created_at, last_message_at"
)
_ADDRESS = "connection_id, thread_key, conversation_id, choosing, cursor"
_EXCHANGE = "id, conversation_id, connection_id, thread_key, state, started_at, ended_at"
_MESSAGE = (
    "connection_id, thread_key, seq, exchange_id, kind, body, question, files, "
    "created_at, delivered_at, refused, parts_sent, attempts, next_attempt_at"
)


def _dict(cols: str, r: Any) -> dict[str, Any]:
    return dict(zip((c.strip() for c in cols.split(",")), r, strict=True))


def _channel(r: Any) -> dict[str, Any]:
    d = _dict(_CHANNEL, r)
    return {**d, "agents": json.loads(d["agents"])}


def _connection(r: Any) -> dict[str, Any]:
    d = _dict(_CONNECTION, r)
    return {**d, "config": json.loads(d["config"])}


def _message(r: Any) -> dict[str, Any]:
    d = _dict(_MESSAGE, r)
    return {
        **d,
        "question": json.loads(d["question"]) if d["question"] else None,
        "files": json.loads(d["files"]),
    }


def _owned(user_id: str | None) -> tuple[str, tuple[Any, ...]]:
    return ("1 = 1", ()) if user_id is None else ("user_id = ?", (user_id,))


class ChannelsMixin(DatabaseBase):
    async def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        await self._ensure_connected()
        cursor = await self.conn.execute(sql, params)
        return list(await cursor.fetchall())

    async def _write(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        await self._ensure_connected()
        cursor = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cursor.rowcount

    # -------------------------------------------------------------- channels

    async def create_channel(
        self, *, channel_id: str, user_id: str | None, name: str, agents: list[str], now: str
    ) -> None:
        await self._write(
            f"INSERT INTO channels ({_CHANNEL}) VALUES (?, ?, ?, ?, ?)",
            (channel_id, user_id, name, json.dumps(agents), now),
        )

    async def list_channels(self, *, user_id: str | None) -> list[dict[str, Any]]:
        where, params = _owned(user_id)
        return [
            _channel(r)
            for r in await self._all(
                f"SELECT {_CHANNEL} FROM channels WHERE {where} ORDER BY created_at, id", params
            )
        ]

    async def get_channel(self, channel_id: str, *, user_id: str | None) -> dict[str, Any] | None:
        where, params = _owned(user_id)
        rows = await self._all(
            f"SELECT {_CHANNEL} FROM channels WHERE id = ? AND {where}", (channel_id, *params)
        )
        return _channel(rows[0]) if rows else None

    async def update_channel(self, channel_id: str, *, name: str, agents: list[str]) -> None:
        await self._write(
            "UPDATE channels SET name = ?, agents = ? WHERE id = ?",
            (name, json.dumps(agents), channel_id),
        )

    async def delete_channel(self, channel_id: str) -> None:
        await self._write("DELETE FROM channels WHERE id = ?", (channel_id,))

    # ----------------------------------------------------------- connections

    async def create_channel_connection(
        self,
        *,
        connection_id: str,
        channel_id: str,
        user_id: str | None,
        kind: str,
        label: str,
        config: dict[str, str],
        pairing_link: str | None,
        secret_encrypted: str | None,
        now: str,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO channel_connections "
            "(id, channel_id, user_id, kind, label, config, pairing_link, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (connection_id, channel_id, user_id, kind, label, json.dumps(config), pairing_link, now),
        )
        if secret_encrypted is not None:
            await self.conn.execute(
                "INSERT INTO channel_secrets (connection_id, secret_encrypted) VALUES (?, ?)",
                (connection_id, secret_encrypted),
            )
        await self.conn.commit()

    async def list_channel_connections(
        self, *, user_id: str | None, channel_id: str | None = None
    ) -> list[dict[str, Any]]:
        where, params = _owned(user_id)
        if channel_id is not None:
            where, params = f"{where} AND channel_id = ?", (*params, channel_id)
        return [
            _connection(r)
            for r in await self._all(
                f"SELECT {_CONNECTION} FROM channel_connections WHERE {where} "
                "ORDER BY created_at, id",
                params,
            )
        ]

    async def get_channel_connection(
        self, connection_id: str, *, user_id: str | None
    ) -> dict[str, Any] | None:
        where, params = _owned(user_id)
        rows = await self._all(
            f"SELECT {_CONNECTION} FROM channel_connections WHERE id = ? AND {where}",
            (connection_id, *params),
        )
        return _connection(rows[0]) if rows else None

    async def channel_secret(self, connection_id: str) -> str | None:
        rows = await self._all(
            "SELECT secret_encrypted FROM channel_secrets WHERE connection_id = ?", (connection_id,)
        )
        return rows[0][0] if rows else None

    async def set_channel_connection_status(
        self, connection_id: str, status: str, error: str | None = None
    ) -> bool:
        """Whether that was news."""
        return bool(
            await self._write(
                "UPDATE channel_connections SET status = ?, error = ? "
                "WHERE id = ? AND (status != ? OR error IS NOT ?)",
                (status, error, connection_id, status, error),
            )
        )

    async def count_channel_stranger(self, connection_id: str) -> None:
        await self._write(
            "UPDATE channel_connections SET strangers = strangers + 1 WHERE id = ?", (connection_id,)
        )

    async def delete_channel_connection(self, connection_id: str) -> None:
        await self._write("DELETE FROM channel_connections WHERE id = ?", (connection_id,))

    # ---------------------------------------------------------------- people

    async def set_channel_owner(
        self, connection_id: str, external_id: str, *, user_id: str | None, name: str | None
    ) -> None:
        """The one person of a connection, in place of whoever it was."""
        await self._ensure_connected()
        await self.conn.execute(
            "DELETE FROM channel_people WHERE connection_id = ? AND role = 'owner'",
            (connection_id,),
        )
        await self.conn.execute(
            "INSERT INTO channel_people (connection_id, external_id, user_id, role, name) "
            "VALUES (?, ?, ?, 'owner', ?)",
            (connection_id, external_id, user_id, name),
        )
        await self.conn.commit()

    async def channel_people(self, connection_id: str) -> list[dict[str, Any]]:
        return [
            {"external_id": r[0], "role": r[1], "name": r[2]}
            for r in await self._all(
                "SELECT external_id, role, name FROM channel_people WHERE connection_id = ?",
                (connection_id,),
            )
        ]

    # ---------------------------------------------------------------- events

    async def channel_event_seen(self, connection_id: str, event_id: str, now: str) -> bool:
        """Whether this event has been handled. A first sight is recorded, and
        stays unhandled until `channel_event_handled`: a process that dies in
        between must let the tool's redelivery through."""
        await self._write(
            "INSERT OR IGNORE INTO channel_events (connection_id, event_id, received_at) "
            "VALUES (?, ?, ?)",
            (connection_id, event_id, now),
        )
        rows = await self._all(
            "SELECT handled FROM channel_events WHERE connection_id = ? AND event_id = ?",
            (connection_id, event_id),
        )
        return bool(rows and rows[0][0])

    async def channel_event_handled(self, connection_id: str, event_id: str, now: str) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE channel_events SET handled = 1 WHERE connection_id = ? AND event_id = ?",
            (connection_id, event_id),
        )
        await self.conn.execute(
            "UPDATE channel_connections SET last_message_at = ? WHERE id = ?", (now, connection_id)
        )
        await self.conn.commit()

    async def prune_channel_events(self, before: str) -> None:
        await self._write("DELETE FROM channel_events WHERE received_at < ?", (before,))

    # --------------------------------------------------------- conversations

    async def create_channel_conversation(
        self, *, conversation_id: str, channel_id: str, session_id: str, agent_id: str, now: str
    ) -> None:
        await self._write(
            "INSERT INTO channel_conversations (id, channel_id, session_id, agent_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (conversation_id, channel_id, session_id, agent_id, now),
        )

    async def _conversations(self, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        cols = "id, channel_id, session_id, agent_id, created_at"
        return [
            _dict(cols, r)
            for r in await self._all(
                f"SELECT {cols} FROM channel_conversations WHERE {where} ORDER BY created_at DESC, id",
                params,
            )
        ]

    async def get_channel_conversation(
        self, conversation_id: str, *, channel_id: str
    ) -> dict[str, Any] | None:
        """Only through its own Channel: anyone else's is simply not there."""
        rows = await self._conversations("id = ? AND channel_id = ?", (conversation_id, channel_id))
        return rows[0] if rows else None

    async def channel_conversation_for_session(self, session_id: str) -> dict[str, Any] | None:
        rows = await self._conversations("session_id = ?", (session_id,))
        return rows[0] if rows else None

    async def list_channel_conversations(self, channel_id: str) -> list[dict[str, Any]]:
        return await self._conversations("channel_id = ?", (channel_id,))

    # ------------------------------------------------------------- addresses

    async def get_channel_address(
        self, connection_id: str, thread_key: str
    ) -> dict[str, Any] | None:
        rows = await self._all(
            f"SELECT {_ADDRESS} FROM channel_addresses WHERE connection_id = ? AND thread_key = ?",
            (connection_id, thread_key),
        )
        return _dict(_ADDRESS, rows[0]) if rows else None

    async def put_channel_address(
        self,
        connection_id: str,
        thread_key: str,
        *,
        conversation_id: str | None,
        choosing: bool = False,
    ) -> None:
        """Where a thread of the tool's leads. `choosing`: to nowhere yet, its
        person has been asked which Agent."""
        await self._write(
            "INSERT INTO channel_addresses (connection_id, thread_key, conversation_id, choosing) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (connection_id, thread_key) "
            "DO UPDATE SET conversation_id = excluded.conversation_id, choosing = excluded.choosing",
            (connection_id, thread_key, conversation_id, int(choosing)),
        )

    async def channel_addresses_choosing(self) -> list[dict[str, Any]]:
        return [
            _dict(_ADDRESS, r)
            for r in await self._all(f"SELECT {_ADDRESS} FROM channel_addresses WHERE choosing = 1")
        ]

    async def advance_channel_cursor(self, connection_id: str, thread_key: str, seq: int) -> None:
        await self._write(
            "UPDATE channel_addresses SET cursor = ? "
            "WHERE connection_id = ? AND thread_key = ? AND cursor < ?",
            (seq, connection_id, thread_key, seq),
        )

    # ------------------------------------------------------------- exchanges

    async def open_channel_exchange(
        self,
        *,
        exchange_id: str,
        conversation_id: str,
        connection_id: str,
        thread_key: str,
        now: str,
    ) -> None:
        await self._write(
            "INSERT INTO channel_exchanges "
            "(id, conversation_id, connection_id, thread_key, state, started_at) "
            "VALUES (?, ?, ?, ?, 'running', ?)",
            (exchange_id, conversation_id, connection_id, thread_key, now),
        )

    async def close_channel_exchange(self, exchange_id: str, state: str, now: str) -> None:
        await self._write(
            "UPDATE channel_exchanges SET state = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            (state, now, exchange_id),
        )

    async def settle_channel_exchanges(self, now: str) -> None:
        """Close the ones whose answer is already in the outbox. That row, not
        the exchange's state, is what says it was answered: a process killed
        between the two writes must not also say "please send it again"."""
        final = (
            "SELECT m.kind FROM channel_messages m WHERE m.exchange_id = channel_exchanges.id "
            "AND m.kind IN ('reply', 'problem')"
        )
        await self._write(
            "UPDATE channel_exchanges SET ended_at = ?, "
            f"state = CASE ({final}) WHEN 'reply' THEN 'answered' ELSE 'failed' END "
            f"WHERE state = 'running' AND EXISTS ({final})",
            (now,),
        )

    async def running_channel_exchanges(self) -> list[dict[str, Any]]:
        return [
            _dict(_EXCHANGE, r)
            for r in await self._all(
                f"SELECT {_EXCHANGE} FROM channel_exchanges WHERE state = 'running'"
            )
        ]

    async def channel_exchange_at(
        self, conversation_id: str, when: str | None
    ) -> dict[str, Any] | None:
        """The exchange that was running at `when`: whose work something
        started then is. Without a `when`, the latest."""
        during = "" if when is None else "AND started_at <= ? AND (ended_at IS NULL OR ended_at >= ?) "
        rows = await self._all(
            f"SELECT {_EXCHANGE} FROM channel_exchanges WHERE conversation_id = ? "
            f"{during}ORDER BY started_at DESC LIMIT 1",
            (conversation_id, *(() if when is None else (when, when))),
        )
        return _dict(_EXCHANGE, rows[0]) if rows else None

    async def session_has_work(self, session_id: str) -> bool:
        """Whether something will still wake this session: a background task
        of its own, or a schedule that reports into it."""
        rows = await self._all(
            "SELECT EXISTS (SELECT 1 FROM bg_tasks WHERE session_id = ? "
            "AND status IN ('pending', 'running')) "
            "OR EXISTS (SELECT 1 FROM schedules WHERE origin_session_id = ? AND enabled = 1)",
            (session_id, session_id),
        )
        return bool(rows[0][0])

    # ---------------------------------------------------------------- outbox

    async def post_channel_message(
        self,
        connection_id: str,
        thread_key: str,
        *,
        exchange_id: str | None,
        kind: str,
        body: str,
        question: dict[str, Any] | None,
        files: list[str],
        now: str,
    ) -> int:
        """Append a row. Its number is taken inside the INSERT, so two writers
        cannot take the same one."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "INSERT INTO channel_messages "
            "(connection_id, thread_key, seq, exchange_id, kind, body, question, files, created_at) "
            "SELECT ?, ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?, ?, ?, ? FROM channel_messages "
            "WHERE connection_id = ? AND thread_key = ? RETURNING seq",
            (
                connection_id,
                thread_key,
                exchange_id,
                kind,
                body,
                json.dumps(question, ensure_ascii=False) if question else None,
                json.dumps(files),
                now,
                connection_id,
                thread_key,
            ),
        )
        row = await cursor.fetchone()
        await self.conn.commit()
        assert row is not None
        return int(row[0])

    async def channel_messages_after(
        self, connection_id: str, thread_key: str, seq: int
    ) -> list[dict[str, Any]]:
        return [
            _message(r)
            for r in await self._all(
                f"SELECT {_MESSAGE} FROM channel_messages "
                "WHERE connection_id = ? AND thread_key = ? AND seq > ? ORDER BY seq",
                (connection_id, thread_key, seq),
            )
        ]

    async def next_channel_messages(self, connection_id: str) -> list[dict[str, Any]]:
        """The oldest undelivered row of each thread: a thread's rows leave in
        order, and one thread that cannot be reached does not hold another."""
        return [
            _message(r)
            for r in await self._all(
                f"SELECT {_MESSAGE} FROM channel_messages m WHERE connection_id = ? "
                "AND delivered_at IS NULL AND seq = (SELECT MIN(seq) FROM channel_messages n "
                "WHERE n.connection_id = m.connection_id AND n.thread_key = m.thread_key "
                "AND n.delivered_at IS NULL) ORDER BY created_at",
                (connection_id,),
            )
        ]

    async def _mark_message(self, row: dict[str, Any], sets: str, params: tuple[Any, ...]) -> None:
        await self._write(
            f"UPDATE channel_messages SET {sets} "
            "WHERE connection_id = ? AND thread_key = ? AND seq = ?",
            (*params, row["connection_id"], row["thread_key"], row["seq"]),
        )

    async def channel_part_sent(self, row: dict[str, Any], parts: int) -> None:
        await self._mark_message(row, "parts_sent = ?", (parts,))

    async def channel_message_delivered(
        self, row: dict[str, Any], now: str, *, refused: str | None = None
    ) -> None:
        await self._mark_message(row, "delivered_at = ?, refused = ?", (now, refused))

    async def channel_message_retry(self, row: dict[str, Any], at: str) -> None:
        await self._mark_message(row, "attempts = attempts + 1, next_attempt_at = ?", (at,))
