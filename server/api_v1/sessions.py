"""`/api/v1/sessions` — the account's sessions and their transcripts (octo-cli.md §7.1).

Read-only. A session caller reads across its account (§2.3): an agent looking
at what another of its account's sessions did is the point of the surface —
except the sessions of an agent it may not read (ledger-and-agentboard.md §5),
which are left out of lists and 404 everywhere else.
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from ..deps import SessionMgr
from ..sessions import Session, SessionManager
from .agents import readable_agent
from .caller import Caller, readable_agent_only, require
from .models import MessageItem, SessionShow, SessionSummary, TranscriptPage
from .paging import CursorParam, Limit, Page, page_descending

router = APIRouter(prefix="/sessions", tags=["v1"])

# Inline & Spill (agent-router-and-channels.md §2): what one message carries
# unless the caller asks for all of it.
TEXT_CAP = 2000
INPUT_CAP = 1000
MESSAGES_DEFAULT = 50
MESSAGES_MAX = 200


def _value(v: Any) -> Any:
    return v.value if isinstance(v, Enum) else v


def _live_summary(s: Session) -> SessionSummary:
    return SessionSummary(
        id=s.id,
        name=s.name,
        agent_id=s.agent_id,
        status=_value(s.status),
        origin=s.origin or "user",
        backend=_value(s.backend),
        model=s.model,
        created_at=s.created_at,
        message_count=s._message_count,
        archived=False,
        parent_session_id=s.parent_session_id,
        app_id=s.app_id,
    )


def _archived_summary(row: dict[str, Any]) -> SessionSummary:
    return SessionSummary(
        id=row["id"],
        name=row["name"],
        agent_id=row.get("agent_id"),
        status=_value(row.get("status") or "idle"),
        origin=row.get("origin") or "user",
        backend=_value(row.get("backend") or "claude-code"),
        model=row.get("model"),
        created_at=row["created_at"],
        message_count=row.get("message_count") or 0,
        archived=True,
        parent_session_id=row.get("parent_session_id"),
        app_id=row.get("app_id"),
    )


@router.get("", response_model=Page[SessionSummary])
async def list_sessions(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("sessions:read")],
    agent: str | None = Query(None, description="An agent's id or exact name"),
    status_: str | None = Query(None, alias="status", description="idle | running | waiting_approval"),
    origin: str | None = Query(None, description="user | schedule | delegation | fork | application | app"),
    archived: bool = Query(False, description="Include archived sessions"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Newest first."""
    items = [_live_summary(s) for s in session_manager.list_sessions(caller.user_id)]
    if archived:
        items += [
            _archived_summary(r)
            for r in await session_manager.list_archived_sessions(caller.user_id)
        ]
    items = [s for s in items if caller.may_read_agent(s.agent_id)]
    if agent is not None:
        agent_id = (await readable_agent(agent, caller))["id"]
        items = [s for s in items if s.agent_id == agent_id]
    if status_ is not None:
        items = [s for s in items if s.status == status_]
    if origin is not None:
        items = [s for s in items if s.origin == origin]
    page, nxt = page_descending(items, lambda s: (s.created_at, s.id), cursor, limit)
    page = [await _refs_shown(session_manager, caller, s) for s in page]
    return Page[SessionSummary](items=page, next_cursor=nxt)


async def require_readable_session(
    session_manager: SessionManager, caller: Caller, session_id: str
) -> None:
    """404 unless this caller's account owns the session, live or archived,
    and the caller may read its agent's work."""
    if not await session_manager.session_belongs_to(session_id, caller.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if caller.readable_agents is None:
        return
    live = session_manager.get_session(session_id, caller.user_id)
    if live is not None:
        agent_id = live.agent_id
    else:
        row = await session_manager.db.get_session_row(session_id) if session_manager.db else None
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
        agent_id = row.get("agent_id")
    readable_agent_only(caller, agent_id, "Session")


async def session_ref(
    session_manager: SessionManager, caller: Caller, session_id: str | None
) -> str | None:
    """A session id as another record points at it — a delegation's asking
    session, a fork's source — shown only to a caller who may read that
    session. A delegation's child belongs to the agent that was asked, so a
    session of that agent sees it, but the session that asked may be a private
    agent's (ledger-and-agentboard.md §5): the pointer is the private agent's
    work, and goes."""
    if not session_id or caller.readable_agents is None:
        return session_id
    try:
        await require_readable_session(session_manager, caller, session_id)
    except HTTPException:
        return None
    return session_id


async def _refs_shown(
    session_manager: SessionManager, caller: Caller, s: SessionSummary
) -> SessionSummary:
    parent = await session_ref(session_manager, caller, s.parent_session_id)
    return s if parent == s.parent_session_id else s.model_copy(update={"parent_session_id": parent})


@router.get("/{session_id}", response_model=SessionShow)
async def show_session(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("sessions:read")],
    session_id: str,
):
    await require_readable_session(session_manager, caller, session_id)
    s = session_manager.get_session(session_id, caller.user_id)
    if s is not None:
        return SessionShow(
            **(await _refs_shown(session_manager, caller, _live_summary(s))).model_dump(),
            working_dir=s.working_dir,
            delegation_request=s.delegation_request,
            forked_from_session_id=await session_ref(
                session_manager, caller, s.forked_from_session_id
            ),
            queued_messages=len(s._pending_queue),
            pending_questions=len(s._pending_questions),
        )
    db = session_manager.db
    assert db is not None  # session_belongs_to answered from it
    row = next(
        r
        for r in await db.load_sessions(include_archived=True, user_id=caller.user_id)
        if r["id"] == session_id
    )
    row = {**row, "message_count": await db.count_messages(session_id)}
    return SessionShow(
        **(await _refs_shown(session_manager, caller, _archived_summary(row))).model_dump(),
        working_dir=row["working_dir"],
        delegation_request=row.get("delegation_request"),
        forked_from_session_id=await session_ref(
            session_manager, caller, row.get("forked_from_session_id")
        ),
    )


