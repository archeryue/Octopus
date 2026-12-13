import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from ..deps import SessionMgr, browser_user_for
from ..instance import instance
from ..sessions import SessionManager
from ..sessions.turns import QuotaExceeded

logger = logging.getLogger(__name__)

# A browser's id for a message its person sent (interaction-review.md §1.1).
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _client_id(data: dict) -> str | None:
    """The browser's id for a message its person sent, if it is one."""
    raw = data.get("client_id")
    return raw if isinstance(raw, str) and _CLIENT_ID.match(raw) else None


def _sent_as(client_id: str | None) -> dict[str, str]:
    """The id on an answer about that message, when the browser gave one."""
    return {"client_id": client_id} if client_id else {}


router = APIRouter()

Send = Callable[[dict[str, Any]], Awaitable[None]]

# Every message the browser sends that acts on a session. Each one names its
# session, and each is resolved through the caller's account before anything
# happens (multi-tenancy-gaps.md X1).
_SESSION_ACTIONS = frozenset(
    {"send_message", "interrupt", "approve_tool", "deny_tool", "answer_question"}
)


@router.websocket("/ws")
async def websocket_endpoint(session_manager: SessionMgr, ws: WebSocket, token: str = Query(...)):
    """The live stream, for one account.

    This compared the ticket to `OCTOPUS_AUTH_TOKEN` directly rather than going
    through `verify_ws_token` — so it would have kept accepting the retired
    global token and rejecting the session bearers everything else had moved to.
    A WebSocket cannot send an Authorization header, which is why the ticket is
    a query parameter, and why this path has to be kept in step by hand.

    Only a person's own bearer opens it (`browser_user_for`), never an agent's
    MCP scope bearer.
    """
    # Accept first, THEN close on a bad token. Closing *before* accept makes
    # the browser see a failed handshake (onclose code 1006), not the 4001 the
    # client keys "this token is dead" on — so it retried forever and the page
    # sat on an empty main view with no way to reach sign-in. Accepting first
    # lets a real 4001 close frame through, which the client turns into the
    # sign-in screen.
    allowed, user_id = await browser_user_for(token)
    await ws.accept()
    if not allowed:
        await ws.close(code=4001, reason="Unauthorized")
        return
    logger.info("WebSocket client connected")

    conn_id = uuid.uuid4().hex

    async def broadcast(msg: dict):
        try:
            await ws.send_json(msg)
        except (WebSocketDisconnect, RuntimeError):
            # The client is gone, or Starlette already sent the close frame.
            # Normal: a browser tab closing mid-broadcast lands here, and the
            # unsubscribe below is what actually cleans up.
            pass
        except Exception:
            logger.debug("broadcast to %s failed", conn_id, exc_info=True)

    # Subscribed *as this account*: the bus then routes frames by owner, so a
    # session belonging to somebody else never reaches this socket (§7).
    session_manager.on_broadcast(conn_id, broadcast, user_id)
    # Where the install stands — passive copy, draining for a release — so a
    # page opened mid-drain shows the banner without waiting for a change.
    await broadcast(instance.state())

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await ws.send_json({"type": "error", "message": "Invalid JSON"})
                continue
            if not isinstance(data, dict):
                await ws.send_json({"type": "error", "message": "Invalid message"})
                continue
            await handle_client_message(session_manager, user_id, data, ws.send_json)

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
    except Exception:
        logger.exception("WebSocket error")
    finally:
        session_manager.remove_broadcast(conn_id)


async def handle_client_message(
    session_manager: SessionManager,
    user_id: str | None,
    data: dict[str, Any],
    send: Send,
) -> None:
    """Act on one message from the browser, as `user_id`.

    The session a message names is resolved through the caller's account
    first, and a session that is not theirs is answered exactly like one that
    does not exist — the same "Session not found" a REST route gives, so the
    socket cannot be used to probe for other accounts' ids either. Before
    accounts exist `user_id` is None and every session is the operator's.
    """
    msg_type = data.get("type")
    if msg_type not in _SESSION_ACTIONS:
        logger.debug("Ignoring unknown client message type: %s", msg_type)
        return

    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        await send({"type": "error", "message": "session_id required"})
        return
    if session_manager.get_session(session_id, user_id) is None:
        sent_as = _sent_as(_client_id(data)) if msg_type == "send_message" else {}
        await send({"type": "error", "session_id": session_id, "message": "Session not found", **sent_as})
        return

    if msg_type == "send_message":
        content = data.get("content", "")
        # The browser's id for this message (interaction-review.md §1.1): it
        # is acknowledged, and a repeat of it starts nothing.
        client_id = _client_id(data)
        raw_aids = data.get("attachment_ids") or []
        attachment_ids = (
            [a for a in raw_aids if isinstance(a, str)]
            if isinstance(raw_aids, list)
            else []
        )
        # Allow attachment-only turns (no text), but require *some*
        # signal so we don't kick a backend turn off an empty payload.
        if not content and not attachment_ids:
            await send({"type": "error", "message": "session_id and content required", **_sent_as(client_id)})
            return
        received = {"type": "message_received", "session_id": session_id, "client_id": client_id}
        db = session_manager.db
        if client_id and not await db.claim_client_message(session_id, client_id):
            # Sent again because the answer was lost, not the message.
            await send({**received, "duplicate": True})
            return
        try:
            # The only steerable caller: this is a person typing.
            # Everything else that injects a turn (bg results,
            # delegation replies, schedules) needs its own
            # turn, not to land inside an unrelated one.
            await session_manager.start_message(
                session_id,
                content,
                attachment_ids=attachment_ids,
                steerable=True,
                interactive=True,
                client_id=client_id,
            )
            if client_id:
                await send(received)
        except QuotaExceeded as e:
            # Its own branch: this is "you, shortly" rather than
            # "that request was wrong", and the difference is what the
            # person needs to read (multi-tenancy.md §8).
            if client_id:
                await db.release_client_message(session_id, client_id)
            await send({"type": "error", "session_id": session_id, "message": str(e), **_sent_as(client_id)})
        except ValueError as e:
            if client_id:
                await db.release_client_message(session_id, client_id)
            await send({"type": "error", "session_id": session_id, "message": str(e), **_sent_as(client_id)})

    elif msg_type == "interrupt":
        await session_manager.interrupt(session_id)

    elif msg_type == "approve_tool":
        tool_use_id = data.get("tool_use_id")
        if tool_use_id:
            ok = await session_manager.approve_tool(session_id, tool_use_id)
            if not ok:
                await send({
                    "type": "error",
                    "session_id": session_id,
                    "message": "No pending approval found",
                })

    elif msg_type == "deny_tool":
        tool_use_id = data.get("tool_use_id")
        reason = data.get("reason", "")
        if tool_use_id:
            ok = await session_manager.deny_tool(session_id, tool_use_id, reason)
            if not ok:
                await send({
                    "type": "error",
                    "session_id": session_id,
                    "message": "No pending approval found",
                })

    elif msg_type == "answer_question":
        question_id = data.get("question_id")
        answers = data.get("answers")
        if question_id and isinstance(answers, list):
            # Only a person's bearer opens the socket (`browser_user_for`).
            ok = await session_manager.answer_question(
                session_id, question_id, answers, by_person=True
            )
            if not ok:
                await send({
                    "type": "error",
                    "session_id": session_id,
                    "message": "No pending question found",
                })
