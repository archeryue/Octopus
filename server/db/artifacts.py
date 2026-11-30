"""Artifacts — named references to files (apps-in-the-conversation.md §6).

A row says *which* file and *who* published it; the file itself is the truth
about everything else, so size, modification time and existence are never
stored here — `server/artifacts.py` reads them from the owner's runtime.
"""

from __future__ import annotations

from typing import Any

from .base import DatabaseBase

_COLS = (
    "a.id, a.user_id, a.session_id, a.agent_id, a.origin, a.title, a.path, "
    "a.kind, a.mime_type, a.attachment_id, a.created_at, a.updated_at, "
    "s.name, s.working_dir, g.name"
)
# `artifacts.display_path`, in SQL: relative to the working directory when
# the file is inside it; nothing for an upload, whose title is its name.
_SHOWN_PATH = (
    "CASE WHEN a.origin = 'upload' THEN '' "
    "WHEN s.working_dir IS NOT NULL AND SUBSTR(a.path, 1, LENGTH(RTRIM(s.working_dir, '/')) + 1)"
    " = RTRIM(s.working_dir, '/') || '/' "
    "THEN SUBSTR(a.path, LENGTH(RTRIM(s.working_dir, '/')) + 2) "
    "ELSE a.path END"
)
_FROM = (
    "FROM artifacts a "
    "LEFT JOIN sessions s ON s.id = a.session_id "
    "LEFT JOIN agents g ON g.id = a.agent_id"
)


def _row(r: Any) -> dict[str, Any]:
    return {
        "id": r[0],
        "user_id": r[1],
        "session_id": r[2],
        "agent_id": r[3],
        "origin": r[4],
        "title": r[5],
        "path": r[6],
        "kind": r[7],
        "mime_type": r[8],
        "attachment_id": r[9],
        "created_at": r[10],
        "updated_at": r[11],
        "session_name": r[12],
        "working_dir": r[13],
        "agent_name": r[14],
    }


class ArtifactsMixin(DatabaseBase):
    async def upsert_artifact(
        self,
        *,
        artifact_id: str,
        user_id: str | None,
        session_id: str,
        agent_id: str | None,
        origin: str,
        title: str,
        path: str,
        kind: str,
        mime_type: str,
        attachment_id: str | None,
        now: str,
    ) -> dict[str, Any]:
        """The artifact for `path` in `session_id`, made or retitled.

        One per file per session (`UNIQUE (session_id, path)`): publishing a
        file again renames it and moves it to the top, it does not make a
        second artifact. Who published it first stays — an upload stays an
        upload when the agent later publishes the same file.
        """
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO artifacts (id, user_id, session_id, agent_id, origin, "
            " title, path, kind, mime_type, attachment_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id, path) DO UPDATE SET "
            " title = excluded.title, kind = excluded.kind, "
            " mime_type = excluded.mime_type, updated_at = excluded.updated_at",
            (
                artifact_id, user_id, session_id, agent_id, origin, title, path,
                kind, mime_type, attachment_id, now, now,
            ),
        )
        await self.conn.commit()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} {_FROM} WHERE a.session_id = ? AND a.path = ?",  # noqa: S608
            (session_id, path),
        )
        row = await cursor.fetchone()
        assert row is not None  # written immediately above
        return _row(row)

    async def get_artifact(
        self, artifact_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """One artifact, or None — also for one that is another account's."""
        await self._ensure_connected()
        sql = f"SELECT {_COLS} {_FROM} WHERE a.id = ?"  # noqa: S608
        params: list[Any] = [artifact_id]
        if user_id is not None:
            sql += " AND a.user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return _row(row) if row else None

    async def list_artifacts(
        self,
        *,
        user_id: str | None,
        session_id: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        origin: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """The account's artifacts, newest first, narrowed by any of the
        filters the Artifacts app offers (§6.6). `query` matches the title
        and the file's path as `artifacts.display_path` shows it,
        case-insensitively."""
        await self._ensure_connected()
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("a.user_id = ?")
            params.append(user_id)
        for column, value in (
            ("a.session_id", session_id),
            ("a.agent_id", agent_id),
            ("a.kind", kind),
            ("a.origin", origin),
        ):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        if query and query.strip():
            needle = "%" + query.strip().lower().replace("\\", "\\\\").replace(
                "%", "\\%"
            ).replace("_", "\\_") + "%"
            # The path a person is shown, not the stored one: matching the
            # directories above the working directory (or an upload's storage
            # prefix) would find every artifact for a word nobody sees.
            clauses.append(
                "(LOWER(a.title) LIKE ? ESCAPE '\\' OR LOWER(" + _SHOWN_PATH + ") LIKE ? ESCAPE '\\')"
            )
            params += [needle, needle]
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cursor = await self.conn.execute(
            f"SELECT {_COLS} {_FROM}{where} "  # noqa: S608
            "ORDER BY a.updated_at DESC, a.id DESC",
            params,
        )
        return [_row(r) for r in await cursor.fetchall()]

    async def delete_artifact(self, artifact_id: str) -> bool:
        """The reference only; the file is the session's (§6.2)."""
        await self._ensure_connected()
        cursor = await self.conn.execute("DELETE FROM artifacts WHERE id = ?", (artifact_id,))
        await self.conn.commit()
        return cursor.rowcount > 0

    async def session_record(
        self, session_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """What an artifact needs to know about its session — live or
        archived: owner, agent, working directory, name. None for a session
        that is not there or not this account's."""
        await self._ensure_connected()
        sql = "SELECT id, user_id, agent_id, working_dir, name FROM sessions WHERE id = ?"
        params: list[Any] = [session_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql, params)
        r = await cursor.fetchone()
        if r is None:
            return None
        return {"id": r[0], "user_id": r[1], "agent_id": r[2], "working_dir": r[3], "name": r[4]}

    async def attachment_rows(self) -> list[tuple[str, str | None, int, list[dict[str, Any]], str | None]]:
        """`(session id, owner, seq, attachments, created_at)` for every
        message that carries an upload — what the one-time artifacts backfill
        walks (§6.2)."""
        from ..runtime import get_runtime

        await self._ensure_connected()
        out = []
        cursor = await self.conn.execute("SELECT id, user_id FROM sessions")
        for session_id, owner in await cursor.fetchall():
            for row in await get_runtime().history_read(owner, session_id):
                if row.attachments:
                    out.append(
                        (session_id, owner, row.seq, [dict(a) for a in row.attachments], row.created_at)
                    )
        return out