def _text(content: Any) -> str | None:
    """A message's words. Blocks that are not text are named, not dropped,
    so a reader knows an image or a document was there."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                kind = block.get("type")
                if kind == "text" or (kind is None and "text" in block):
                    parts.append(str(block.get("text") or ""))
                elif kind == "tool_result":
                    parts.append(_text(block.get("content")) or "")
                else:
                    parts.append(f"[{kind or 'block'}]")
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def to_item(raw: dict[str, Any], *, full: bool) -> MessageItem:
    text = _text(raw.get("content"))
    tool_input: Any = raw.get("tool_input")
    truncated = False
    if not full:
        if text is not None and len(text) > TEXT_CAP:
            text = text[:TEXT_CAP] + "…"
            truncated = True
        if tool_input is not None:
            encoded = json.dumps(tool_input, ensure_ascii=False)
            if len(encoded) > INPUT_CAP:
                # The cut input is no longer an object; say so by handing back
                # the start of its JSON as a string.
                tool_input = encoded[:INPUT_CAP] + "…"
                truncated = True
    return MessageItem(
        seq=raw.get("seq") or 0,
        role=_value(raw.get("role")),
        type=raw.get("type") or "text",
        created_at=raw.get("created_at"),
        text=text,
        tool_name=raw.get("tool_name"),
        tool_use_id=raw.get("tool_use_id"),
        tool_input=tool_input,
        is_error=raw.get("is_error"),
        attachments=[a.get("filename", "") for a in raw.get("attachments") or [] if isinstance(a, dict)],
        truncated=truncated,
    )


@router.get("/{session_id}/messages", response_model=TranscriptPage)
async def read_messages(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("sessions:read")],
    session_id: str,
    tail: int | None = Query(None, ge=1, le=MESSAGES_MAX, description="The newest N (the default, N = limit)"),
    before: int | None = Query(None, ge=0, description="Messages with seq < this, newest last"),
    after: int | None = Query(None, ge=-1, description="Messages with seq > this, oldest first"),
    limit: int = Query(MESSAGES_DEFAULT, ge=1, le=MESSAGES_MAX),
    full: bool = Query(False, description="Do not cut long text or tool input"),
):
    """A window of the transcript, oldest first. At most one of `tail`,
    `before`, `after`."""
    if sum(x is not None for x in (tail, before, after)) > 1:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Pass at most one of `tail`, `before` and `after`.",
        )
    await require_readable_session(session_manager, caller, session_id)
    db = session_manager.db
    if db is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no database")
    total = await db.count_messages(session_id)

    if after is not None:
        raw = await db.load_messages(session_id, limit=limit + 1, offset=after + 1)
        raw = [m for m in raw if (m.get("seq") or 0) > after]
        page = raw[:limit]
    elif before is not None:
        if before == 0:
            page = []
        else:
            raw = await db.load_messages(
                session_id, limit=limit, max_seq=before - 1, newest_first=True
            )
            page = raw
    else:
        n = tail or limit
        page = await db.load_messages(session_id, limit=n, newest_first=True)

    items = [to_item(m, full=full) for m in page]
    oldest = items[0].seq if items else None
    newest = items[-1].seq if items else None
    if items:
        has_older = items[0].seq > 0
        has_newer = items[-1].seq < total - 1
    elif after is not None:
        has_older, has_newer = after >= 0 and total > 0, False
    elif before is not None:
        has_older, has_newer = False, before < total
    else:
        has_older = has_newer = False
    return TranscriptPage(
        items=items,
        oldest_seq=oldest,
        newest_seq=newest,
        has_older=has_older,
        has_newer=has_newer,
    )
