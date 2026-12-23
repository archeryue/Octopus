from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response

from ..auth import verify_token
from ..deps import ScopeUser, SessionMgr
from ..harness import BackendForkNotSupported, StdinMode, get_harness
from ..models import (
    MESSAGE_WINDOW,
    BackendKind,
    CreateSessionRequest,
    DuplicateSessionRequest,
    ForkSessionRequest,
    ImportSessionRequest,
    MessageContent,
    MessagePage,
    PendingQuestionInfo,
    SessionDetail,
    SessionInfo,
    SessionUpdate,
    SubagentRun,
)
from ..session_manager import ForkError, SessionBusy, fork_info_fields
from ..sessions import SessionManager

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

# How much transcript an open returns. 46,448 messages live in this database
# across 66 sessions, and the largest single session holds 4,873 — which the
# client was handed in full every time it opened one (polish-2026-09.md §4 B2).
# The size is `models.MESSAGE_WINDOW`; the rest arrive by cursor.


def _fork_fields(s) -> dict:
    """The public fork fields for SessionInfo, from a live Session."""
    return fork_info_fields(
        backend=s.backend,
        forked_from_session_id=s.forked_from_session_id,
        fork_after_seq=s.fork_after_seq,
        fork_metadata=s.fork_metadata,
        fork_revert_record=s.fork_revert_record,
    )


def _can_steer(backend: str) -> bool:
    """Whether a turn on this backend can take a message mid-flight.

    A harness capability, derived the same way `can_fork` is: only a backend
    that takes its input on stdin has a channel to steer through
    (inline-steering.md §8). Codex keeps queue-until-idle.
    """
    try:
        return get_harness(backend).profile.stdin_mode is StdinMode.STREAM_JSON
    except Exception:
        return False


def _to_session_info(
    s, message_count: int | None = None, archived: bool = False
) -> SessionInfo:
    return SessionInfo(
        id=s.id,
        name=s.name,
        working_dir=s.working_dir,
        status=s.status,
        created_at=s.created_at,
        message_count=s._message_count if message_count is None else message_count,
        claude_session_id=s.claude_session_id,
        credential_id=s.credential_id,
        agent_id=s.agent_id,
        origin=s.origin,
        backend=s.backend,
        model=s.model,
        parent_session_id=s.parent_session_id,
        delegation_request=s.delegation_request,
        app_id=s.app_id,
        archived=archived,
        can_steer=_can_steer(s.backend),
        **_fork_fields(s),
    )


@router.get("", response_model=list[SessionInfo])
async def list_sessions(
    session_manager: SessionMgr,
    user_id: ScopeUser = None,
    include_archived: bool = Query(False),
    _: str = Depends(verify_token),
):
    live = [_to_session_info(s) for s in session_manager.list_sessions(user_id)]
    if not include_archived:
        return live
    archived = await session_manager.list_archived_sessions(user_id)
    return live + archived


def _own_session(
    session_manager: SessionManager, session_id: str, user_id: str | None
) -> None:
    """404 unless this account owns `session_id` (multi-tenancy.md §5).

    For the routes that act on a session without reading it back — fork,
    duplicate, reset, archive, delete. They pass the id straight to a manager
    method that has no idea who is asking, so the check has to happen here, in
    one named place, rather than as an `if` each of them might be written
    without.
    """
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")


async def _check_credential(
    session_manager: SessionManager,
    credential_id: str | None,
    backend: str,
    user_id: str | None,
) -> None:
    """A session may only be bound to its owner's credential, of its own
    backend.

    - Another account's credential is "not found" (404), exactly like one that
      does not exist (multi-tenancy-gaps.md H2): it used to be accepted, and the
      turn then decrypted the other account's secret into this one's CLI.
    - An unknown id is refused rather than stored, because a dangling id is a
      session that silently runs on whatever login the CLI finds (§7.1).
    - A different backend is a 400 (codex-backend.md §4.2): a Codex
      subscription cannot run a Claude session.
    """
    if not credential_id:
        return
    row = await session_manager.db.get_credential(credential_id, user_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Credential not found")
    if row["backend"] != backend:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Credential backend {row['backend']!r} does not match session "
            f"backend {backend!r}",
        )


