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
    "s.name, s.working_dir, g.name, "
    "COALESCE(vc.n, 0), COALESCE(vc.cnt, 0), lv.size, lv.mtime"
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
# The newest version's number, how many there are, and what the working file
# was when the newest was kept (artifacts-gallery-and-versions.md §3.2).
_FROM = (
    "FROM artifacts a "
    "LEFT JOIN sessions s ON s.id = a.session_id "
    "LEFT JOIN agents g ON g.id = a.agent_id "
    "LEFT JOIN (SELECT artifact_id, MAX(n) AS n, COUNT(*) AS cnt "
    "           FROM artifact_versions GROUP BY artifact_id) vc ON vc.artifact_id = a.id "
    "LEFT JOIN artifact_versions lv ON lv.artifact_id = a.id AND lv.n = vc.n"
)

_VERSION_COLS = "artifact_id, n, user_id, origin, sha256, size, mtime, stored_path, created_at"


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
        "version": r[15],
        "versions": r[16],
        "version_size": r[17],
        "version_mtime": r[18],
    }


def _version(r: Any) -> dict[str, Any]:
    return {
        "artifact_id": r[0],
        "n": r[1],
        "user_id": r[2],
        "origin": r[3],
        "sha256": r[4],
        "size": r[5],
        "mtime": r[6],
        "stored_path": r[7],
        "created_at": r[8],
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

    # ------------------------------------------------------------ versions

    async def add_artifact_version(
        self,
        *,
        artifact_id: str,
        user_id: str | None,
        origin: str,
        sha256: str,
        size: int,
        mtime: float,
        stored_path: str | None,
        created_at: str,
    ) -> int:
        """Version n+1 of the artifact (§3.1), its number chosen inside the
        INSERT so two publishes at once cannot take the same one. Moves the
        artifact to the top of the list, as a publish does."""
        await self._ensure_connected()
        # Executed and read to the end as ONE job on the connection's thread.
        # An INSERT … RETURNING is a write still in progress until its rows
        # are consumed; `execute` and `fetchall` as two awaits leave a gap in
        # which another request's commit runs on this shared connection and
        # fails with "SQL statements in progress".
        rows = list(
            await self.conn.execute_fetchall(
                "INSERT INTO artifact_versions "
                " (artifact_id, n, user_id, origin, sha256, size, mtime, stored_path, created_at) "
                "SELECT ?, COALESCE(MAX(n), 0) + 1, ?, ?, ?, ?, ?, ?, ? "
                "FROM artifact_versions WHERE artifact_id = ? "
                "RETURNING n",
                (artifact_id, user_id, origin, sha256, size, mtime, stored_path, created_at, artifact_id),
            )
        )
        assert len(rows) == 1  # INSERT … RETURNING answers the one row it made
        row = rows[0]
        await self.conn.execute(
            "UPDATE artifacts SET updated_at = ? WHERE id = ? AND updated_at < ?",
            (created_at, artifact_id, created_at),
        )
        await self.conn.commit()
        return int(row[0])

    async def set_artifact_version_path(
        self, artifact_id: str, n: int, stored_path: str | None
    ) -> None:
        """Where version n's bytes are — set once they are written, or cleared
        when they age out (§3.2)."""
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE artifact_versions SET stored_path = ? WHERE artifact_id = ? AND n = ?",
            (stored_path, artifact_id, n),
        )
        await self.conn.commit()

    async def set_artifact_version_stat(
        self, artifact_id: str, n: int, size: int, mtime: float
    ) -> None:
        """What the working file was when version n was last confirmed to hold
        its bytes — a re-publish of the same bytes (§3.2)."""
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE artifact_versions SET size = ?, mtime = ? WHERE artifact_id = ? AND n = ?",
            (size, mtime, artifact_id, n),
        )
        await self.conn.commit()

    async def list_artifact_versions(self, artifact_id: str) -> list[dict[str, Any]]:
        """Every version of one artifact, newest first."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_VERSION_COLS} FROM artifact_versions "  # noqa: S608
            "WHERE artifact_id = ? ORDER BY n DESC",
            (artifact_id,),
        )
        return [_version(r) for r in await cursor.fetchall()]

    async def get_artifact_version(self, artifact_id: str, n: int) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_VERSION_COLS} FROM artifact_versions "  # noqa: S608
            "WHERE artifact_id = ? AND n = ?",
            (artifact_id, n),
        )
        r = await cursor.fetchone()
        return _version(r) if r else None

    async def artifacts_without_versions(self) -> list[dict[str, Any]]:
        """Every artifact, in every account, that has no version yet — what
        the one-time step of §3.2 gives a version 1."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_COLS} {_FROM} WHERE vc.n IS NULL ORDER BY a.created_at"  # noqa: S608
        )
        return [_row(r) for r in await cursor.fetchall()]

    async def set_artifact_times(self, artifact_id: str, created_at: str, updated_at: str) -> None:
        """The dates repair of §6 — an upload dated by its file, not by the
        moment it was backfilled."""
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE artifacts SET created_at = ?, updated_at = ? WHERE id = ?",
            (created_at, updated_at, artifact_id),
        )
        await self.conn.commit()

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
