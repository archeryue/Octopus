"""Questions the model asks the human, and tool-approval decisions.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/plans/polish-2026-09.md §3 A1). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from ..config import settings
from ..models import MessageContent, MessageRole
from .base import (
    PendingQuestion,
    QuestionOutcome,
    Session,
    SessionManagerBase,
    logger,
)


class QuestionsMixin(SessionManagerBase):

    async def create_pending_question(
        self,
        session_id: str,
        questions: list[dict[str, Any]],
        *,
        answer_as_turn: bool = False,
    ) -> str | None:
        """Record a question for the session's person: generates a
        question_id, records the pending question, broadcasts the
        `question_request` WS event so the frontend renders the form, and
        schedules the auto-answer timeout. Returns the question_id.

        `answer_as_turn` is an agent's own question (`octo ask`, octo-cli.md
        §8.3): its answer starts a new turn. Otherwise something waits for the
        answer inside its own call (`wait_for_question_answer`), as a
        connector action's confirmation does.
        """
        session = self.sessions.get(session_id)
        if session is None:
            return None
        question_id = uuid.uuid4().hex[:16]
        session._pending_questions[question_id] = PendingQuestion(
            question_id=question_id,
            questions=questions,
            answer_as_turn=answer_as_turn,
        )
        session._pending_question_events[question_id] = asyncio.Event()

        # Persist + broadcast a `question_request` matching the shape the
        # frontend already expects. The persisted MessageContent makes
        # the question visible in chat history on reconnect.
        msg = MessageContent(
            role=MessageRole.assistant,
            type="question_request",
            tool_name="AskUserQuestion",
            tool_use_id=question_id,
            tool_input={"questions": questions},
        )
        msg_seq = await self._persist_message(session, msg)
        event: dict[str, Any] = {
            "type": "question_request",
            "session_id": session.id,
            "question_id": question_id,
            "questions": questions,
        }
        if msg_seq is not None:
            event["seq"] = msg_seq
        await self._broadcast(event)
        self._schedule_question_timeout(session, question_id)
        return question_id

    async def wait_for_question_answer(
        self,
        session_id: str,
        question_id: str,
        timeout: float = 60.0,
    ) -> str | None:
        """Long-poll waiter behind `GET …/questions/{qid}/answer`, which a
        connector action's call loops on while it waits for the Confirm.

        Returns the answer text when the user (or auto-answer) submits,
        None on timeout. The caller retries on None until it gets an answer
        or hits its own outer limit.
        """
        session = self.sessions.get(session_id)
        if session is None:
            return None
        ev = session._pending_question_events.get(question_id)
        if ev is None:
            # Already-delivered case: answer might be sitting in the
            # answers dict from a fast delivery; return immediately.
            ans = session._pending_question_answers.get(question_id)
            return ans
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
        except TimeoutError:
            return None
        return session._pending_question_answers.get(question_id)

    async def answer_question(
        self,
        session_id: str,
        question_id: str,
        answers: list[dict[str, Any]],
        *,
        by_person: bool = False,
    ) -> bool:
        """Called by the frontend (REST or legacy WS) when the user
        submits answers to the form, and by a parent agent answering its
        delegate. Formats them, stores the text,
        wakes any waiting MCP-server long-poll via the asyncio.Event,
        persists the chat history entry, and broadcasts the WS event.

        `by_person` is the caller's to assert, and only the routes a person's
        bearer reaches do (`QuestionOutcome`). It defaults to False so a new
        caller is an agent until it says otherwise.
        """
        session = self.sessions.get(session_id)
        if not session:
            return False
        pending = session._pending_questions.get(question_id)
        if pending is None:
            return False
        answer_text = self._format_answers(pending.questions, answers)
        outcome = QuestionOutcome(
            selected=tuple(
                self._selected_labels(answers[i] if i < len(answers) else {})
                for i in range(len(pending.questions))
            ),
            auto=False,
            by_person=by_person,
        )
        return await self._deliver_question_answer(
            session, question_id, answer_text, auto=False, outcome=outcome
        )

    @staticmethod
    def _selected_labels(answer: dict[str, Any]) -> tuple[str, ...] | None:
        """The labels one answer selected; None when it was free text, which
        reads the same to the model but is not a click on an option."""
        if answer.get("text"):
            return None
        selected = answer.get("selected") or []
        if isinstance(selected, str):
            selected = [selected]
        return tuple(str(s) for s in selected)

    def question_outcome(self, session_id: str, question_id: str) -> QuestionOutcome | None:
        """How a question of this session was answered, or None while it is
        unanswered (or was never this session's)."""
        session = self.sessions.get(session_id)
        if session is None:
            return None
        return session._question_outcomes.get(question_id)

    async def _deliver_question_answer(
        self,
        session: Session,
        question_id: str,
        answer_text: str,
        *,
        auto: bool,
        outcome: QuestionOutcome | None = None,
    ) -> bool:
        """Common path for both human and timeout-driven answers.

        Sets the per-question Event so a waiter's long-poll unblocks.
        Persists the user-visible question_answer chat entry, broadcasts the
        WS event with the `auto` flag set when the timeout fired. For an
        agent's own question (`answer_as_turn`), the answer then reaches the
        model as a new turn, through the same path a bg result and an agent's
        reply take.
        """
        self._cancel_question_timer(session, question_id)

        # Stash the text + signal the waiter. Even if no MCP long-poll
        # is currently waiting (e.g. the MCP request retried just now),
        # the answer sits in the answers dict for the next poll.
        session._pending_question_answers[question_id] = answer_text
        session._question_outcomes[question_id] = outcome or QuestionOutcome(
            selected=(), auto=auto, by_person=False
        )
        ev = session._pending_question_events.get(question_id)
        if ev is not None:
            ev.set()

        ans_msg = MessageContent(
            role=MessageRole.user,
            type="question_answer",
            tool_use_id=question_id,
            content=answer_text,
        )
        ans_seq = await self._persist_message(session, ans_msg)
        event: dict[str, Any] = {
            "type": "question_answer",
            "session_id": session.id,
            "question_id": question_id,
            "content": answer_text,
        }
        if auto:
            event["auto"] = True
        if ans_seq is not None:
            event["seq"] = ans_seq
        await self._broadcast(event)

        # Keep the answer text around briefly for any in-flight MCP
        # long-poll that arrives just AFTER set() — it'll fetch from
        # the answers dict directly. We clean up at session reset /
        # delete / archive instead of immediately, since a stale
        # answer dict entry is cheap.
        pending = session._pending_questions.pop(question_id, None)
        if pending is not None and pending.answer_as_turn:
            await self._answer_as_turn(session, question_id, answer_text)
        return True

    # The marker an answer's turn starts with: what the harness guides tell
    # the model to expect, and what the UI reads as a turn nobody typed
    # (web/src/lib/injectedTurns.ts).
    USER_ANSWER_PREFIX = "[user-answer"

    async def _answer_as_turn(self, session: Session, question_id: str, answer_text: str) -> None:
        """Start the turn that hands an `octo ask` answer to the model.

        Queued behind a turn still running, as every injection is
        (`start_message`), so an answer given while the asking turn is still
        wrapping up arrives right after it. A session that has gone since
        has nowhere to take it; that is logged, not raised, because the
        person's answer is already recorded in the transcript.
        """
        prompt = f"{self.USER_ANSWER_PREFIX} question={question_id}]\n{answer_text}"
        try:
            await self.start_message(session.id, prompt)
        except Exception:
            logger.exception(
                "Could not deliver the answer to question %s in session %s",
                question_id,
                session.id,
            )

    def _schedule_question_timeout(self, session: Session, question_id: str) -> None:
        timeout = settings.ask_user_question_timeout_seconds
        if timeout <= 0:
            return  # auto-answer disabled
        # Replace any existing timer for this question_id — defensive,
        # we don't expect the same id to be emitted twice.
        self._cancel_question_timer(session, question_id)
        task = asyncio.create_task(
            self._auto_answer_after(session, question_id, timeout),
            name=f"auto-answer-{session.id}-{question_id}",
        )
        session._question_timers[question_id] = task

    def _cancel_question_timer(self, session: Session, question_id: str) -> None:
        task = session._question_timers.pop(question_id, None)
        if task and not task.done():
            task.cancel()

    def _cancel_all_question_timers(self, session: Session) -> None:
        for task in list(session._question_timers.values()):
            if not task.done():
                task.cancel()
        session._question_timers.clear()

    async def _auto_answer_after(
        self, session: Session, question_id: str, timeout: float
    ) -> None:
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return  # the user (or a cleanup path) cancelled us first
        # The user might have answered during the sleep — re-check.
        if question_id not in session._pending_questions:
            return
        # Pop our own timer entry so _deliver_question_answer doesn't
        # try to cancel a task that's currently running (self).
        session._question_timers.pop(question_id, None)
        try:
            await self._deliver_question_answer(
                session, question_id, self.AUTO_ANSWER_TEXT, auto=True
            )
        except Exception:
            logger.exception(
                "Auto-answer for session %s question %s failed",
                session.id,
                question_id,
            )

    @staticmethod
    def _format_answers(
        questions: list[dict[str, Any]], answers: list[dict[str, Any]]
    ) -> str:
        """Render the user's answers as a string Claude can read.

        `answers` is a list aligned with `questions`; each entry has
        either {"selected": [labels]} or {"text": "free-form"}.
        """
        lines: list[str] = []
        for i, q in enumerate(questions):
            question_text = q.get("question", "")
            ans = answers[i] if i < len(answers) else {}
            if ans.get("text"):
                lines.append(f"Q: {question_text}\nA: {ans['text']}")
            else:
                selected = ans.get("selected") or []
                if isinstance(selected, str):
                    selected = [selected]
                lines.append(
                    f"Q: {question_text}\nA: {', '.join(selected) if selected else '(no answer)'}"
                )
        return "\n\n".join(lines)

    async def approve_tool(self, session_id: str, tool_use_id: str) -> bool:
        """Legacy SDK-era hook. The CLI-direct backend handles tool
        permissions internally, so this is effectively a no-op."""
        session = self.sessions.get(session_id)
        if not session:
            return False
        pending = session._pending_approvals.get(tool_use_id)
        if not pending or pending.future.done():
            return False
        pending.future.set_result(True)
        return True

    async def deny_tool(
        self, session_id: str, tool_use_id: str, reason: str = ""
    ) -> bool:
        """Legacy SDK-era hook. The CLI-direct backend handles tool
        permissions internally, so this is effectively a no-op."""
        session = self.sessions.get(session_id)
        if not session:
            return False
        pending = session._pending_approvals.get(tool_use_id)
        if not pending or pending.future.done():
            return False
        pending.future.set_result(False)
        return True
