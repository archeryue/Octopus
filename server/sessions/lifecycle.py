"""A session's life: create, archive, unarchive, import, delete, evict.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/plans/polish-2026-09.md §3 A1). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from ..aio import stopped_within
from ..artifacts import remove_session_stores
from ..attachments import delete_session_attachments
from ..large_prompts import delete_session_large_prompts
from ..models import MESSAGE_WINDOW, MessageContent, SessionDetail, SessionStatus
from ..runtime import get_runtime
from ..scoping import UNSCOPED
from .base import (
    _HELD_STOP_TIMEOUT,
    WITHDRAWN_SESSION_CLOSED,
    Session,
    SessionManagerBase,
    fork_info_fields,
    session_from_row,
)


class LifecycleMixin(SessionManagerBase):

    async def _owner_extra_roots(self, user_id: str | None) -> list[str]:
        """The additional paths this account may work in (§6).

        A single-box affordance: the first user develops Octopus itself at a
        path outside any workspace, and moving that repository is not something
        accounts should force. Empty for everyone in the cloud version.
        """
        if not user_id or not self.db:
            return []
        user = await self.db.get_user(user_id)
        raw = (user or {}).get("extra_roots")
        if not raw:
            return []
        try:
            roots = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        return [str(r) for r in roots] if isinstance(roots, list) else []

    async def create_session(
        self,
        agent_id: str | None,
        name: str | None = None,
        working_dir: str | None = None,
        credential_id: str | None = None,
        origin: str = "user",
        backend: str | None = None,
        parent_session_id: str | None = None,
        delegation_request: str | None = None,
        app_id: str | None = None,
    ) -> Session:
        """Create a conversation thread owned by `agent_id`.

        A session is *an instance of talking to an agent* (agent-refactor.md
        §5.2). Refuses a missing/unknown agent. `working_dir` defaults to
        `settings.default_working_dir` — agents are not path-aware. `name`
        defaults to a generated "{agent} — {timestamp}" label.

        `parent_session_id` + `delegation_request` are set together for
        agent-to-agent delegation children (agent-collaboration.md §4.1):
        the child carries a pointer back to the parent session and a
        verbatim copy of the original delegation prompt for UI display.

        `backend` defaults to the agent's own engine: a schedule's fire passed
        none and so ran Claude Code for an agent on another engine
        (harness-errors.md §4.2).
        """
        if not agent_id:
            raise ValueError("agent_id is required to create a session")
        agent = await self.db.get_agent(agent_id, user_id=UNSCOPED) if self.db else None  # unscoped: the session's owner is derived from this agent; callers resolved it through their account
        if self.db and agent is None:
            raise ValueError(f"Agent {agent_id} not found")
        if agent is not None and agent.get("archived"):
            # Archived is out of use (multi-tenancy-gaps.md S7): no new
            # conversation, from a route, a schedule or a delegation.
            raise ValueError(f"Agent {agent_id} is archived")

        backend = backend or (agent or {}).get("backend") or "claude-code"

        if not name:
            label = (agent or {}).get("name", "Agent")
            stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
            name = f"{label} — {stamp}"

        owner_id = (agent or {}).get("user_id")
        extra_roots = await self._owner_extra_roots(owner_id)
        sid = uuid.uuid4().hex[:12]
        session = Session(
            id=sid,
            name=name,
            # Confined to the owner's workspace (multi-tenancy.md §6) and frozen
            # absolute in one step: `confine` answers the resolved path, on the
            # runtime's disk, so a path that escapes is refused before it is
            # stored and the server's cwd never enters into it.
            working_dir=await get_runtime().confine(
                working_dir, owner_id, extra_roots=extra_roots
            ),
            credential_id=credential_id,
            agent_id=agent_id,
            origin=origin,
            backend=backend,
            parent_session_id=parent_session_id,
            delegation_request=delegation_request,
            app_id=app_id,
            # A conversation belongs to whoever owns the agent having it
            # (multi-tenancy.md §5). Derived rather than passed in, so every
            # path that creates a session — a route, a schedule firing, a
            # delegation, an application build — gets the owner right without
            # each of them having to remember. Before accounts exist there is
            # no owner, and `adopt_orphan_rows` settles that at upgrade.
            user_id=owner_id,
        )
        self.sessions[sid] = session
        if self.db:
            await self.db.save_session(
                session_id=session.id,
                name=session.name,
                working_dir=session.working_dir,
                created_at=session.created_at,
                claude_session_id=session.claude_session_id,
                credential_id=session.credential_id,
                agent_id=session.agent_id,
                origin=session.origin,
                backend=session.backend,
                parent_session_id=session.parent_session_id,
                delegation_request=session.delegation_request,
                app_id=session.app_id,
                user_id=session.user_id,
            )
        # A schedule, a Channel or another agent may have started it: every
        # open tab lists it now, not when it next reloads.
        await self._broadcast(
            {"type": "session_created", "session_id": session.id}, user_id=session.user_id
        )
        return session

    async def import_session(
        self,
        name: str,
        working_dir: str | None = None,
        claude_session_id: str | None = None,
        credential_id: str | None = None,
        messages: list[MessageContent] | None = None,
        agent_id: str | None = None,
        origin: str = "user",
        backend: str = "claude-code",
    ) -> Session:
        agent = await self.db.get_agent(agent_id, user_id=UNSCOPED) if (self.db and agent_id) else None  # unscoped: as create_session: the owner comes from this agent
        owner_id = (agent or {}).get("user_id")
        extra_roots = await self._owner_extra_roots(owner_id)
        sid = uuid.uuid4().hex[:12]
        session = Session(
            id=sid,
            name=name,
            working_dir=await get_runtime().confine(
                working_dir, owner_id, extra_roots=extra_roots
            ),
            claude_session_id=claude_session_id,
            credential_id=credential_id,
            agent_id=agent_id,
            origin=origin,
            backend=backend,
            # As in `create_session`: an imported transcript belongs to whoever
            # owns the agent it is imported under.
            user_id=owner_id,
        )
        self.sessions[sid] = session
        if self.db:
            await self.db.save_session(
                session_id=session.id,
                name=session.name,
                working_dir=session.working_dir,
                created_at=session.created_at,
                claude_session_id=session.claude_session_id,
                credential_id=session.credential_id,
                agent_id=session.agent_id,
                origin=session.origin,
                backend=session.backend,
                user_id=session.user_id,
            )
        if messages:
            for msg in messages:
                await self._persist_message(session, msg)
            if self.db:
                await self.db.flush()
        return session

    async def archive_session(
        self, session_id: str, *, replace: bool = True
    ) -> Session | None:
        """Hide the current session and return a fresh one with the same
        name and working_dir, on its agent's engine as it is now (and the old
        credential, while that is the same engine).

        `replace=False` is the sidebar's archive button (sidebar-pins.md §6):
        the session is put away and nothing takes its place, so this returns
        None. A schedule that was set up from it then fires into throwaway
        sessions — there is no successor thread for it to follow.

        The old session row stays in the DB (with `archived = 1`) so the
        message history isn't lost — it just disappears from the default
        sessions list. The new session starts with no `claude_session_id`
        so the CLI begins a clean conversation, under the same agent.

        Schedules are owned by the *Agent* now, not the session, so there
        is nothing to repoint (agent-refactor.md §5.2).

        If the old session has a running turn, it's interrupted first.
        """
        old = self.sessions.get(session_id)
        if old is None:
            raise ValueError(f"Session {session_id} not found")

        # Stop the live work, if any, before yanking the in-memory state.
        if old._inner_task and not old._inner_task.done():
            old._inner_task.cancel()
        if old._active_task and not old._active_task.done():
            old._active_task.cancel()
        if old._backend:
            await stopped_within(
                old._backend.stop(), f"session {old.id} backend", timeout=_HELD_STOP_TIMEOUT
            )
            self._forget_backend(old)
        old._pending_queue.clear()
        await self._withdraw_questions(old, WITHDRAWN_SESSION_CLOSED)

        # Mark the DB row archived; drop it from the in-memory dict so
        # subsequent list/get calls don't surface it.
        if self.db:
            await self.db.update_session_field(session_id, archived=True)
        self.sessions.pop(session_id, None)

        if not replace:
            await self._broadcast(
                {
                    "type": "session_archived",
                    "old_session_id": old.id,
                    "new_session_id": None,
                    "name": old.name,
                },
                user_id=old.user_id,
            )
            return None

        # New session inherits agent / name / working_dir / origin but starts
        # with no claude_session_id (fresh conversation). A fresh conversation
        # carries no CLI history, so nothing holds it to the engine the old one
        # ran on: it is the agent's conversation as the agent is *now*, on the
        # agent's engine (harness-errors.md §4.2). The old credential goes with
        # it only on the same engine; across engines the successor inherits its
        # agent's, as any new conversation does.
        agent_id = old.agent_id
        agent: dict | None = None
        if agent_id is None and self.db:
            # The *owner's* Default Agent: unscoped, this is the first account's,
            # and the successor would be created in somebody else's account.
            agent = await self.db.ensure_system_agent(old.user_id)
            agent_id = agent["id"]
        elif self.db:
            agent = await self.db.get_agent(agent_id, user_id=UNSCOPED)  # unscoped: the agent of a session this manager already holds
        backend = (agent or {}).get("backend") or old.backend
        new = await self.create_session(
            agent_id=agent_id,
            name=old.name,
            working_dir=old.working_dir,
            credential_id=old.credential_id if backend == old.backend else None,
            origin=old.origin,
            backend=backend,
        )

        # Schedules are agent-owned, so ownership needs no repoint.
        # But a schedule created from this session (origin_session_id == old.id)
        # should follow the live successor thread, otherwise its runs fall back
        # to throwaway sessions. Move them onto `new`, then re-register the live
        # jobs so the next fire targets the successor, not the archived
        # session.
        if self.db:
            repointed = await self.db.repoint_schedules_origin(old.id, new.id)
            if self._schedule_runner is not None:
                for row in repointed:
                    await self._schedule_runner.reschedule(row)

        await self._broadcast(
            {
                "type": "session_archived",
                "old_session_id": old.id,
                "new_session_id": new.id,
                "name": new.name,
            },
            user_id=old.user_id,
        )
        return new

    async def auto_archive_scheduled_session(self, session_id: str) -> bool:
        """Hide a finished transient session (schedule or delegation
        child) once it goes idle. agent-refactor.md §5.6 + agent-
        collaboration.md §5.2.

        Unlike `archive_session`, no replacement thread is created — the
        next fire (schedule) or delegation request materializes its own
        fresh session under the agent. No-op if the session is gone,
        not auto-archivable by origin, or still running. Returns True
        if it archived.

        The function name is kept (rather than renamed) because it's
        referenced from main.py / scheduler.py; the behaviour
        generalises while the call sites stay stable.
        """
        session = self.sessions.get(session_id)
        if (
            session is None
            or session.origin not in self._AUTO_ARCHIVE_ELIGIBLE
        ):
            return False
        working = session._active_task
        if working and not working.done() and working is not asyncio.current_task():
            return False  # still working — don't yank it
        if session._pending_queue:
            return False  # something arrived as it finished
        # Out of the live map first: a message that arrives during the write
        # below is then refused, not queued behind a turn that will never run.
        self.sessions.pop(session_id, None)
        self._archiving[session_id] = gone = asyncio.Event()
        try:
            if self.db:
                await self.db.update_session_field(session_id, archived=True)
            await self._broadcast(
                {
                    "type": "session_archived",
                    "old_session_id": session_id,
                    "new_session_id": None,
                    "name": session.name,
                },
                user_id=session.user_id,
            )
            # The CLI process held for a next turn. Out of the live map the
            # reaper cannot see it, so nobody else would ever stop it.
            backend = session._backend
            self._forget_backend(session)
            if backend is not None:
                await stopped_within(
                    backend.stop(), f"session {session_id} backend", timeout=_HELD_STOP_TIMEOUT
                )
        finally:
            del self._archiving[session_id]
            gone.set()
        return True

    async def archive_when_idle(
        self, session_id: str, still: Callable[[], Awaitable[bool]]
    ) -> None:
        """Put a finished session away: now, or as soon as it stops.

        An answer is known to be final *inside* the turn that ends it, while
        the session is still winding down, so archiving there and then always
        found it busy and left it open. That is how finished delegations piled
        up until the next restart. `still` is asked again each time its queue
        runs dry, so one with a background task to come goes after that.
        """
        session = self.sessions.get(session_id)
        if session is None:
            return
        session._archive_check = still
        if session._active_task and not session._active_task.done():
            return
        if await still():
            await self.auto_archive_scheduled_session(session_id)

    async def evict_agent_sessions(self, agent_id: str) -> list[str]:
        """Drop all live sessions owned by an agent from the in-memory map
        (used when the agent is archived — the DB rows are already flagged
        archived by `db.archive_agent`). Stops any running turn first.
        Returns the evicted session ids.
        """
        evicted: list[str] = []
        for sid, session in list(self.sessions.items()):
            if session.agent_id != agent_id:
                continue
            if session._inner_task and not session._inner_task.done():
                session._inner_task.cancel()
            if session._active_task and not session._active_task.done():
                session._active_task.cancel()
            if session._backend:
                await stopped_within(
                    session._backend.stop(),
                    f"session {session.id} backend",
                    timeout=_HELD_STOP_TIMEOUT,
                )
                self._forget_backend(session)
            session._pending_queue.clear()
            await self._withdraw_questions(session, WITHDRAWN_SESSION_CLOSED)
            self.sessions.pop(sid, None)
            evicted.append(sid)
            await self._broadcast(
                {
                    "type": "session_archived",
                    "old_session_id": sid,
                    "new_session_id": None,
                    "name": session.name,
                },
                user_id=session.user_id,
            )
        return evicted

    async def list_archived_sessions(
        self, user_id: str | None
    ) -> list[dict[str, Any]]:
        """Return SessionInfo-shaped dicts for every archived DB row.

        Pulled lazily from the DB (archived sessions aren't kept in the
        in-memory `self.sessions` map), so the owner filter is the database's
        job here rather than `list_sessions`'. Caller turns them into Pydantic
        models for the response.
        """
        if self.db is None:
            return []
        rows = await self.db.load_sessions(include_archived=True, user_id=user_id)
        out: list[dict[str, Any]] = []
        for row in rows:
            if not row["archived"]:
                continue
            count = await self.db.count_messages(row["id"])
            out.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "working_dir": row["working_dir"],
                    "status": SessionStatus.idle.value,
                    "created_at": row["created_at"],
                    "message_count": count,
                    "claude_session_id": row["claude_session_id"],
                    "credential_id": row.get("credential_id"),
                    "agent_id": row.get("agent_id"),
                    "origin": row.get("origin") or "user",
                    "backend": row.get("backend") or "claude-code",
                    "parent_session_id": row.get("parent_session_id"),
                    "delegation_request": row.get("delegation_request"),
                    "archived": True,
                    **fork_info_fields(
                        backend=row.get("backend") or "claude-code",
                        forked_from_session_id=row.get("forked_from_session_id"),
                        fork_after_seq=row.get("fork_after_seq"),
                        fork_metadata=row.get("fork_metadata"),
                        fork_revert_record=row.get("fork_revert_record"),
                    ),
                }
            )
        return out

    async def load_archived_session_detail(
        self, session_id: str, user_id: str | None
    ) -> SessionDetail | None:
        """Read full message history for an archived session straight
        from the DB. Returns None if the id isn't an archived row — or isn't
        one of `user_id`'s, which a caller must not be able to tell apart.
        """
        if self.db is None:
            return None
        rows = await self.db.load_sessions(include_archived=True, user_id=user_id)
        match = next(
            (
                r
                for r in rows
                if r["id"] == session_id and (r["archived"] or session_id in self._archiving)
            ),
            None,
        )
        if match is None:
            return None
        # Windowed like a live open, and counted separately: `len(messages)`
        # stopped being the message count once a window is all we fetch
        # (polish-2026-09.md §4 B2).
        messages_raw = await self.db.load_messages(
            session_id, limit=MESSAGE_WINDOW, newest_first=True
        )
        messages = [MessageContent(**m) for m in messages_raw]
        total = await self.db.count_messages(session_id)
        oldest = messages[0].seq if messages else None
        return SessionDetail(
            id=match["id"],
            name=match["name"],
            working_dir=match["working_dir"],
            status=SessionStatus.idle,
            created_at=match["created_at"],
            message_count=total,
            claude_session_id=match["claude_session_id"],
            credential_id=match.get("credential_id"),
            agent_id=match.get("agent_id"),
            origin=match.get("origin") or "user",
            backend=match.get("backend") or "claude-code",
            parent_session_id=match.get("parent_session_id"),
            delegation_request=match.get("delegation_request"),
            **fork_info_fields(
                backend=match.get("backend") or "claude-code",
                forked_from_session_id=match.get("forked_from_session_id"),
                fork_after_seq=match.get("fork_after_seq"),
                fork_metadata=match.get("fork_metadata"),
                fork_revert_record=match.get("fork_revert_record"),
            ),
            archived=True,
            messages=messages,
            pending_queue=[],
            pending_questions=[],
            oldest_loaded_seq=oldest,
            has_more_messages=bool(oldest),
            next_message_seq=total,
        )

    async def unarchive_session(
        self, session_id: str, user_id: str | None
    ) -> Session:
        """Flip archived=0 in the DB and reload the row into memory.

        Refuses unknown / non-archived ids with ValueError — and an id that
        belongs to another account is one of those, indistinguishably, which is
        what keeps a 404 from confirming it exists.
        """
        if self.db is None:
            raise ValueError("DB not initialized")
        leaving = self._archiving.get(session_id)
        if leaving is not None:
            await leaving.wait()
        rows = await self.db.load_sessions(include_archived=True, user_id=user_id)
        match = next(
            (r for r in rows if r["id"] == session_id and r["archived"]), None
        )
        if match is None:
            raise ValueError(f"Archived session {session_id} not found")
        await self.db.update_session_field(session_id, archived=False)
        # Reload into the in-memory map so writes (sendMessage etc.)
        # immediately route to this session.
        session = session_from_row(match)
        session._message_count = await self.db.count_messages(session.id)
        self.sessions[session.id] = session
        await self._broadcast(
            {
                "type": "session_unarchived",
                "session_id": session.id,
                "name": session.name,
            }
        )
        return session

    async def delete_session(self, session_id: str) -> bool:
        session = self.sessions.pop(session_id, None)
        if session is None:
            return False
        session._pending_queue.clear()
        await self._withdraw_questions(session, WITHDRAWN_SESSION_CLOSED)
        if session._inner_task and not session._inner_task.done():
            session._inner_task.cancel()
        if session._active_task and not session._active_task.done():
            session._active_task.cancel()
        if session._backend:
            await stopped_within(
                session._backend.stop(), f"session {session.id} backend"
            )
        # Blit attachment files into descendant forks BEFORE removing this
        # session's dir, so the read-time fallback stays valid (§5.5). Done
        # before the DB delete so the descendant message rows are still
        # readable for their attachment references.
        await self._blit_attachments_to_descendant_forks(session_id, session.user_id)
        if self.db:
            # Its artifacts' kept versions and thumbnails, while their rows
            # still say which (they cascade with the session's).
            await remove_session_stores(self.db, session.user_id, session_id)
            await self.db.delete_session(session_id)
        # Best-effort: wipe any uploaded files for this session. We do
        # this after the DB delete so the FK cascade has already removed
        # message rows pointing at them — if the removal fails, the session
        # row is still gone, which is the user-visible expectation.
        await delete_session_attachments(session.user_id, session_id)
        await delete_session_large_prompts(session.user_id, session_id)
        await self.turn_watch.closed(session_id)
        return True
