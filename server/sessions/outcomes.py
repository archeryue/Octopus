"""Turning a failed turn into something the user can act on.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/plans/polish-2026-09.md §3 A1). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..config import settings
from ..harness import HarnessRun, backend_display_name
from ..models import MessageContent, MessageRole
from ..oauth_errors import RefreshErrorCode
from .base import (
    Session,
    SessionManagerBase,
    logger,
)


class OutcomesMixin(SessionManagerBase):

    def _start_turn_watchdog(
        self, backend: HarnessRun, state: dict[str, Any]
    ) -> asyncio.Task | None:
        """Stop `backend` if the turn goes silent for `turn_idle_timeout_seconds`
        or runs past `turn_max_seconds` (turn-safety.md §3). Returns the watchdog
        task (or None if both checks are disabled). On a trip it records
        `state["tripped"] = (reason, limit)` and calls `backend.stop()`, which
        emits the stream-end sentinel so the run loop unblocks cleanly — no
        generator cancellation. `state["last"]` is the caller-updated last-event
        timestamp."""
        idle = settings.turn_idle_timeout_seconds
        overall = settings.turn_max_seconds
        if idle <= 0 and overall <= 0:
            return None
        limits = [x for x in (idle, overall) if x and x > 0]
        tick = min(5.0, max(0.05, min(limits) / 4))
        started = time.monotonic()

        async def _run() -> None:
            while True:
                await asyncio.sleep(tick)
                now = time.monotonic()
                if idle > 0 and now - state["last"] > idle:
                    state["tripped"] = ("idle", idle)
                elif overall > 0 and now - started > overall:
                    state["tripped"] = ("overall", overall)
                else:
                    continue
                logger.warning(
                    "Session turn watchdog tripped (%s); stopping backend",
                    state["tripped"][0],
                )
                try:
                    await backend.stop()
                except Exception:
                    logger.exception("watchdog backend.stop() failed")
                return

        return asyncio.create_task(_run())

    async def _surface_turn_timeout(
        self, session: Session, *, reason: str, limit: int, backend: str
    ) -> dict[str, Any]:
        """Persist + return the error for a watchdog-stopped turn
        (turn-safety.md §3)."""
        display = backend_display_name(backend)
        if reason == "idle":
            human = (
                f"This turn was stopped after {limit}s with no activity from "
                f"{display} — it looked wedged (e.g. a tool or sub-task that "
                "never returned). Nothing was lost; try again, and consider "
                "narrowing the task."
            )
        else:
            human = (
                f"This turn hit the {limit}s maximum duration and was stopped. "
                "Try again or break the work into smaller steps."
            )
        seq = await self._persist_message(
            session,
            MessageContent(
                role=MessageRole.system, type="error", content=human, is_error=True
            ),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "turn_timeout",
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _surface_auth_expiry(
        self, session: Session, *, cred_id: str | None, backend: str, words: str
    ) -> dict[str, Any]:
        """Flag the bound credential needs_reconnect (if any) and build the
        re-authorize chat event for a mid-turn 401 (harness-credential-reauth.md
        §4). Persists a human-readable system error so it survives reload; the
        returned WS event additionally carries `code`/`credential_id`/`backend`
        so the client can refresh the sidebar and light up the re-auth badge.

        A credential for a *different* backend is not flagged: the CLI that
        rejected it was never going to accept it, and marking it dead took a
        working Codex sign-in out of use because a Claude turn had been handed
        it (harness-errors.md §4).
        """
        label: str | None = None
        row = None
        if cred_id is not None and self.db:
            row = await self.db.get_credential(cred_id, user_id=session.user_id)
        if row is not None and row.get("backend") not in (None, backend):
            logger.warning(
                "Session %s: %s rejected credential %s, which is for %s; "
                "not flagging it", session.id, backend, cred_id, row.get("backend"),
            )
            cred_id = None
        if cred_id is not None:
            await self._mark_needs_reconnect(
                cred_id, RefreshErrorCode.invalid_credentials
            )
            if row:
                label = row.get("label")
        display = backend_display_name(backend)
        if cred_id is not None:
            quoted = f" “{label}”" if label else ""
            human = (
                f"Authentication failed (401) for the {display} credential"
                f"{quoted}. Its sign-in has expired or been revoked — "
                "re-authorize it on the Engines page (Manage, in the sidebar), then "
                "resend your message."
            )
        else:
            human = await self._no_credential_words(session, backend, display)
        human += _in_their_words(words)
        seq = await self._persist_message(
            session,
            MessageContent(
                role=MessageRole.system, type="error", content=human, is_error=True
            ),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "auth_expired",
            "credential_id": cred_id,
            "backend": backend,
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _surface_unusable_credential(
        self, session: Session, *, cred_id: str | None, backend: str, problem: str
    ) -> dict[str, Any]:
        """The turn's named sign-in cannot be used: say which and why, before
        anything is started (durable-sign-ins.md §3). Persisted, so a reload
        shows it; the event carries `code`/`credential_id` so the client lights
        up the re-authorize badge."""
        human = f"{problem} Then resend your message."
        seq = await self._persist_message(
            session,
            MessageContent(role=MessageRole.system, type="error", content=human, is_error=True),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "auth_expired",
            "credential_id": cred_id,
            "backend": backend,
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _no_credential_words(
        self, session: Session, backend: str, display: str
    ) -> str:
        """Why a turn that ran on no credential was refused, said as it is
        (harness-errors.md §4.1). It used to say the CLI's own sign-in "has
        expired", which sent the person to re-authorize something that never
        existed: in a container the CLI has no sign-in of its own, and the
        usual reason there was none is that the session's agent had moved to
        another backend and taken its credential with it."""
        agent = (
            await self.db.get_agent(session.agent_id, user_id=session.user_id)
            if self.db and session.agent_id
            else None
        )
        agent_backend = (agent or {}).get("backend") or "claude-code"
        if agent is not None and agent_backend != backend:
            name = agent.get("name") or "its agent"
            return (
                f"Authentication failed (401) for {display}. This conversation "
                f"runs on {display}, but {name} now uses "
                f"{backend_display_name(agent_backend)}, so it has no {display} "
                "credential to run on. Choose one for it from the credential in "
                f"the conversation's header, or start a new conversation with "
                f"{name}."
            )
        return (
            f"Authentication failed (401) for {display}. No {display} "
            "credential is set on this conversation or its agent, and the "
            "CLI's own sign-in was refused. Sign in under Harness, choose that "
            "credential for the agent or this conversation, then resend your "
            "message."
        )

    async def _surface_stale_session(
        self, session: Session, *, backend: str, replayed: int = 0, omitted: int = 0
    ) -> dict[str, Any]:
        """Persist + return the marker for a dropped resume id.

        Worth saying out loud rather than hiding: the engine lost its copy of
        the conversation, and what it sees this turn is a replay of ours —
        recent messages only, and tool results as summaries rather than live
        state. Silently continuing would leave the user guessing why the
        agent's recall suddenly got shallower."""
        if replayed:
            human = (
                f"({backend} lost this conversation's history — replaying the "
                f"last {replayed} message(s) from Octopus so it can continue"
            )
            human += f"; {omitted} earlier one(s) omitted)" if omitted else ")"
        else:
            human = (
                f"({backend} lost this conversation's history and there was "
                f"nothing to replay — starting a fresh engine session)"
            )
        seq = await self._persist_message(
            session,
            MessageContent(role=MessageRole.system, type="error", content=human),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "stale_session",
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _surface_transient_retry(
        self, session: Session, *, attempt: int, max_attempts: int, delay: float
    ) -> dict[str, Any]:
        """Persist + return a discreet marker that the turn hit a transient
        backend error and is being retried (harness-transient-retry.md §4), so
        the delay isn't a silent stall. Mirrors the premature-exit marker."""
        human = (
            f"(transient backend error — retrying in {delay:.0f}s, "
            f"attempt {attempt}/{max_attempts})"
        )
        seq = await self._persist_message(
            session,
            MessageContent(role=MessageRole.system, type="error", content=human),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "transient_retry",
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _surface_transient_exhausted(
        self, session: Session, *, backend: str, attempts: int, words: str
    ) -> dict[str, Any]:
        """Persist + return a clear error once transient retries are exhausted,
        so a provider-side blip doesn't read as a silent failure of the user's
        request (harness-transient-retry.md §4)."""
        display = backend_display_name(backend)
        if attempts > 0:
            tail = (
                f"kept failing with a transient error after {attempts} "
                f"{'retry' if attempts == 1 else 'retries'}"
            )
        else:
            tail = "hit a transient error mid-turn and couldn't be safely resumed"
        human = (
            f"The {display} backend {tail}. This is a provider-side issue, not "
            "your request — please try again in a moment."
        ) + _in_their_words(words)
        seq = await self._persist_message(
            session,
            MessageContent(
                role=MessageRole.system, type="error", content=human, is_error=True
            ),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": "transient_exhausted",
        }
        if seq is not None:
            event["seq"] = seq
        return event

    async def _surface_turn_failed(
        self, session: Session, *, backend: str, words: str, code: str
    ) -> dict[str, Any]:
        """Persist + return the error for a turn that failed and is not being
        retried, in the provider's own words (harness-errors.md §3).

        Before this a failed `result` was recorded and nothing was said: the
        user saw a turn that stopped, six times in a row on one evening, with
        no reply and no error. `code` is `provider_rejected` when the provider
        refused the request itself (a 400, an unknown model), `turn_failed`
        otherwise."""
        display = backend_display_name(backend)
        if code == "provider_rejected":
            lead = f"{display} rejected this request, so it was not retried."
        else:
            lead = f"{display} failed this turn."
        human = lead + _in_their_words(words)
        seq = await self._persist_message(
            session,
            MessageContent(
                role=MessageRole.system, type="error", content=human, is_error=True
            ),
        )
        event: dict[str, Any] = {
            "type": "error",
            "session_id": session.id,
            "message": human,
            "code": code,
            "backend": backend,
        }
        if seq is not None:
            event["seq"] = seq
        return event


def _in_their_words(words: str) -> str:
    """The provider's message, appended to ours so the user — and whoever
    debugs it later — sees what actually went wrong."""
    words = (words or "").strip()
    return f"\n\nWhat it said: {words}" if words else ""