@router.patch("/{session_id}", response_model=SessionInfo)
async def update_session(
    session_manager: SessionMgr,
    session_id: str, req: SessionUpdate, user_id: ScopeUser = None,
    _: str = Depends(verify_token)
):
    """Repoint a live session — its engine, its credential, its name and its
    model.

    The credential is the point: it used to be fixed at creation, so a lapsed
    or deleted sign-in stranded the conversation with no way back. The
    backend-match rule still applies (a Codex credential can't run a Claude
    session), and an unknown credential id is refused rather than silently
    stored, because a dangling id is exactly the state this route exists to
    get out of."""
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")

    fields = req.model_dump(exclude_unset=True)
    updates: dict[str, object] = {}

    # Another engine first (harness-errors.md §4.3); a sign-in in the same
    # request is the new engine's. The same engine is no move, and its sign-in
    # is set below as on its own.
    wanted = fields.pop("backend", None)
    if wanted is not None and BackendKind(wanted).value != session.backend:
        backend = BackendKind(wanted).value
        given = "credential_id" in fields
        cred_id = (fields.pop("credential_id") or None) if given else None
        if given:
            await _check_credential(session_manager, cred_id, backend, user_id)
        try:
            await session_manager.move_to_engine(
                session_id, backend, credential_id=cred_id, credential_given=given
            )
        except SessionBusy as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e))
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))

    if "credential_id" in fields:
        cred_id = fields["credential_id"] or None
        await _check_credential(session_manager, cred_id, session.backend, user_id)
        updates["credential_id"] = cred_id

    # `/model`. Deliberately not validated against a list: both CLIs accept
    # aliases, and new model names appear between Octopus releases — refusing an
    # unknown string would make this route the thing that needs shipping. Empty
    # means "back to the agent's model", same as null.
    if "model" in fields:
        raw = fields["model"]
        updates["model"] = (str(raw).strip() or None) if raw is not None else None

    if "name" in fields and fields["name"] is not None:
        name = str(fields["name"]).strip()
        if not name:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Session name cannot be empty"
            )
        updates["name"] = name

    previous_name = session.name
    if updates:
        await session_manager.db.update_session_field(session_id, **updates)
        for key, value in updates.items():
            setattr(session, key, value)
        if "name" in updates and session.name != previous_name:
            # Every open tab's sidebar, and the Ledger, which follows the title
            # (ledger-and-agentboard.md §3.1).
            await session_manager._broadcast(
                {
                    "type": "session_renamed",
                    "session_id": session.id,
                    "name": session.name,
                    "previous": previous_name,
                }
            )

    return _to_session_info(session)


