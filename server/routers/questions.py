"""Answering a question put to the person, and waiting for that answer.

A question is created in two ways, neither of them here: an agent's own `octo
ask` (`POST /api/v1/questions`, whose answer comes back as a new turn —
octo-cli.md §8.3), and a connector action asking the person to Confirm
(`connector_actions`, whose call waits for the answer). Two endpoints:

  GET  /api/sessions/{id}/questions/{question_id}/answer
      Long-polled by the connector action's MCP tool while its call waits for
      the Confirm. Blocks on an asyncio.Event until the answer is submitted (or
      the per-call timeout hits). Returns `{answer: "..."}`, or 408 on timeout
      so the tool can retry; it retries until it gets an answer or the
      session-level auto-answer timer fires.

  POST /api/sessions/{id}/questions/{question_id}/answer
      The person submitting the form. Routes into
      session_manager.answer_question(), which persists the answer, broadcasts
      the question_answer WS event, and delivers it: by waking the long-poll, or
      as the agent's next turn.

Auth: same bearer-token model as every other API surface.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import verify_token
from ..deps import CallerScope, ScopeUser, SessionMgr

router = APIRouter(prefix="/api/sessions", tags=["questions"])


class AnswerItem(BaseModel):
    """One entry in the frontend's answer submission. Mirrors the
    legacy WS answer_question payload so existing UI code keeps
    working."""
    selected: list[str] | None = None
    text: str | None = None


class SubmitAnswerRequest(BaseModel):
    answers: list[AnswerItem]


@router.get("/{session_id}/questions/{question_id}/answer")
async def wait_for_answer(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    question_id: str,
    timeout: float = 60.0,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """The connector action's long-poll. Returns when the person (or the
    session-level auto-answer timeout) submits. 408 on per-call timeout —
    the caller loops and retries."""
    # Tells the request monitor this call's duration is the user's think
    # time and its 408 is "no answer yet", not a slow or failing request.
    request.state.long_poll = True
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    # Cap timeout so a misbehaving caller can't park a connection
    # forever. 5 min is plenty given the auto-answer default is 30 min.
    timeout = min(max(timeout, 1.0), 300.0)
    answer = await session_manager.wait_for_question_answer(
        session_id, question_id, timeout=timeout
    )
    if answer is None:
        # Distinguishable status code so the caller loops vs. errors.
        raise HTTPException(status.HTTP_408_REQUEST_TIMEOUT, "no answer yet")
    return {"answer": answer}


@router.post("/{session_id}/questions/{question_id}/answer")
async def submit_answer(
    session_manager: SessionMgr,
    session_id: str,
    question_id: str,
    req: SubmitAnswerRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """Frontend-facing. The user pressed submit; route into the
    session_manager which formats the answer, persists the chat
    entry, broadcasts the question_answer WS event, and delivers the
    answer — waking a long-poll, or starting the agent's next turn."""
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    ok = await session_manager.answer_question(
        session_id,
        question_id,
        [a.model_dump() for a in req.answers],
        # A person's bearer, not an agent's tool call: an agent answering its
        # own question must not count as its owner's confirmation (§5 of
        # endlexapi-connector.md).
        by_person=caller is None,
    )
    if not ok:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Question not found or already answered",
        )
    return {"ok": True}
