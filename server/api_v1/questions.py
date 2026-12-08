"""`/api/v1/questions` — an agent asking its person (octo-cli.md §8.3).

The question shows as a form in the conversation, exactly as before. The call
returns at once: the answer, or the auto-answer when nobody is there, arrives
as a new turn starting `[user-answer question=<id>]`. A shell command cannot
hold a turn open for the half hour a person may take, and every CLI limits a
command's runtime differently, so nothing waits inside the call.

A session asks only its own person.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, status

from ..deps import SessionMgr
from .caller import Caller, own_session_only, require, session_for
from .models import QuestionAsk, QuestionAsked

router = APIRouter(prefix="/questions", tags=["v1"])


@router.post("", response_model=QuestionAsked, status_code=status.HTTP_201_CREATED)
async def ask(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("questions:write")],
    req: QuestionAsk,
):
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    if session_manager.get_session(session_id, caller.user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    qid = await session_manager.create_pending_question(
        session_id,
        [q.model_dump(exclude_none=True) for q in req.questions],
        answer_as_turn=True,
    )
    if qid is None:
        # It existed a moment ago; it was archived or deleted in between.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return QuestionAsked(
        question_id=qid,
        session_id=session_id,
        note=(
            "The question is in front of the user. End your turn now; their answer "
            f"arrives as a new turn starting `[user-answer question={qid}]`."
        ),
    )
