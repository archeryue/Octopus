"""Resolving the credential a turn runs under, and refreshing it when it is near expiry.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/plans/polish-2026-09.md §3 A1). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import time
from datetime import UTC, datetime
from typing import Any

from ..crypto import decrypt, encrypt
from ..harness import HarnessCredential, StdinMode, get_harness, has_backend
from ..models import CredentialStatus
from ..oauth_errors import RefreshErrorCode
from ..oauth_providers import OAuthTokenSet, get_provider
from ..runtime import get_runtime
from ..scoping import UNSCOPED
from .base import (
    Session,
    SessionBusy,
    SessionManagerBase,
    logger,
)


class CredentialsMixin(SessionManagerBase):

    async def keep_credential_on_backend_change(
        self, agent: dict[str, Any], new_backend: str
    ) -> list[str]:
        """An agent is moving off `agent['backend']`: pin its credential onto
        every session of its that ran on the old backend through it, so they
        go on working there (harness-errors.md §4.1). Returns their ids.

        A session keeps the backend it was created with, and inherits its
        agent's credential only while the agent is on that backend
        (`effective_credential_id`). So switching an agent from Codex to
        Antigravity used to leave its Codex conversations on the CLI's own
        sign-in, which a container does not have: every one of them broke with
        a 401 the moment the agent was saved. The person chose (2026-12-09)
        that a conversation stays where it is and keeps working, rather than
        moving with its agent. Archived sessions are pinned too, so one that
        comes back works the same."""
        old_backend = agent.get("backend") or "claude-code"
        credential_id = agent.get("credential_id")
        if not credential_id or old_backend == new_backend or self.db is None:
            return []
        rows = await self.db.load_sessions(include_archived=True, user_id=agent.get("user_id"))
        pinned: list[str] = []
        for row in rows:
            if (
                row.get("agent_id") != agent["id"]
                or row.get("credential_id")
                or (row.get("backend") or "claude-code") != old_backend
            ):
                continue
            await self.db.update_session_field(row["id"], credential_id=credential_id)
            live = self.sessions.get(row["id"])
            if live is not None:
                live.credential_id = credential_id
                await self._broadcast(
                    {
                        "type": "session_credential_changed",
                        "session_id": live.id,
                        "credential_id": credential_id,
                    },
                    user_id=live.user_id,
                )
            pinned.append(row["id"])
        if pinned:
            logger.info(
                "agent %s moved %s -> %s: kept credential %s on %d session(s)",
                agent["id"], old_backend, new_backend, credential_id, len(pinned),
            )
        return pinned

    async def move_to_engine(
        self,
        session_id: str,
        backend: str,
        *,
        credential_id: str | None = None,
        credential_given: bool = False,
    ) -> Session:
        """Move a conversation onto another engine, in place
        (harness-errors.md §4.3): the same conversation, transcript, name,
        working directory and schedules, run from its next turn by `backend`.

        The new engine holds none of it, so the next turn is handed the recent
        history (`engine_moved_from`), and the old engine's resume id and
        `/model` override, which mean nothing there, are dropped. Its sign-in
        is `credential_id` when one is given (the route has checked it is
        `backend`'s); else the agent's, inherited, while the agent is on
        `backend`; else the person's first working sign-in for it; else none,
        the CLI's own. Refused while a turn is running or queued: a turn in
        flight is on the old engine.

        Raises `ValueError` for an engine Octopus does not have, and
        `SessionBusy` while it is working."""
        from ..harness import available_backends

        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        if backend not in available_backends():
            raise ValueError(f"Octopus has no engine {backend!r}")
        if backend == session.backend:
            return session
        if session._pending_queue or not await self.release_held_process(session_id):
            raise SessionBusy("This conversation is working; move it once it is done.")

        if not credential_given:
            agent = await self.db.get_agent(session.agent_id, user_id=UNSCOPED) if (self.db and session.agent_id) else None  # unscoped: this session's own agent
            if agent and (agent.get("backend") or "claude-code") == backend and agent.get("credential_id"):
                credential_id = None  # inherited, as any new conversation of its agent's
            elif self.db is not None:
                own = [
                    c for c in await self.db.load_credentials(session.user_id)
                    if c.get("backend") == backend and not c.get("needs_reconnect")
                ]
                credential_id = own[0]["id"] if own else None

        moved_from = session.backend
        session.backend = backend
        session.credential_id = credential_id
        session.claude_session_id = None
        session.model = None
        session.engine_moved_from = moved_from
        if self.db:
            await self.db.update_session_field(
                session.id,
                backend=backend,
                credential_id=credential_id,
                claude_session_id=None,
                model=None,
                engine_moved_from=moved_from,
            )
        logger.info("session %s moved %s -> %s", session.id, moved_from, backend)
        await self._broadcast(
            {
                "type": "session_engine_changed",
                "session_id": session.id,
                "backend": backend,
                "credential_id": credential_id,
                "previous": moved_from,
                # What the new engine can do, as SessionInfo says it.
                "can_steer": get_harness(backend).profile.stdin_mode is StdinMode.STREAM_JSON,
                "can_fork": get_harness(backend).profile.can_fork,
            },
            user_id=session.user_id,
        )
        return session

    @staticmethod
    def effective_credential_id(
        session: Session, agent: dict[str, Any] | None
    ) -> str | None:
        """The credential a session runs under: its own if set, else its
        agent's (agent-refactor.md §5.2 / decision #2) — but only when the
        agent's backend is the session's.

        A session keeps the backend it was created with; the agent's backend,
        and the credential that goes with it, can change afterwards. Switch an
        agent from Claude Code to Codex and its older sessions still run
        Claude Code: inheriting the new Codex credential handed a Codex token
        to the Claude CLI as its API key, and the 401 that followed marked a
        good Codex credential as needing reconnection. Such a session runs on
        its CLI's own sign-in instead."""
        if session.credential_id:
            return session.credential_id
        if not agent or not agent.get("credential_id"):
            return None
        if (agent.get("backend") or "claude-code") != session.backend:
            return None
        return agent["credential_id"]

    async def resolve_session_credential(
        self,
        session: Session,
        agent: dict[str, Any] | None,
        harness,
        *,
        context: str | None = None,
        require_auth: bool = True,
    ) -> HarnessCredential | None:
        """The session's effective credential, resolved for `harness` — and
        only if it belongs to the session's owner (multi-tenancy-gaps.md H2).

        The one place a turn, a fork and the file viewer get
        their credential, so the owner check cannot be skipped by one of them.
        The harness's profile `credential_style` picks the shape: `env_secret`
        decrypts the secret (refreshing an OAuth bundle if near expiry);
        `home_dir` resolves the credential's directory (CODEX_HOME, an
        Antigravity home).
        """
        credential, _problem = await self.resolve_session_credential_or_problem(
            session, agent, harness, context=context, require_auth=require_auth
        )
        return credential

    async def resolve_session_credential_or_problem(
        self,
        session: Session,
        agent: dict[str, Any] | None,
        harness,
        *,
        context: str | None = None,
        require_auth: bool = True,
    ) -> tuple[HarnessCredential | None, str | None]:
        """`resolve_session_credential`, and — when the session names a
        credential that cannot be used — why, in words for its person
        (durable-sign-ins.md §3). A turn stops on that rather than running on
        whatever sign-in the CLI finds by itself."""
        return await self._resolve_credential(
            self.effective_credential_id(session, agent),
            owner=session.user_id,
            style=harness.profile.credential_style,
            backend=harness.backend,
            context=context or f"session {session.id}",
            require_auth=require_auth,
        )

    async def resolve_credential_by_id(
        self,
        cred_id: str | None,
        *,
        owner: str | None,
        style: str = "env_secret",
        backend: str | None = None,
        context: str = "",
        require_auth: bool = True,
    ) -> HarnessCredential | None:
        """`_resolve_credential` without the reason: the credential, or None."""
        credential, _problem = await self._resolve_credential(
            cred_id, owner=owner, style=style, backend=backend, context=context,
            require_auth=require_auth,
        )
        return credential

    async def _resolve_credential(
        self,
        cred_id: str | None,
        *,
        owner: str | None,
        style: str = "env_secret",
        backend: str | None = None,
        context: str = "",
        require_auth: bool = True,
    ) -> tuple[HarnessCredential | None, str | None]:
        """Resolve a credential id into a `HarnessCredential` of the shape the
        harness needs (`style`), and — when `cred_id` names one that cannot be
        used — why, said for its person (durable-sign-ins.md §3). No id is no
        problem: the caller runs on whatever sign-in its CLI has. `context`
        labels log lines.

        `backend` is the harness that will use it, when the caller knows: a
        credential of another CLI's resolves like a missing one, because one
        CLI's sign-in handed to another is at best useless (a Codex home as an
        Antigravity `--gemini-dir`) and at worst a secret sent where it was
        never meant to go.

        `owner` is the account the credential is used for. The row is looked
        up through it, so another account's credential resolves exactly like a
        missing one (multi-tenancy-gaps.md H2): it used to be decrypted with
        *its* owner's key and handed to this owner's CLI.

        - ``home_dir`` (Codex, Antigravity): the credential is directory-backed;
          its dir is deterministic, named by its harness's `credential_home`
          (`<paths(owner).codex_home>/<credential_id>/` for Codex). The row is
          still read, for the owner check — resolving the directory from the
          id alone ran any account's subscription for whoever named it — and a
          completed login (the harness's `credential_marker` present) is
          required.
        - ``env_secret`` (Claude): decrypt the secret; refresh an OAuth bundle
          if near expiry, else use the long-lived key as-is.

        `require_auth=False` resolves the credential only for locating on-disk
        artifacts (e.g. fork transcript copy/cleanup), NOT for making API calls:
        a directory-backed credential returns its home dir even with a
        missing/revoked `auth.json` (the rollout still lives there and must be
        cleaned up — Vera review), and a secret-backed credential returns None
        (its transcripts aren't keyed by credential, so no home to locate)."""
        if not cred_id or self.db is None:
            return None, None
        from ..deps import account_active

        if not await account_active(owner):
            # Disabled means off (multi-tenancy-gaps.md §7.3): no turn starts
            # for the account, and nothing hands its credentials to one.
            logger.warning("%s: account is disabled; not resolving %s", context or "caller", cred_id)
            return None, "This account is disabled."
        row = await self.db.get_credential(cred_id, owner)
        if row is None:
            logger.warning(
                "%s references credential %s, which does not exist or is not its owner's",
                context or "caller",
                cred_id,
            )
            return None, (
                "The sign-in it uses was removed. Pick another on the Engines page "
                "(Manage, in the sidebar), or in this Agent's settings."
            )

        if backend is not None and row.get("backend") != backend:
            logger.warning(
                "%s: credential %s is a %s sign-in, not %s",
                context or "caller", cred_id, row.get("backend"), backend,
            )
            return None, (
                f"The sign-in “{row.get('label')}” is for another engine. Pick one for "
                "this engine in this Agent's settings."
            )

        if style == "home_dir":
            # The credential's own harness says where its directory is and
            # which file marks a finished sign-in (Codex: CODEX_HOME and
            # auth.json; Antigravity: its home and the OAuth token file).
            profile = (
                get_harness(row["backend"]).profile if has_backend(row.get("backend")) else None
            )
            if profile is None or profile.credential_home is None:
                logger.warning(
                    "%s: credential %s (%s) is not a directory-backed sign-in",
                    context or "caller", cred_id, row.get("backend"),
                )
                return None, f"The sign-in “{row.get('label')}” is not one this engine can use."
            home = profile.credential_home(owner, cred_id)
            if require_auth and not await get_runtime().exists(
                owner, posixpath.join(home, profile.credential_marker)
            ):
                # Its login is gone (or never finished): a sign-in to renew,
                # flagged so the Engines page says so (durable-sign-ins.md §3).
                await self._mark_needs_reconnect(cred_id, RefreshErrorCode.invalid_credentials)
                return None, (
                    f"The {backend_display(row.get('backend'))} sign-in “{row.get('label')}” "
                    "is not signed in any more. Re-authorize it on the Engines page "
                    "(Manage, in the sidebar)."
                )
            return HarnessCredential(backend=profile.backend, auth_type="oauth", home_dir=home), None

        if not require_auth:
            # Secret-backed (Claude): no per-credential on-disk artifact store to
            # locate, so artifact copy/cleanup needs no credential.
            return None, None

        if row.get("needs_reconnect"):
            logger.info(
                "Credential %s is in needs_reconnect state (%s); not using it",
                cred_id,
                row.get("last_refresh_error_code"),
            )
            return None, _reconnect_words(row)
        # Keyed to the credential's *owner* (§4). The row knows who it belongs
        # to, so the key comes from the row rather than from whoever happens to
        # be asking — which is what makes a background path (the scheduler
        # firing somebody's job) decrypt the same secret a request does.
        from .. import deps

        secret_key = await deps.data_key_for(row.get("user_id"))
        try:
            plaintext = decrypt(row["secret_encrypted"], secret_key)
        except ValueError:
            logger.warning("Could not decrypt credential %s (wrong auth token?)", cred_id)
            return None, (
                f"The sign-in “{row.get('label')}” cannot be read on this server. "
                "Re-authorize it on the Engines page (Manage, in the sidebar)."
            )

        # OAuth-token bundle (Pro/Max subscriber path): the secret is a
        # JSON blob, not a bare key. Refresh if close to expiry, then use
        # the access_token as the runtime secret.
        if row["auth_type"] == "oauth" and plaintext.startswith("{"):
            access_token = await self._refresh_oauth_if_needed(
                credential_id=cred_id,
                backend=row["backend"],
                bundle_json=plaintext,
                secret_key=secret_key,
                owner=row.get("user_id"),
            )
            if access_token is None:
                fresh = await self.db.get_credential(cred_id, owner)
                return None, _reconnect_words(fresh or row)
            return HarnessCredential(
                backend=row["backend"],
                auth_type="oauth",
                secret=access_token,
            ), None

        # Either auth_type=api_key OR legacy auth_type=oauth where the
        # stored secret is the long-lived sk-ant- key from mint_api_key.
        # Both flow through ANTHROPIC_API_KEY at the backend.
        return HarnessCredential(
            backend=row["backend"],
            auth_type="api_key",
            secret=plaintext,
        ), None

    async def _refresh_oauth_if_needed(
        self,
        *,
        credential_id: str,
        backend: str,
        bundle_json: str,
        secret_key: str,
        owner: str | None = None,
    ) -> str | None:
        """A usable access token for an OAuth-bundle credential, or None.

        A long-lived token (no refresh token: Claude's year-long one,
        durable-sign-ins.md §2) is used until it expires; at its end it is
        flagged needs_reconnect (`token_expired`) and its person told.

        A refreshable one is refreshed when near expiry, **one refresh per
        credential at a time** (§3): the provider rotates the refresh token on
        every use, so two turns refreshing it at once used to have the second
        rejected and mark a working credential dead. Inside the lock the stored
        bundle is read again, and a refresh another turn just made is used as
        it is. A refresh that fails flags the credential needs_reconnect —
        unless the stored bundle moved on meanwhile, which means another
        process rotated it, and that one is used.
        """
        bundle = _parse_bundle(credential_id, bundle_json)
        if bundle is None:
            return None
        if _fresh(bundle, self._OAUTH_REFRESH_LEEWAY_SEC):
            return bundle["access_token"]

        if not bundle.get("refresh_token"):
            # Long-lived: no refresh exists. Usable to the last minute.
            if _fresh(bundle, 60):
                return bundle["access_token"]
            await self._mark_needs_reconnect(credential_id, RefreshErrorCode.token_expired)
            return None

        lock = self._refresh_locks.setdefault(credential_id, asyncio.Lock())
        async with lock:
            # Another turn may have refreshed it while this one waited.
            stored = await self._stored_bundle(credential_id, owner, secret_key)
            if stored is not None and _fresh(stored, self._OAUTH_REFRESH_LEEWAY_SEC):
                return stored["access_token"]
            if stored is not None:
                bundle = stored
            refresh_token = bundle.get("refresh_token")
            if not isinstance(refresh_token, str) or not refresh_token:
                await self._mark_needs_reconnect(
                    credential_id, RefreshErrorCode.refresh_token_other
                )
                return None

            try:
                provider = get_provider(backend)
            except KeyError:
                logger.warning(
                    "Credential %s: unknown backend %r, can't refresh",
                    credential_id,
                    backend,
                )
                return None

            try:
                new_ts: OAuthTokenSet = await provider.refresh_access_token(refresh_token)
            except Exception as e:
                # Rotated meanwhile by another process (another replica, a
                # restart mid-refresh)? Then the stored bundle is the answer.
                after = await self._stored_bundle(credential_id, owner, secret_key)
                if (
                    after is not None
                    and after.get("refresh_token") != refresh_token
                    and _fresh(after, self._OAUTH_REFRESH_LEEWAY_SEC)
                ):
                    logger.info(
                        "Credential %s: refresh lost a race to another rotation; using that one",
                        credential_id,
                    )
                    return after["access_token"]
                if isinstance(e, RuntimeError):
                    code = self._classify_refresh_error(str(e))
                    logger.warning(
                        "Credential %s: refresh failed (%s): %s", credential_id, code.value, e
                    )
                else:
                    code = RefreshErrorCode.unknown
                    logger.exception("Credential %s: unexpected refresh error", credential_id)
                await self._mark_needs_reconnect(credential_id, code)
                return None

            new_bundle = {
                "access_token": new_ts.access_token,
                "refresh_token": new_ts.refresh_token,
                "expires_at_epoch": new_ts.expires_at_epoch,
                "scopes": list(new_ts.scopes),
                "token_type": new_ts.token_type,
            }
            secret_encrypted = encrypt(
                json.dumps(new_bundle, separators=(",", ":")), secret_key
            )
            token_expires_at = datetime.fromtimestamp(
                new_ts.expires_at_epoch, tz=UTC
            ).isoformat()
            await self.db.update_credential(
                credential_id,
                secret_encrypted=secret_encrypted,
                token_expires_at=token_expires_at,
                needs_reconnect=False,
                last_refresh_error_code=None,
            )
            return new_ts.access_token

    async def _stored_bundle(
        self, credential_id: str, owner: str | None, secret_key: str
    ) -> dict[str, Any] | None:
        """The credential's OAuth bundle as stored now, or None."""
        if self.db is None:
            return None
        row = await self.db.get_credential(credential_id, owner)
        if row is None:
            return None
        try:
            return _parse_bundle(credential_id, decrypt(row["secret_encrypted"], secret_key))
        except ValueError:
            return None

    #: How far ahead of its end a year-long sign-in is told about.
    EXPIRY_NOTICE_DAYS = 14

    async def tell_expiring_sign_ins(self, now: datetime | None = None) -> int:
        """Tell each person whose year-long sign-in ends within
        `EXPIRY_NOTICE_DAYS` — once per sign-in, and again after it is renewed
        (durable-sign-ins.md §4). Run daily by the scheduler. Returns how many
        were told."""
        if self.db is None:
            return 0
        now = now or datetime.now(UTC)
        told = 0
        for row in await self.db.load_credentials(None):  # every account's: a daily sweep
            if not row.get("long_lived") or row.get("needs_reconnect") or row.get("expiry_notice_at"):
                continue
            ends = _when(row.get("token_expires_at"))
            if ends is None or ends <= now or (ends - now).days >= self.EXPIRY_NOTICE_DAYS:
                continue
            from ..reconnect_notice import tell_reconnect

            days = max(1, (ends - now).days)
            await tell_reconnect(
                self._notifier_manager,
                user_id=row.get("user_id"),
                what="engine",
                key=row["id"],
                title=f"Your {backend_display(row.get('backend'))} sign-in ends in {days} day{'s' if days != 1 else ''}",
                body=(
                    f"“{row.get('label')}” stops working on {ends.date().isoformat()}. Re-authorize "
                    "it on the Engines page before then; it then lasts another year."
                ),
            )
            await self.db.update_credential(row["id"], expiry_notice_at=now.isoformat())
            told += 1
        return told

    async def _credential_worked(self, cred_id: str, owner: str | None) -> None:
        """A turn on `cred_id` just succeeded: if it is flagged
        needs_reconnect, the flag is wrong now, so clear it
        (harness-errors.md §4).

        Re-authorizing through Octopus already clears it, but a credential
        also recovers without that — the user signs the same account in again
        another way, a directory-backed Codex login is renewed in place — and
        then the flag stayed up over a credential that worked, prompting a
        re-login nobody needed. A directory-backed credential is still used
        while flagged, so its next good turn is what clears it; a
        secret-backed one is not, and recovers through re-authorization or a
        successful refresh as before.
        """
        if self.db is None:
            return
        row = await self.db.get_credential(cred_id, owner)
        if row is None or not row.get("needs_reconnect"):
            return
        await self.db.update_credential(
            cred_id,
            status=CredentialStatus.active.value,
            needs_reconnect=False,
            last_refresh_error_code=None,
        )
        logger.info("Credential %s worked again; cleared needs_reconnect", cred_id)
        # So an open Harness page drops its "Re-authorize" badge now.
        await self._broadcast(
            {"type": "credential_updated", "credential_id": cred_id},
            user_id=row.get("user_id"),
        )

    async def _mark_needs_reconnect(
        self, credential_id: str, code: RefreshErrorCode
    ) -> None:
        """Flag the credential needs_reconnect, and — the moment it flips —
        tell its person on their devices, once (durable-sign-ins.md §4)."""
        if self.db is None:
            return
        row = await self.db.get_credential(credential_id, None)
        await self.db.update_credential(
            credential_id,
            status=CredentialStatus.needs_reconnect.value,
            needs_reconnect=True,
            last_refresh_error_code=code.value,
        )
        if row is None or row.get("needs_reconnect"):
            return
        await self._broadcast(
            {"type": "credential_updated", "credential_id": credential_id},
            user_id=row.get("user_id"),
        )
        from ..reconnect_notice import tell_reconnect

        await tell_reconnect(
            self._notifier_manager,
            user_id=row.get("user_id"),
            what="engine",
            key=credential_id,
            title=f"Reconnect your {backend_display(row.get('backend'))} sign-in",
            body=_reconnect_words({**row, "last_refresh_error_code": code.value}),
        )

    @staticmethod
    def _classify_refresh_error(msg: str) -> RefreshErrorCode:
        lower = msg.lower()
        if "expired" in lower:
            return RefreshErrorCode.refresh_token_expired
        if "reused" in lower or "already used" in lower:
            return RefreshErrorCode.refresh_token_reused
        if "invalid_grant" in lower or "invalidated" in lower or "revoked" in lower:
            return RefreshErrorCode.refresh_token_invalidated
        if (
            "network" in lower
            or "timeout" in lower
            or "connection" in lower
        ):
            return RefreshErrorCode.network_error
        if "refresh endpoint returned" in lower:
            return RefreshErrorCode.refresh_token_other
        return RefreshErrorCode.unknown


def backend_display(backend: str | None) -> str:
    from ..harness import backend_display_name

    return backend_display_name(backend or "claude-code")


def _parse_bundle(credential_id: str, text: str) -> dict[str, Any] | None:
    try:
        bundle = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Credential %s: stored OAuth bundle isn't valid JSON", credential_id)
        return None
    if not isinstance(bundle, dict) or not isinstance(bundle.get("access_token"), str):
        logger.warning("Credential %s: OAuth bundle missing access_token", credential_id)
        return None
    return bundle


def _fresh(bundle: dict[str, Any], leeway: float) -> bool:
    expires = bundle.get("expires_at_epoch", 0)
    return isinstance(expires, (int, float)) and expires - time.time() > leeway


# What its person reads when a sign-in cannot be used, by why.
_WHY = {
    RefreshErrorCode.token_expired.value: "its year-long sign-in has ended",
    RefreshErrorCode.refresh_token_expired.value: "its sign-in reached the end of its life",
    RefreshErrorCode.refresh_token_invalidated.value: "its sign-in was revoked or replaced",
    RefreshErrorCode.refresh_token_reused.value: "its sign-in was replaced",
    RefreshErrorCode.invalid_credentials.value: "the engine rejected it",
}


def _reconnect_words(row: dict[str, Any]) -> str:
    why = _WHY.get(row.get("last_refresh_error_code") or "", "it stopped working")
    return (
        f"The {backend_display(row.get('backend'))} sign-in “{row.get('label')}” needs "
        f"signing in again: {why}. Re-authorize it on the Engines page (Manage, in "
        "the sidebar)."
    )


def _when(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)
