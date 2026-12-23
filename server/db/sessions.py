"""Sessions, their messages, and the fork graph.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

from typing import Any

from .history import HistoryMixin


class SessionsMixin(HistoryMixin):

    async def save_session(
        self,
        session_id: str,
        name: str,
        working_dir: str,
        created_at: str,
        claude_session_id: str | None = None,
        credential_id: str | None = None,
        agent_id: str | None = None,
        origin: str = "user",
        backend: str = "claude-code",
        parent_session_id: str | None = None,
        delegation_request: str | None = None,
        *, user_id: str | None,
        app_id: str | None = None,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO sessions "
            "(id, name, working_dir, created_at, claude_session_id, "
            " credential_id, agent_id, origin, backend, "
            " parent_session_id, delegation_request, app_id, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                name,
                working_dir,
                created_at,
                claude_session_id,
                credential_id,
                agent_id,
                origin,
                backend,
                parent_session_id,
                delegation_request,
                app_id,
                user_id,
            ),
        )
        await self.conn.commit()

    async def delete_session(self, session_id: str) -> None:
        """The row and its history. History first, while the row still names
        the owner whose runtime holds it."""
        await self._ensure_connected()
        await self.delete_history(session_id)
        await self.conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        await self.conn.commit()
        self._owners.pop(session_id, None)

    async def create_fork_session(
        self,
        *,
        fork_id: str,
        name: str,
        working_dir: str,
        created_at: str,
        parent_id: str,
        backend: str,
        model: str | None = None,
        user_id: str | None,
        agent_id: str | None,
        credential_id: str | None,
        resume_id: str | None,
        fork_after_seq: int,
        fork_metadata: str | None = None,
    ) -> None:
        """The DB-only half of the fork saga (session-rewind.md §5.1 step
        5): INSERT the fork `sessions` row (origin='fork',
        fork_status='initializing', pre-minted resume id) and copy the
        parent's history with ``seq <= fork_after_seq`` — verbatim,
        including their git anchors. For M=0 (`fork_after_seq == -1`) the SELECT
        matches nothing. `fork_metadata` is written at INSERT (not deferred) so a
        /fork duplicate's cleanup-credential pin survives a prepare failure
        (session-fork.md). No FS, no git, no shell here — a clean rollback
        unit: the two writes are wrapped so a failed message-copy rolls back the
        row insert rather than leaving an open transaction a later commit would
        flush (Vera review SHOULD-FIX #1)."""
        await self._ensure_connected()
        try:
            await self.conn.execute(
                "INSERT INTO sessions "
                "(id, name, working_dir, created_at, claude_session_id, "
                " credential_id, agent_id, origin, backend, model, user_id, "
                " forked_from_session_id, fork_after_seq, fork_needs_replay, "
                " fork_status, fork_metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'fork', ?, ?, ?, ?, ?, 0, "
                " 'initializing', ?)",
                (
                    fork_id, name, working_dir, created_at, resume_id,
                    credential_id, agent_id, backend, model, user_id, parent_id,
                    fork_after_seq, fork_metadata,
                ),
            )
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise
        # The parent's prefix, into the fork, in the owner's runtime
        # (runtime-providers.md §14). After the row, so the copy has an owner;
        # undone with the row if it fails, so a failed fork leaves neither.
        try:
            await self.copy_history(parent_id, fork_id, max_seq=fork_after_seq)
        except BaseException:
            await self.delete_history(fork_id)
            await self.conn.execute("DELETE FROM sessions WHERE id = ?", (fork_id,))
            await self.conn.commit()
            raise

    # Rows come back as plain tuples and are mapped by POSITION in
    # `_session_row`, so a new column goes on the END of this list. Inserting
    # one in the middle silently shifts every field after it — `fork_metadata`
    # starts reading as an integer and sessions come back with the wrong parent.
    _SESSION_SELECT = (
        "SELECT id, name, working_dir, created_at, claude_session_id, "
        "credential_id, archived, agent_id, origin, backend, "
        "parent_session_id, delegation_request, forked_from_session_id, "
        "fork_after_seq, fork_needs_replay, fork_metadata, "
        "fork_revert_record, fork_status, app_id, model, user_id, "
        "engine_moved_from "
        "FROM sessions"
    )

    @staticmethod
    def _session_row(row: Any) -> dict[str, Any]:
        return {
            "id": row[0],
            "name": row[1],
            "working_dir": row[2],
            "created_at": row[3],
            "claude_session_id": row[4],
            "credential_id": row[5],
            "archived": bool(row[6]),
            "agent_id": row[7],
            "origin": row[8] or "user",
            "backend": row[9] or "claude-code",
            "parent_session_id": row[10],
            "delegation_request": row[11],
            "forked_from_session_id": row[12],
            "fork_after_seq": row[13],
            "fork_needs_replay": bool(row[14]),
            "fork_metadata": row[15],
            "fork_revert_record": row[16],
            "fork_status": row[17],
            "app_id": row[18],
            "model": row[19],
            "user_id": row[20],
            "engine_moved_from": row[21],
        }

    async def load_sessions(
        self, *, include_archived: bool = False, user_id: str | None
    ) -> list[dict[str, Any]]:
        """Every session row, or only one account's (multi-tenancy.md §5).

        `user_id=None` is "no scoping asked for" — the boot-time load, which
        builds the whole in-memory map, and the recovery sweeps. An *archived*
        row is only ever read from here, so this is where its owner is checked
        too; the live ones are filtered in memory by `list_sessions`.
        """
        await self._ensure_connected()
        query = self._SESSION_SELECT
        clauses = [] if include_archived else ["archived = 0"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        cursor = await self.conn.execute(query, params)
        return [self._session_row(row) for row in await cursor.fetchall()]

    async def delegation_children(self, parent_session_id: str) -> list[dict[str, Any]]:
        """The sessions a session asked other agents to work in
        (`origin = 'delegation'`), live or archived, oldest first — the
        durable half of a delegation, which outlives the process's registry
        (agent-collaboration.md §5.6)."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            self._SESSION_SELECT
            + " WHERE parent_session_id = ? AND origin = 'delegation' ORDER BY created_at",
            (parent_session_id,),
        )
        return [self._session_row(row) for row in await cursor.fetchall()]

    async def get_session_row(self, session_id: str) -> dict[str, Any] | None:
        """One session row, live or archived, whoever owns it — the caller
        checks the owner (it is on the row)."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            self._SESSION_SELECT + " WHERE id = ?", (session_id,)
        )
        row = await cursor.fetchone()
        return self._session_row(row) if row else None

    async def clear_credential_from_sessions(self, credential_id: str) -> list[str]:
        """Unbind a credential from every session that pins it, returning the
        session ids changed.

        `sessions.credential_id` predates foreign keys on that table (it was
        added by a plain ALTER), so deleting a credential used to leave live
        sessions pointing at a row that no longer exists — they'd silently stop
        using the auth the user intended and couldn't be repointed, because a
        session's credential was only settable at creation. Clearing it makes
        them fall back to the agent's credential (or the CLI's own login),
        which is what the FK on `agents.credential_id` already does for agents.
        """
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id FROM sessions WHERE credential_id = ?", (credential_id,)
        )
        ids = [row[0] for row in await cursor.fetchall()]
        if ids:
            await self.conn.execute(
                "UPDATE sessions SET credential_id = NULL WHERE credential_id = ?",
                (credential_id,),
            )
            await self.conn.commit()
        return ids

    async def load_incomplete_forks(self) -> list[dict[str, Any]]:
        """Fork rows whose §5.1 saga didn't reach 'ready' — startup recovery
        dispatches on `fork_status` (session-rewind.md §5.6.7). The
        resume id rides in `claude_session_id` (the pre-minted handle stored in
        the saga's step-5 INSERT)."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id, forked_from_session_id, working_dir, backend, "
            "claude_session_id, fork_status, fork_revert_record, credential_id, "
            "agent_id, fork_metadata, user_id "
            "FROM sessions WHERE origin = 'fork' AND fork_status IN "
            "('initializing', 'reverting')"
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": r[0],
                "forked_from_session_id": r[1],
                "working_dir": r[2],
                "backend": r[3] or "claude-code",
                "resume_id": r[4],
                "fork_status": r[5],
                "fork_revert_record": r[6],
                "credential_id": r[7],
                "agent_id": r[8],
                "fork_metadata": r[9],
                "user_id": r[10],
            }
            for r in rows
        ]

    async def update_session_field(self, session_id: str, **fields: Any) -> None:
        await self._ensure_connected()
        allowed = {
            "name",
            "working_dir",
            "claude_session_id",
            "credential_id",
            "archived",
            "agent_id",
            "origin",
            "backend",
            # Fork columns (session-rewind.md §4). fork_metadata is
            # nullable+clearable (set to None to clear after first turn);
            # the others are written across the §5.1 saga.
            "forked_from_session_id",
            "fork_after_seq",
            "fork_needs_replay",
            "fork_metadata",
            "fork_revert_record",
            "fork_status",
            # `/model`'s per-session override (composer-and-time.md); NULL is
            # "back to the agent's model".
            "model",
            # harness-errors.md §4.3: set when a conversation moves engine,
            # cleared by the first result on the new one.
            "engine_moved_from",
        }
        # Columns that must be writable to NULL. `fork_metadata` clears after
        # the fork's first result; `claude_session_id` must be clearable so a
        # HISTORY_REPLAY fork (Codex) can overwrite the pre-minted resume_id
        # hint with NULL post-prepare_fork — otherwise a restart before the
        # first turn reloads the bogus hint and spawns `codex resume <bogus>`
        # (Vera review BLOCKING #1). `model` and `credential_id` clear to
        # "the agent's" — the PATCH route offers both. Other columns omitted by
        # the caller are left untouched.
        #
        # A field this cannot write is an error, not a no-op. It used to skip
        # them, which is how `/model` was never saved: the route set the field,
        # this dropped it without a word, and the override held only until the
        # next restart.
        nullable = {
            "fork_metadata", "claude_session_id", "model", "credential_id", "engine_moved_from",
        }
        bool_fields = {"archived", "fork_needs_replay"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"update_session_field cannot write {sorted(unknown)}")
        not_null = sorted(k for k, v in fields.items() if v is None and k not in nullable)
        if not_null:
            raise ValueError(f"update_session_field cannot set {not_null} to NULL")
        updates: dict[str, Any] = {
            k: int(bool(v)) if k in bool_fields else v for k, v in fields.items()
        }
        if not updates:
            return
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [session_id]
        await self.conn.execute(
            f"UPDATE sessions SET {set_clause} WHERE id = ?",
            values,
        )
        await self.conn.commit()

    async def count_active_sessions_for_agent(self, agent_id: str) -> int:
        return await self._count(
            "SELECT COUNT(*) FROM sessions WHERE agent_id = ? AND archived = 0",
            (agent_id,),
        )

    async def count_sessions_for_agent(self, agent_id: str) -> int:
        return await self._count(
            "SELECT COUNT(*) FROM sessions WHERE agent_id = ?",
            (agent_id,),
        )

    async def list_bg_tasks_for_session(
        self, session_id: str, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {self._BG_TASK_COLS} FROM bg_tasks "
            "WHERE session_id = ? ORDER BY started_at DESC LIMIT ?",
            (session_id, limit),
        )
        rows = await cursor.fetchall()
        return [self._row_to_bg_task(r) for r in rows]

    async def get_applications_for_session(
        self, session_id: str
    ) -> list[dict[str, Any]]:
        """Every application whose build session is `session_id`. A list (not a
        single row) because nothing stops two applications from being built in
        the same conversation if a future flow wires it that way."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {self._APPLICATION_COLS} FROM applications "
            "WHERE session_id = ?",
            (session_id,),
        )
        rows = await cursor.fetchall()
        return [self._row_to_application(r) for r in rows]
