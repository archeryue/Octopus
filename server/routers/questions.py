"""Answering a question put to the person, and waiting for that answer.

A question is created in two ways, neither of them here: an agent's own `octox
ask` (`POST /api/v1/questions`, whose answer comes back as a new turn —
octo-cli.md §8.3), and a connector action asking the person to Confirm
(`connector_actions`, whose call waits for the answer). Two endpoints:

  GET  /api/sessions/{id}/questions/{question_id}/answer
      Long-polled by the connector action's MCP tool while its call waits for
      the Confirm. Blocks on an asyncio.Event until the answer is submitted, the
      question is withdrawn, the server starts stopping, or the per-call timeout
      hits. Returns `{answer: "..."}`; 408 on timeout, the only status the tool
      retries on; 410 once the question is withdrawn (the turn that asked
      ended, an interrupt, the session closed); 404 for a question this
      process never had; 503 while the server is stopping, which answers at
      once so a waiting poll cannot hold the exit.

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
    session-level auto-answer timeout) submits.

    Every other ending has its own status, so the caller knows which one is
    "ask again": 408 — no answer yet, ask again; 410 — withdrawn, it will never
    be answered (the detail says why); 404 — no such question here; 503 —
    this server is restarting, and the question goes with it."""
    # Tells the request monitor this call's duration is the user's think
    # time and its 408 is "no answer yet", not a slow or failing request.
    request.state.long_poll = True
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    # Cap timeout so a misbehaving caller can't park a connection
    # forever. 5 min is plenty given the auto-answer default is 30 min.
    timeout = min(max(timeout, 1.0), 300.0)
    waited = await session_manager.wait_for_question_answer(
        session_id, question_id, timeout=timeout
    )
    if waited.state == "answered":
        return {"answer": waited.answer}
    if waited.state == "pending":
        raise HTTPException(status.HTTP_408_REQUEST_TIMEOUT, "no answer yet")
    if waited.state == "withdrawn":
        raise HTTPException(status.HTTP_410_GONE, f"withdrawn: {waited.reason}")
    if waited.state == "stopping":
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Octopus is restarting; the question was not answered",
        )
    raise HTTPException(status.HTTP_404_NOT_FOUND, "No such question")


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