@router.post("", response_model=SessionInfo, status_code=status.HTTP_201_CREATED)
async def create_session(
    session_manager: SessionMgr,
    req: CreateSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    # A session is owned by an agent. agent_id is required, but for exactly
    # one release we fall back to the Default Agent when the client omits it
    # (agent-refactor.md §5.4).
    agent_id = req.agent_id
    if agent_id is None:
        agent_id = (await session_manager.db.ensure_system_agent(user_id))["id"]
    # Inherit the owning agent's default backend when none is pinned. Scoped,
    # because a session takes its owner from its agent: an agent id belonging to
    # somebody else would otherwise create a session in their account.
    agent = await session_manager.db.get_agent(agent_id, user_id) if agent_id else None
    if agent_id is not None and agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    backend = (
        req.backend.value
        if req.backend is not None
        else (agent.get("backend") if agent else None) or "claude-code"
    )
    await _check_credential(session_manager, req.credential_id, backend, user_id)
    try:
        s = await session_manager.create_session(
            agent_id,
            req.name,
            req.working_dir,
            credential_id=req.credential_id,
            backend=backend,
        )
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return _to_session_info(s, message_count=0)


@router.post("/import", response_model=SessionDetail, status_code=status.HTTP_201_CREATED)
async def import_session(
    session_manager: SessionMgr,
    req: ImportSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    agent_id = req.agent_id
    if agent_id is None:
        agent_id = (await session_manager.db.ensure_system_agent(user_id))["id"]
    elif await session_manager.db.get_agent(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    await _check_credential(session_manager, req.credential_id, req.backend.value, user_id)
    s = await session_manager.import_session(
        name=req.name,
        working_dir=req.working_dir,
        claude_session_id=req.claude_session_id,
        credential_id=req.credential_id,
        messages=req.messages,
        agent_id=agent_id,
        backend=req.backend.value,
    )
    messages_raw = await session_manager.db.load_messages(s.id)
    messages = [MessageContent(**m) for m in messages_raw]
    return SessionDetail(
        id=s.id,
        name=s.name,
        working_dir=s.working_dir,
        status=s.status,
        created_at=s.created_at,
        message_count=s._message_count,
        claude_session_id=s.claude_session_id,
        credential_id=s.credential_id,
        agent_id=s.agent_id,
        origin=s.origin,
        backend=s.backend,
        model=s.model,
        parent_session_id=s.parent_session_id,
        delegation_request=s.delegation_request,
        app_id=s.app_id,
        **_fork_fields(s),
        messages=messages,
        pending_queue=[qp.prompt for qp in s._pending_queue],
        pending_questions=[
            PendingQuestionInfo(question_id=q.question_id, questions=q.questions, expires_at=q.expires_at)
            for q in s._pending_questions.values()
        ],
        subagents=[SubagentRun(**asdict(u)) for u in s._subagents.values()],
        # High-water mark: clients use this as the dedup baseline so any
        # WS event with seq < next_message_seq is treated as already
        # applied (it's in the messages list above).
        next_message_seq=s._message_count,
    )


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    # Live session: read straight from the in-memory state (includes
    # pending queue / pending questions / live status).
    s = session_manager.get_session(session_id, user_id)
    if s is not None:
        messages_raw = await session_manager.db.load_messages(
            s.id, limit=MESSAGE_WINDOW, newest_first=True
        )
        messages = [MessageContent(**m) for m in messages_raw]
        oldest = messages[0].seq if messages else None
        return SessionDetail(
            id=s.id,
            name=s.name,
            working_dir=s.working_dir,
            status=s.status,
            created_at=s.created_at,
            message_count=s._message_count,
            claude_session_id=s.claude_session_id,
            credential_id=s.credential_id,
            agent_id=s.agent_id,
            origin=s.origin,
            backend=s.backend,
            model=s.model,
            parent_session_id=s.parent_session_id,
            delegation_request=s.delegation_request,
            app_id=s.app_id,
            **_fork_fields(s),
            messages=messages,
            pending_queue=[qp.prompt for qp in s._pending_queue],
            pending_questions=[
                PendingQuestionInfo(question_id=q.question_id, questions=q.questions, expires_at=q.expires_at)
                for q in s._pending_questions.values()
            ],
            subagents=[SubagentRun(**asdict(u)) for u in s._subagents.values()],
            oldest_loaded_seq=oldest,
            # seq is dense from 0, so anything above 0 means there is older
            # transcript the window left behind.
            has_more_messages=bool(oldest),
            # High-water mark: clients use this as the dedup baseline so any
            # WS event with seq < next_message_seq is treated as already
            # applied (it's in the messages list above).
            next_message_seq=s._message_count,
        )

    # Archived session: not in memory; read history straight from DB.
    archived_detail = await session_manager.load_archived_session_detail(session_id, user_id=user_id)
    if archived_detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return archived_detail


@router.get("/{session_id}/client-messages")
async def taken_client_messages(
    session_manager: SessionMgr,
    session_id: str,
    id: list[str] = Query(default_factory=list, max_length=100),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Which of the messages this browser sent, by its own ids, Octopus has
    (interaction-review.md §1.1). Asked after a reload for the ones it never
    heard back about: those Octopus has are shown by the transcript; the rest
    were not sent."""
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found")
    return {"taken": await session_manager.db.taken_client_messages(session_id, id)}


@router.get("/{session_id}/messages", response_model=MessagePage)
async def older_messages(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    before_seq: int = Query(..., ge=0, description="Return messages with seq < this"),
    limit: int = Query(MESSAGE_WINDOW, ge=1, le=500),
    _: str = Depends(verify_token),
):
    """The page of transcript immediately before `before_seq`, oldest-first.

    Scroll-back for the windowed open above. Live and archived sessions read the
    same rows — the transcript lives in the database either way — so this does
    not care which the id refers to; it only refuses an id with no rows at all,
    which is the same 404 as opening it.

    The archived fallback has to carry the scope too. It reads the database
    rather than the in-memory map, so a bare "does a row with this id exist"
    answered *yes* for another account's session and handed over the transcript
    — the live lookup above was scoped and this one silently was not. It is the
    exact shape of leak that makes per-route scoping a bad idea, and the
    cross-tenant test is what found it.
    """
    if session_manager.db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no database")
    if session_manager.get_session(session_id, user_id) is None:
        rows = await session_manager.db.load_sessions(include_archived=True, user_id=user_id)
        owned = [
            r
            for r in rows
            if r["id"] == session_id
            and (user_id is None or r.get("user_id") == user_id)
        ]
        if not owned:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if before_seq == 0:
        return MessagePage(messages=[], oldest_loaded_seq=None, has_more_messages=False)
    raw = await session_manager.db.load_messages(
        session_id, limit=limit, max_seq=before_seq - 1, newest_first=True
    )
    messages = [MessageContent(**m) for m in raw]
    oldest = messages[0].seq if messages else None
    return MessagePage(
        messages=messages,
        oldest_loaded_seq=oldest,
        has_more_messages=bool(oldest),
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    _own_session(session_manager, session_id, user_id)
    deleted = await session_manager.delete_session(session_id)
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")


@router.get("/{session_id}/fork-preview")
async def fork_preview(
    session_manager: SessionMgr,
    session_id: str,
    rewind_to_msg_seq: int = Query(...),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Side-effect classification + revert preflight for the fork-confirm
    popover (session-rewind.md §5.6.2). Commits nothing."""
    try:
        return await session_manager.fork_preview(
            session_id, rewind_to_msg_seq, user_id
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )


@router.post(
    "/{session_id}/fork",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def fork_session(
    session_manager: SessionMgr,
    session_id: str,
    req: ForkSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Fork a session at a chosen user message (session-rewind.md §5.1).
    409 responses carry a structured `{reason, backend}` body."""
    try:
        fork = await session_manager.fork_session(
            session_id,
            req.rewind_to_msg_seq,
            revert_files=req.revert_files,
            label=req.label,
            user_id=user_id,
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )
    except BackendForkNotSupported as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "reason": "fork_not_supported_on_backend",
                "backend": e.backend,
            },
        )
    return _to_session_info(fork)


@router.post(
    "/{session_id}/duplicate",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def duplicate_session(
    session_manager: SessionMgr,
    session_id: str,
    req: DuplicateSessionRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """`/fork`: duplicate a session onto an independent full copy of its working
    directory (session-fork.md). The parent is left untouched. 409
    responses carry a structured `{reason}` / `{reason, backend}` body."""
    try:
        fork = await session_manager.duplicate_session(
            session_id, label=req.label, user_id=user_id
        )
    except ForkError as e:
        raise HTTPException(
            e.status_code, detail={"reason": e.reason, "message": str(e)}
        )
    except BackendForkNotSupported as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "reason": "fork_not_supported_on_backend",
                "backend": e.backend,
            },
        )
    return _to_session_info(fork)


@router.post(
    "/{session_id}/archive",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def archive_session(
    session_manager: SessionMgr,
    session_id: str,
    replace: bool = Query(True),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Archive the current session and return a fresh one.

    Same name / working_dir / credential_id as the archived session,
    but a brand-new id and no message history. Schedules
    mappings repoint from old to new so user-facing automation
    continues uninterrupted.

    `?replace=false` archives without a successor — the sidebar's archive
    button, which puts a conversation away rather than restarting it — and
    answers 204. Either way the history stays and `/unarchive` brings it back.
    """
    _own_session(session_manager, session_id, user_id)
    try:
        new = await session_manager.archive_session(session_id, replace=replace)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if new is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return _to_session_info(new)


@router.post("/{session_id}/unarchive", response_model=SessionInfo)
async def unarchive_session(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Bring an archived session back as a live session.

    Flips the DB row's `archived=0` and reloads it into the in-memory
    session map so writes (sendMessage, schedules, etc.) work again.
    """
    try:
        s = await session_manager.unarchive_session(session_id, user_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return _to_session_info(s)
