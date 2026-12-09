"""Agent-to-agent delegation manager (agent-collaboration.md).

The shape mirrors `server/bg_tasks.py`: an asynchronous, fire-and-forget
operation on the parent agent's behalf, whose terminal result is
delivered back to the parent session as a *new* injected user message
(routed through `SessionManager.start_message`, the same path bg-task
results use). That parent-injection is what gives the parent agent a
fresh turn to react to the child's reply.

For agent collaboration, the operation is "spawn a child Session under
another agent and run one turn there". A delegation is **not** a new
persistence concept — it is a normal `Session` row with
``origin='delegation'`` and ``parent_session_id`` set. The delegation id
*is* the child session id; we don't invent a parallel id space.

What this module owns:

  - The in-memory registry of live (and recently-finished) delegations,
    keyed by child-session id.
  - The broadcast subscriber that watches the child's event stream and
    captures the events that matter for delivery (the same filter
    the quiet-mode filter uses: assistant_text + result + error).
  - The cycle and depth guards that walk the parent chain.
  - The agent-name lookup (case-insensitive, ambiguity-rejecting).
  - The injection formatter: ``[agent-reply|agent-error:<name>
    delegation=<id>]`` plus the body, fed through
    ``SessionManager.start_message(parent_session_id, …)``.

What this module does NOT own:

  - The way in: an agent delegates with `octox agents ask`, and continues,
    answers and cancels with `octox delegations …` — `/api/v1/delegations`
    (octo-cli.md §8), thin over the methods here.
  - Frontend rendering.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .database import Database
    from .session_manager import SessionManager

from .monitor import Event as _MonEvent
from .monitor import record as _mon_record
from .scoping import UNSCOPED

logger = logging.getLogger(__name__)


# Maximum agent-delegation hops allowed in a single caller chain
# (agent-collaboration.md §5.9). The user is hop 0; each delegation
# (origin='delegation' session) is one hop. Allows root → A → B → C
# (three delegated agents under the human) but rejects deeper. A small
# constant on purpose — agent fan-out is meant to be shallow.
DEPTH_CAP = 3


class DelegationError(Exception):
    """Surface-level error for the REST layer. Carries an HTTP status so
    the routes can translate uniformly (404 for resolution failures,
    409 for guard violations)."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class DelegationRunState:
    """Live record of one delegation. Lifetime: from
    ``start_delegation`` to ``state != "running"`` plus a retention
    window so ``list_agent_tasks`` can show recently-finished items.
    """

    # The id is the child session id — see module docstring.
    delegation_id: str
    parent_session_id: str
    target_agent_id: str
    target_agent_name: str
    request: str
    created_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat()
    )
    state: str = "running"  # "running" | "completed" | "failed" | "cancelled"
    captured_text: list[str] = field(default_factory=list)
    finished_at: str | None = None
    error: str | None = None
    # Defence-in-depth: terminal injection must fire at most once per
    # record. The state-flip-before-interrupt dance in
    # `cancel_delegation` already prevents the obvious race, but a
    # `result` and an `error` event can arrive close together from a
    # crashing child; this flag forces a single emission no matter
    # how the producers interleave.
    _terminal_injected: bool = False
    # True from the moment this child starts a sub-delegation until the end
    # of its NEXT turn. Its own answer cannot exist in the turn that merely
    # asked someone else — delegating is asynchronous, so that turn ends with
    # "awaiting their reply". `_has_running_children` alone can't see this: it
    # samples at the instant the turn ends, and a fast grandchild (or a slow
    # wrap-up here) can leave nothing in flight even though the relay turn
    # hasn't happened yet. The flag remembers the intent instead of the timing.
    _awaiting_sub_relay: bool = False
    # True from the moment this child asks with `octox ask` (a question whose
    # answer arrives as a new turn) until the end of the turn that asked. The
    # same lesson as `_awaiting_sub_relay`: remember the intent, not the
    # timing. Sampling "is a question still pending?" when the turn ends lost
    # the race against a fast answer: the parent answered while the child was
    # still wrapping up, the question was no longer pending at the result,
    # and "I've put the question in front of the user" was relayed as the
    # reply while the answer's own turn went unheard (agent-collaboration.md §5.5).
    _awaiting_answer_turn: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """API-shape for ``GET /sessions/{sid}/delegations`` and the
        ``octox agents ask`` answer. Hides ``captured_text``
        (that goes into the parent's transcript, not the JSON API)."""
        return {
            "delegation_id": self.delegation_id,
            "sub_session_id": self.delegation_id,
            "parent_session_id": self.parent_session_id,
            "target_agent_id": self.target_agent_id,
            "target_agent_name": self.target_agent_name,
            "request": self.request,
            "state": self.state,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


class DelegationManager:
    """In-process owner of delegation state.

    Wired in by ``main.py`` lifespan after ``SessionManager.initialize``:
    we register a broadcast listener so the per-session WS events the
    SessionManager already produces become our event source. No extra
    subprocess, no extra polling.
    """

    BROADCAST_KEY = "delegation_manager"

    def __init__(self) -> None:
        # Keyed by delegation_id (== child session id). Records stay
        # around after their terminal state so list_agent_tasks can
        # render recently-finished entries; a future LRU/retention
        # policy can trim this, but at single-user scale a flat dict
        # is fine.
        self._records: dict[str, DelegationRunState] = {}
        self.session_mgr: SessionManager | None = None
        self.db: Database | None = None

    # ------------------------------------------------------------ wiring

    def bind(self, session_mgr: SessionManager, db: Database) -> None:
        """Subscribe to the session manager's broadcast bus. Idempotent
        on repeat calls (last writer wins on the key)."""
        self.session_mgr = session_mgr
        self.db = db
        session_mgr.on_broadcast(self.BROADCAST_KEY, self._on_broadcast)

    def shutdown(self) -> None:
        if self.session_mgr is not None:
            self.session_mgr.remove_broadcast(self.BROADCAST_KEY)

    # --------------------------------------------------------- public API

    async def start_delegation(
        self,
        *,
        parent_session_id: str,
        agent_name: str,
        request: str,
        files: list[str] | None = None,
        user_id: str | None,
    ) -> DelegationRunState:
        """Create a child session under the named target agent and kick
        off its first turn. Returns immediately with the record — the
        reply arrives later via injection into the parent session
        (agent-collaboration.md §5.1)."""
        if self.session_mgr is None or self.db is None:
            raise DelegationError(
                "DelegationManager not bound", status_code=500
            )
        if not request or not request.strip():
            raise DelegationError(
                "request must be a non-empty string", status_code=400
            )

        parent = self.session_mgr.get_session(parent_session_id, user_id=user_id)
        if parent is None:
            raise DelegationError(
                f"Parent session {parent_session_id!r} not found",
                status_code=404,
            )

        target = await self._resolve_target_agent(agent_name, parent.user_id)
        if target is None:
            raise DelegationError(
                f"No agent named {agent_name!r}", status_code=404
            )
        if parent.agent_id and target["id"] == parent.agent_id:
            raise DelegationError(
                "Cannot delegate to yourself — pick a different agent",
                status_code=409,
            )

        await self._check_chain(parent, target_agent_id=target["id"])

        # Parent name is informational only (used in the child's first
        # message and in the injection prefix). A missing parent agent
        # falls back to a generic placeholder rather than 500ing.
        parent_agent = (
            await self.db.get_agent(parent.agent_id, parent.user_id)
            if parent.agent_id
            else None
        )
        parent_name = (parent_agent or {}).get("name") or "another agent"

        child_backend = (target.get("backend") or "claude-code")
        child_name = f"{target['name']} ← {parent_name}"
        child = await self.session_mgr.create_session(
            agent_id=target["id"],
            name=child_name,
            working_dir=parent.working_dir,
            origin="delegation",
            backend=child_backend,
            parent_session_id=parent.id,
            delegation_request=request,
        )

        rec = DelegationRunState(
            delegation_id=child.id,
            parent_session_id=parent.id,
            target_agent_id=target["id"],
            target_agent_name=target["name"],
            request=request,
        )
        # Register BEFORE start_message: the broadcast may fire
        # synchronously from inside start_message on a fast harness
        # (test fakes, especially), and the listener needs to find
        # us in _records.
        self._records[child.id] = rec
        # The caller may itself be a delegation child (Octo → Vera → Pete).
        # If so, whatever it says in THIS turn is "I've asked Pete", not its
        # answer — hold its terminal injection until it has taken the turn
        # that Pete's reply wakes it for.
        caller_rec = self._records.get(parent.id)
        if caller_rec is not None and caller_rec.state == "running":
            caller_rec._awaiting_sub_relay = True

        composed = await self._compose_initial_prompt(
            parent_name=parent_name,
            parent_session_id=parent.id,
            request=request,
            files=files or [],
            working_dir=parent.working_dir,
            tenant=parent.user_id,
        )
        try:
            await self.session_mgr.start_message(child.id, composed)
        except Exception as exc:
            # Surface as failure on the record so the parent still
            # gets a terminal injection rather than a phantom run.
            logger.exception(
                "Failed to start child session %s for delegation", child.id
            )
            rec.state = "failed"
            rec.error = f"failed to start child session: {exc}"
            rec.finished_at = datetime.now(UTC).isoformat()
            await self._inject_terminal(rec)
            raise DelegationError(
                f"failed to start delegation: {exc}", status_code=500
            ) from exc

        return rec

    async def cancel_delegation(
        self, delegation_id: str, *, reason: str | None = None
    ) -> DelegationRunState:
        """Stop a running delegation. Idempotent — cancelling a finished
        delegation is a no-op that returns the existing record.

        Also CASCADE-CANCELS any running descendants whose
        ``parent_session_id`` chain leads to this delegation. Without
        the cascade, an Octo-cancels-Vera while Vera-asked-Pete
        scenario would leak Pete: Pete keeps burning tokens and his
        eventual reply lands on a missing/cancelled parent and is
        silently dropped. Cascade unwinds the chain top-down so the
        terminal injections to each parent stay meaningful.
        """
        if self.session_mgr is None:
            raise DelegationError(
                "DelegationManager not bound", status_code=500
            )
        rec = self._records.get(delegation_id)
        if rec is None:
            raise DelegationError(
                f"No delegation {delegation_id!r}", status_code=404
            )
        if rec.state != "running":
            return rec

        # CRITICAL: transition the record state BEFORE calling
        # `interrupt()`. The interrupt broadcasts an `error` event
        # that our own `_on_broadcast` would otherwise turn into a
        # spurious `[agent-error reason=child error]` injection,
        # which would race with the `[agent-error reason=cancelled]`
        # we inject below — the parent would see two terminal turns
        # for one cancellation. The `_on_broadcast` running-check
        # guards against that as long as we flip state first.
        rec.state = "cancelled"
        rec.error = reason or "cancelled by caller"
        rec.finished_at = datetime.now(UTC).isoformat()
        try:
            await self.session_mgr.interrupt(delegation_id)
        except Exception:
            logger.exception(
                "interrupt(%s) raised during cancellation", delegation_id
            )
        # Cascade BEFORE injecting our own terminal turn into the
        # parent: child terminal injections target our own session
        # id (which is still alive — auto-archive runs after the
        # parent inject), so cancelling them now keeps the chain's
        # invariant that a parent always learns its child's outcome.
        await self._cascade_cancel_descendants(
            delegation_id, root_reason=rec.error or "cancelled by caller"
        )
        await self._inject_terminal(rec)
        return rec

    async def follow_up_delegation(
        self,
        *,
        parent_session_id: str,
        delegation_id: str,
        request: str,
        user_id: str | None,
    ) -> DelegationRunState:
        """Continue a prior delegation with a new request in the SAME
        child session — so the target agent keeps her in-session
        transcript and can build on what she did last round.

        Use this for review/iteration loops where context continuity
        matters (Octo asks Vera "review again — I addressed your
        finding 3"). Use plain `start_delegation` (the `ask` tool)
        for fresh work or parallel fan-out to the same target —
        sharing a session would serialise concurrent work and mix
        unrelated contexts.

        Validation:
        - delegation must exist and belong to this parent
        - delegation must be in a terminal state (not ``running``);
          there's no sound semantic for "follow up while the previous
          round is still working" — the parent should wait for the
          terminal turn first
        - the child session must exist (live OR archived); if
          archived, we unarchive it. A hard-deleted child can't be
          followed up — start a fresh delegation instead

        Round-reset on the record:
        - state → ``"running"``
        - ``_terminal_injected`` → False (so the next terminal turn
          fires, and is idempotent within the new round)
        - ``captured_text`` cleared, ``error`` cleared,
          ``finished_at`` cleared
        - ``request`` updated to the new round's text so list_tasks
          reflects the latest ask
        - identity (``delegation_id``, ``parent_session_id``,
          ``target_agent_id``, ``target_agent_name``) stable
        """
        if self.session_mgr is None:
            raise DelegationError(
                "DelegationManager not bound", status_code=500
            )
        if not request or not request.strip():
            raise DelegationError(
                "request must be a non-empty string", status_code=400
            )
        rec = self._records.get(delegation_id)
        if rec is None or rec.parent_session_id != parent_session_id:
            raise DelegationError(
                f"No delegation {delegation_id!r} owned by this session",
                status_code=404,
            )
        if rec.state == "running":
            raise DelegationError(
                f"Delegation {delegation_id!r} is still running; "
                f"wait for its reply before following up",
                status_code=409,
            )

        child = self.session_mgr.get_session(rec.delegation_id, user_id=user_id)
        if child is None:
            # Try unarchive — the round-2 auto-archive policy means
            # any terminal delegation child sits in the archived
            # state by the time we get here.
            try:
                child = await self.session_mgr.unarchive_session(
                    rec.delegation_id, user_id=user_id
                )
            except ValueError as exc:
                raise DelegationError(
                    f"Child session {rec.delegation_id!r} is gone and "
                    f"can't be reused; start a fresh delegation",
                    status_code=409,
                ) from exc

        # Round-reset the record. Update last-write fields so the
        # registry view (and any /list_agent_tasks consumer) reflects
        # the new round's ask without losing the chain identity.
        rec.state = "running"
        rec.captured_text = []
        rec.error = None
        rec.finished_at = None
        rec._terminal_injected = False
        rec._awaiting_sub_relay = False
        rec._awaiting_answer_turn = False
        rec.request = request

        # Compose a thin reopen-the-conversation prompt. We don't
        # repeat the original briefing — the child already has it in
        # her transcript. We just frame the new turn as a follow-up.
        parent = self.session_mgr.get_session(parent_session_id, user_id=user_id)
        parent_agent = (
            await self.db.get_agent(parent.agent_id, user_id=user_id)
            if parent and parent.agent_id
            else None
        )
        parent_name = (parent_agent or {}).get("name") or "another agent"
        composed = (
            f"Agent **{parent_name}** has a follow-up for you in the "
            f"same line of work — your previous reply is above in "
            f"this transcript. Their new request follows.\n\n"
            f"---\n{request.strip()}"
        )
        try:
            await self.session_mgr.start_message(rec.delegation_id, composed)
        except Exception as exc:
            logger.exception(
                "Failed to start follow-up turn on child %s", rec.delegation_id
            )
            rec.state = "failed"
            rec.error = f"failed to start follow-up: {exc}"
            rec.finished_at = datetime.now(UTC).isoformat()
            await self._inject_terminal(rec)
            raise DelegationError(
                f"failed to start follow-up: {exc}", status_code=500
            ) from exc

        return rec

    async def _cascade_cancel_descendants(
        self, parent_delegation_id: str, *, root_reason: str
    ) -> None:
        """Cancel every running delegation that descends from this one
        via ``parent_session_id``. Walks breadth-first; each
        descendant is cancelled with a reason that names the
        originating root cancel so the parent's `[agent-error]`
        injection is informative."""
        # Snapshot the running records up front; we'll mutate state
        # as we walk.
        running = [
            r
            for r in self._records.values()
            if r.state == "running"
            and r.delegation_id != parent_delegation_id
        ]
        # Build adjacency: parent_session_id → child delegation_ids.
        children_of: dict[str, list[DelegationRunState]] = {}
        for r in running:
            children_of.setdefault(r.parent_session_id, []).append(r)
        # BFS from the cancelled delegation downward.
        frontier: list[str] = [parent_delegation_id]
        while frontier:
            next_frontier: list[str] = []
            for sid in frontier:
                for child_rec in children_of.get(sid, []):
                    if child_rec.state != "running":
                        continue
                    cancel_reason = (
                        f"parent delegation cancelled "
                        f"({root_reason})"
                    )
                    try:
                        # Recurse via the public cancel path so each
                        # descendant gets the same state-flip-first,
                        # interrupt, terminal-inject treatment — and
                        # in turn cascades to its own children.
                        await self.cancel_delegation(
                            child_rec.delegation_id,
                            reason=cancel_reason,
                        )
                    except Exception:
                        logger.exception(
                            "cascade-cancel of %s failed",
                            child_rec.delegation_id,
                        )
                    next_frontier.append(child_rec.delegation_id)
            frontier = next_frontier

    def list_delegations(
        self, parent_session_id: str, *, limit: int = 25
    ) -> list[DelegationRunState]:
        """Recent delegations spawned by a parent session, newest first."""
        rows = [
            r
            for r in self._records.values()
            if r.parent_session_id == parent_session_id
        ]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows[:limit]

    def in_flight(self) -> list[dict[str, Any]]:
        """Delegations still running, for `/api/admin/activity`
        (deploy-pipeline.md §7.3): the child is working, or its answer has not
        yet been handed back to the parent."""
        return [
            {
                "delegation_id": r.delegation_id,
                "parent_session_id": r.parent_session_id,
                "target_agent_name": r.target_agent_name,
                "created_at": r.created_at,
            }
            for r in self._records.values()
            if r.state == "running"
        ]

    def get_delegation(self, delegation_id: str) -> DelegationRunState | None:
        return self._records.get(delegation_id)

    def has_active_delegation_for_parent(self, parent_session_id: str) -> bool:
        """True if `parent_session_id` has any still-running delegation
        (session-rewind.md §5.4). The fork live-work check uses this to
        refuse forking a parent that's mid-delegation — a fork is only allowed
        against a quiescent parent."""
        return any(
            r.parent_session_id == parent_session_id and r.state == "running"
            for r in self._records.values()
        )

    # ----------------------------------------------------------- internals

    async def _resolve_target_agent(
        self, name: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """Case-insensitive name lookup over this account's non-archived agents.

        Scoped to the delegating session's owner (multi-tenancy.md §7). An
        unscoped lookup made a *name* enough to start a turn inside somebody
        else's account — running in their workspace, on their credential, and
        reporting back into this one.

        Multiple matches → DelegationError(409). One match → the row.
        Zero matches → None (caller turns this into a 404)."""
        assert self.db is not None  # bound at lifespan
        wanted = (name or "").strip().lower()
        if not wanted:
            return None
        agents = await self.db.load_agents(user_id=user_id)
        matches = [a for a in agents if (a.get("name") or "").lower() == wanted]
        if not matches:
            return None
        if len(matches) > 1:
            names = ", ".join(repr(a.get("name")) for a in matches)
            raise DelegationError(
                f"Ambiguous agent name {name!r} (matches: {names})",
                status_code=409,
            )
        return matches[0]

    async def _check_chain(self, parent, *, target_agent_id: str) -> None:
        """Walk the parent chain upward from the given parent session.

        Enforces two rules (agent-collaboration.md §5.9):
        - Cycle: the target agent must not already appear in the chain.
        - Depth: the new delegation (counted as +1) plus all existing
          ``origin='delegation'`` hops in the chain must not exceed
          ``DEPTH_CAP``.

        Self-delegation (target == parent.agent_id) is rejected by the
        caller; this method still catches it transitively via the cycle
        check, but the dedicated error message at the call site is
        clearer for the user.

        Fail-closed semantics: a corrupted parent_session_id chain
        (loop in the session-id pointers, or a chain longer than the
        safety cap, or a non-null ``parent_session_id`` whose target
        the DB also can't find) is rejected as a 409 rather than
        silently treated as a valid (short) chain. The cycle guard is
        what stands between "Vera asks Octo" and an infinite
        delegation tower — it must never be skipped.

        Archived ancestors are allowed: when ``session_mgr.get_session``
        returns None for a non-null ancestor id, we fall back to the
        DB (``include_archived=True``) so that a legitimately archived
        delegation parent still contributes its agent_id / origin to
        the walk. This matters after the round-2 fix that archives
        delegation children once their terminal turn is delivered:
        without the DB fallback, an unarchived child whose parent
        remains archived would over-reject every subsequent
        ``octox agents ask``.
        """
        assert self.session_mgr is not None
        chain_agent_ids: set[str] = set()
        visited_session_ids: set[str] = set()
        existing_hops = 0
        # Lazy DB cache: load all rows (live + archived) at most once
        # per call, keyed by id. Most chains are short; on a fan-out
        # this saves O(n) round-trips.
        archived_rows_by_id: dict[str, dict[str, Any]] | None = None

        async def _load_archived_index() -> dict[str, dict[str, Any]]:
            assert self.db is not None
            rows = await self.db.load_sessions(include_archived=True, user_id=UNSCOPED)  # unscoped: cycle/depth guard over parent pointers; reads ids and agent ids, never content
            return {r["id"]: r for r in rows}

        _SAFETY_CAP = 64  # see for/else clause below
        sid: str | None = parent.id
        for _ in range(_SAFETY_CAP):
            if sid is None:
                break
            if sid in visited_session_ids:
                # Real session-id cycle (e.g. A.parent=B, B.parent=A)
                # — not a transitive agent cycle, but a corrupted
                # pointer chain. Either way this is unsafe; reject.
                raise DelegationError(
                    "Caller chain has a session-id cycle "
                    "(corrupted parent_session_id pointers)",
                    status_code=409,
                )
            visited_session_ids.add(sid)
            session = self.session_mgr.get_session(sid, user_id=UNSCOPED)  # unscoped: same guard: follows a parent pointer already on a chain
            if session is not None:
                agent_id = session.agent_id
                origin = session.origin
                next_sid: str | None = session.parent_session_id
            else:
                # Memory miss — consult the DB (live + archived) for
                # the row before failing closed. An archived
                # delegation parent is legitimate state after the
                # auto-archive fix.
                if archived_rows_by_id is None:
                    archived_rows_by_id = await _load_archived_index()
                row = archived_rows_by_id.get(sid)
                if row is None:
                    raise DelegationError(
                        "Caller chain references a session that "
                        "exists in neither memory nor the database; "
                        "refuse rather than guess",
                        status_code=409,
                    )
                agent_id = row.get("agent_id")
                origin = row.get("origin") or "user"
                next_sid = row.get("parent_session_id")
            if agent_id:
                chain_agent_ids.add(agent_id)
            if origin == "delegation":
                existing_hops += 1
            sid = next_sid
        else:
            # for/else: loop exhausted the safety cap without
            # encountering a None terminator. That's a chain longer
            # than _SAFETY_CAP, which is unreasonable in practice —
            # treat as corruption and fail closed.
            raise DelegationError(
                f"Caller chain exceeds {_SAFETY_CAP} hops; refuse "
                f"as a fail-closed guard against pointer corruption",
                status_code=409,
            )

        if target_agent_id in chain_agent_ids:
            raise DelegationError(
                "Cycle rejected: target agent already in the caller chain",
                status_code=409,
            )
        # +1 because the new delegation we're about to create is the
        # next hop. The cap is "no more than N delegation hops in any
        # one caller chain" (root user is not counted; only delegations).
        if existing_hops + 1 > DEPTH_CAP:
            raise DelegationError(
                f"Delegation depth would exceed {DEPTH_CAP} hops",
                status_code=409,
            )

    async def _compose_initial_prompt(
        self,
        *,
        parent_name: str,
        parent_session_id: str,
        request: str,
        files: list[str],
        working_dir: str,
        tenant: str | None,
    ) -> str:
        """The child's first user message. Names the caller, ships the
        request verbatim, and optionally lists files the parent flagged
        as relevant.

        File paths are resolved against ``working_dir`` (plan §5.7):
        absolute paths pass through unchanged; relative ones get joined
        to the working dir. We also check existence and clearly flag
        missing entries — better the child sees ``(not found)`` than a
        misleading absolute path that doesn't exist on disk. Both on the
        runtime's disk (``tenant``'s), where the files are.

        We do NOT include any of the parent's transcript — that's a
        deliberate scope/privacy boundary (plan §2).

        IMPORTANT — single-turn delivery contract: the child's entire
        response (all assistant_text blocks) is concatenated and injected
        into the parent's session as ONE turn when this turn ends.  There
        is no mechanism for subsequent turns on the child session to reach
        the parent.  The delegation protocol note below tells the child
        agent about this so it completes all work in this turn rather than
        sending a preliminary "I'll start" reply and deferring to a second
        turn that will never be delivered."""
        import posixpath

        from .runtime import get_runtime

        rt = get_runtime()
        lines = [
            f"You were asked by agent **{parent_name}** "
            f"(session `{parent_session_id}`) to handle a task on their behalf.",
            "",
            "**Delegation protocol — read before responding:**",
            "- This is a **single-turn delegation**. When your turn ends, "
            "everything you have written is delivered to the caller as one "
            "reply. There is no follow-up turn.",
            "- **Do the work now, in this turn.** Do not send a preliminary "
            '"I\'ll start reviewing…" message and stop — that preamble would '
            "become the entire reply the caller receives.",
            "- Use your tools (read files, run commands, etc.) to complete the "
            "task fully before writing your response. Do **not** use "
            "`octox bg run` for the core work — background tasks run after your "
            "turn ends and their results will not reach the caller.",
            "- End with a clear, self-contained summary of your findings or "
            "output so the caller can act on it without needing to ask again.",
            "",
            f"The request from **{parent_name}** follows.",
            "",
            "---",
            request.strip(),
        ]
        if files:
            lines.append("")
            lines.append(
                "The caller flagged these files as relevant "
                f"(paths resolved against `{working_dir}`):"
            )
            for raw in files:
                joined = raw if posixpath.isabs(raw) else posixpath.join(working_dir, raw)
                try:
                    resolved = await rt.realpath(tenant, joined)
                except (OSError, ValueError):
                    # Path resolution failed (e.g. permission error
                    # walking a symlink); surface the raw form so the
                    # child still sees what the parent meant.
                    lines.append(f"- {raw}  (could not resolve)")
                    continue
                if await rt.exists(tenant, resolved):
                    lines.append(f"- {resolved}")
                else:
                    lines.append(f"- {resolved}  (not found)")
        return "\n".join(lines)

    # ----------------------------------------------- broadcast → injection

    def _has_running_children(self, session_id: str) -> bool:
        """Does `session_id` have a delegation of its own still in flight?

        One level is enough: a grandchild keeps ITS parent running by the same
        rule, so the wait propagates up the chain naturally.
        """
        return any(
            rec.parent_session_id == session_id and rec.state == "running"
            for rec in self._records.values()
        )

    async def _on_broadcast(self, msg: dict[str, Any]) -> None:
        """Filter the session-manager broadcast bus to delegation
        children we're tracking. Same filter quiet mode used:
        capture assistant_text, finalise on result, route error through
        the failure injection path, and route `question_request` up to
        the parent so the parent's model gets a turn to answer it
        (agent-collaboration.md §5.4 — the caller chain rule)."""
        sid = msg.get("session_id")
        if not sid:
            return
        rec = self._records.get(sid)
        if rec is None or rec.state != "running":
            return

        kind = msg.get("type")
        if kind == "assistant_text":
            text = msg.get("content")
            if isinstance(text, str) and text:
                rec.captured_text.append(text)
            return
        if kind == "question_request":
            if self._asks_for_an_answer_turn(sid, msg.get("question_id")):
                rec._awaiting_answer_turn = True
            await self._inject_question(rec, msg)
            return
        if kind == "result":
            if not msg.get("is_error") and rec._awaiting_answer_turn:
                # The child asked with `octox ask` and ended its turn, as it is
                # told to (octo-cli.md §8.3). The question is in the parent's
                # hands as `[agent-question:…]` — perhaps answered already, the
                # answer's turn queued behind this one. That turn's result is
                # the reply, and what this turn said while asking is not.
                rec._awaiting_answer_turn = False
                rec.captured_text = []
                logger.debug(
                    "delegation %s ended the turn that asked a question; "
                    "deferring terminal injection to the answer's turn",
                    rec.delegation_id,
                )
                return
            if not msg.get("is_error") and (
                self._has_running_children(sid) or rec._awaiting_sub_relay
            ):
                # This child kicked off a delegation of its own and ended its
                # turn immediately — that's the asynchronous delegation contract, not
                # an answer. Octo → Vera → Pete: Vera's turn 1 ends the moment
                # she's asked Pete, and her real reply only exists after Pete's
                # `[agent-reply:Pete …]` wakes her for turn 2. Finalising here
                # would relay "awaiting Pete's response" as Vera's answer AND
                # auto-archive her session while Pete is still working, so the
                # relay could never arrive (agent-collaboration.md §5 —
                # "Pete replies, Vera relays, Octo summarises"; the archive
                # note calls this out as load-bearing for nested chains).
                # Stay running; the next result finalises — that next turn
                # is the relay, so consume the flag here. If the relay turn
                # asks someone else again, `start_delegation` re-arms it.
                rec._awaiting_sub_relay = False
                logger.debug(
                    "delegation %s ended a turn that asked a sub-delegation "
                    "(%d still running); deferring terminal injection",
                    rec.delegation_id,
                    sum(
                        1
                        for r in self._records.values()
                        if r.parent_session_id == sid and r.state == "running"
                    ),
                )
                return
            if msg.get("is_error"):
                rec.state = "failed"
                rec.error = "child session reported an error result"
            else:
                rec.state = "completed"
            rec.finished_at = datetime.now(UTC).isoformat()
            await self._inject_terminal(rec)
            return
        if kind == "error":
            rec.state = "failed"
            rec.error = str(msg.get("message") or "child session error")
            rec.finished_at = datetime.now(UTC).isoformat()
            await self._inject_terminal(rec)
            return

    def _asks_for_an_answer_turn(self, session_id: str, question_id: Any) -> bool:
        """Whether this question's answer arrives as a new turn (`octox ask`)
        rather than inside a call still running (a connector action's
        confirmation). Read as the question is asked, when it is certainly
        still pending."""
        assert self.session_mgr is not None
        child = self.session_mgr.get_session(session_id, user_id=UNSCOPED)  # unscoped: a tracked child, off the bus
        pending = child._pending_questions.get(question_id) if child and question_id else None
        return bool(pending and pending.answer_as_turn)

    async def _inject_question(
        self, rec: DelegationRunState, msg: dict[str, Any]
    ) -> None:
        """Bubble a child's `question_request` up to the parent session
        as an injected `[agent-question:…]` turn. The pending question
        itself stays on the child's session (the existing UI path can
        still answer it manually); the parent's
        `answer_agent_question(delegation_id, choice)` tool drains that
        same queue on success — first to drain wins.
        """
        assert self.session_mgr is not None
        question_id = msg.get("question_id") or ""
        questions = msg.get("questions") or []
        body = self._render_question_body(questions)
        did = rec.delegation_id
        prompt = (
            f"[agent-question:{rec.target_agent_name} "
            f"delegation={did} "
            f"question_id={question_id}]\n{body}\n\n"
            f"Decide: answer with `octox delegations answer {did} \"<choice>\"`; "
            f"or, if you don't know, ask the user with `octox ask` and forward "
            f"their answer the same way; or cancel with "
            f"`octox delegations cancel {did}`."
        )
        child = self.session_mgr.get_session(rec.delegation_id, user_id=UNSCOPED)  # unscoped: a tracked child, off the bus
        pending = child._pending_questions.get(question_id) if child else None
        # `unblocks` when the child is mid-turn, holding a turn slot, waiting
        # inside a call for this answer (a connector action's confirmation).
        # Making the parent wait for a slot would wait on the child that waits
        # for it (multi-tenancy-gaps.md §7.5). An `octox ask` child has ended
        # its turn and holds nothing, so the parent queues like any turn.
        unblocks = pending is None or not pending.answer_as_turn
        try:
            await self.session_mgr.start_message(
                rec.parent_session_id, prompt, unblocks=unblocks
            )
        except Exception:
            logger.exception(
                "Failed to inject delegation %s question into parent %s",
                rec.delegation_id,
                rec.parent_session_id,
            )

    @staticmethod
    def _render_question_body(questions: list[dict[str, Any]]) -> str:
        """Render the AskUserQuestion payload into a human-readable
        block the parent's model can reason over. We render every
        question in the batch, but answering currently applies the
        parent's `choice` to the FIRST question only — see
        `answer_pending_question`."""
        if not questions:
            return "(no question text — child sent an empty payload)"
        lines: list[str] = []
        for i, q in enumerate(questions, start=1):
            qtext = q.get("question") or "(no question text)"
            header = q.get("header")
            multi = bool(q.get("multiSelect"))
            options = q.get("options") or []
            lines.append(f"Question {i}: {qtext}")
            if header:
                lines.append(f"  (header: {header})")
            for opt in options:
                label = (opt or {}).get("label") or "?"
                desc = (opt or {}).get("description")
                if desc:
                    lines.append(f"  - {label}: {desc}")
                else:
                    lines.append(f"  - {label}")
            mode = "multi-select" if multi else "single-choice"
            lines.append(f"  ({mode}; pass the chosen label as `choice`.)")
        return "\n".join(lines)

    async def answer_pending_question(
        self, delegation_id: str, choice: str, user_id: str | None
    ) -> dict[str, Any]:
        """Drain the oldest pending question on the delegation's child
        session by feeding it the parent's chosen label.

        Multiple-question batches are rare (`octox ask` accepts
        1-4 questions per call; the common shape is 1). When there
        are >1 we apply `choice` to the first question and leave the
        rest with empty `selected` — same defaulting the human UI
        does when the user skips an option."""
        if self.session_mgr is None:
            raise DelegationError(
                "DelegationManager not bound", status_code=500
            )
        rec = self._records.get(delegation_id)
        if rec is None:
            raise DelegationError(
                f"No delegation {delegation_id!r}", status_code=404
            )
        if rec.state != "running":
            raise DelegationError(
                f"Delegation {delegation_id!r} is {rec.state} — no "
                f"pending question to answer",
                status_code=409,
            )
        child = self.session_mgr.get_session(rec.delegation_id, user_id=user_id)
        if child is None:
            raise DelegationError(
                "Child session no longer alive", status_code=404
            )
        if not child._pending_questions:
            raise DelegationError(
                "No pending question on the child session",
                status_code=409,
            )
        question_id, pending = next(iter(child._pending_questions.items()))
        choice = (choice or "").strip()
        if not choice:
            raise DelegationError(
                "`choice` must be a non-empty string", status_code=400
            )
        answers = [{"selected": [choice], "text": None}]
        # Pad multi-question batches with empty selections; same shape
        # the frontend submits when a user clicks-through without
        # answering some entries.
        for _ in pending.questions[1:]:
            answers.append({"selected": [], "text": None})
        ok = await self.session_mgr.answer_question(
            rec.delegation_id, question_id, answers
        )
        if not ok:
            # Race: the human UI answered between our get and our set.
            raise DelegationError(
                "Question already answered by another path",
                status_code=409,
            )
        return {
            "delegation_id": delegation_id,
            "question_id": question_id,
            "choice": choice,
            "ok": True,
        }

    async def _inject_terminal(self, rec: DelegationRunState) -> None:
        """Push the terminal turn into the parent session.

        Routed through ``start_message`` so it queues behind any
        in-flight parent turn (the same property bg-task delivery
        relies on). The marker prefix is structured text so the
        parent's model can disambiguate when multiple delegations are
        live concurrently, and so the frontend can detect and render
        it as a special card once Phase 4 lands.

        Idempotent. The ``_terminal_injected`` flag ensures that
        even if two terminal-producing events race (a `result` from
        the child + a `cancel_delegation` from the parent, or a
        `result` and an `error` from a crashing child), exactly one
        ``[agent-…]`` turn lands in the parent session.
        """
        assert self.session_mgr is not None
        if rec._terminal_injected:
            return
        rec._terminal_injected = True
        # How a delegation ENDED, not just how long it took — the question that
        # matters when a chain misbehaves (§9 G1).
        _mon_record(_MonEvent(
            kind="delegation",
            session_id=getattr(rec, "parent_session_id", None),
            ok=getattr(rec, "state", "") not in ("error", "cancelled"),
            error_code=getattr(rec, "state", None),
            detail={"delegation_id": getattr(rec, "delegation_id", None)},
        ))
        if rec.state == "completed":
            body = ("".join(rec.captured_text)).strip()
            if not body:
                body = "(child session ended without producing any text)"
            prompt = (
                f"[agent-reply:{rec.target_agent_name} "
                f"delegation={rec.delegation_id}]\n{body}"
            )
        else:
            reason = rec.error or rec.state
            prompt = (
                f"[agent-error:{rec.target_agent_name} "
                f"delegation={rec.delegation_id} reason={reason}]\n"
                f"(child session ended in state {rec.state!r})"
            )
        try:
            await self.session_mgr.start_message(
                rec.parent_session_id, prompt
            )
        except Exception:
            # The parent may have been deleted while the child was
            # running; that's a tolerable race — we just log it. The
            # record stays in our registry so the API can still report
            # the terminal state.
            logger.exception(
                "Failed to inject delegation %s terminal into parent %s",
                rec.delegation_id,
                rec.parent_session_id,
            )
        # Regardless of whether the parent notification above
        # succeeded (it may not, if the parent itself was deleted
        # while the child was running — in which case we already
        # logged), the delegation child is now done with the chain
        # and can be archived (plan §5.2). We deliberately archive
        # HERE, not from session_manager's idle hook, because an
        # intermediate delegation parent (Vera in Octo→Vera→Pete) is
        # "idle" while waiting for its own child's reply — archiving
        # on idle would break the nested chain (Vera would vanish
        # before Pete's reply could reach her).
        try:
            await self.session_mgr.auto_archive_scheduled_session(
                rec.delegation_id
            )
        except Exception:
            logger.exception(
                "Failed to auto-archive delegation child %s after "
                "terminal injection",
                rec.delegation_id,
            )


# Module-level singleton (mirrors the session_manager / bg_tasks
# pattern). Wired in main.py's lifespan with .bind(...).
delegation_manager = DelegationManager()
