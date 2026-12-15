"""An Agent telling its person something on their devices (docs/plans/agent-notify.md).

`octox notify "<title>" [--body …] [--quiet]` is the one way. Whether a turn
may is decided here, from what the turn is, never from what the Agent says:

* **A schedule's fire** may only when that schedule's switch is on
  (`schedules.notify`, the person's to flip on the Schedules page). The run is
  known by the turn it is (`Session._turn_schedule_id`, set from the fire), or
  — for a later turn of a fresh schedule session, a bg task's result say — by
  the schedule whose last run that session is.
* **A conversation's turn** may: the person is working with the Agent, and
  telling them a two-hour job is done is the point.
* **A delegate's, a Channel's or a running app's** may not — the same three
  `octox ask` never reaches the person's devices from
  (`SessionManager._NOT_THE_PERSONS`): a delegate answers the Agent that asked
  it, a Channel's conversation is in the outside app, an app's in the app.

Whether to, within that, is the Agent's own judgement. An Agent cannot tell
its person more than `HOURLY_CAP` times in an hour, so a watch with a broken
condition cannot ring a phone all night.

Every notification is recorded (`agent_notifications`) whether or not a device
was there to show it: the record is what the Schedules page's "last told you"
reads and what the cap counts.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .scoping import UNSCOPED

if TYPE_CHECKING:
    from .database import Database
    from .sessions import Session

logger = logging.getLogger(__name__)

AGENT_NOTIFY = "agent_notify"

# How many times one Agent may tell its person in an hour.
HOURLY_CAP = 10

TITLE_MAX = 120
BODY_MAX = 400

# Origins whose turns never reach the person's devices, and why — said to the
# Agent, which then knows where its words should go instead.
_NOT_THE_PERSONS: dict[str, str] = {
    "delegation": (
        "This session is another Agent's request: tell the Agent that asked, "
        "in your reply. It decides whether the person is told."
    ),
    "channel": (
        "This conversation is in an outside app: your reply reaches the person "
        "there."
    ),
    "app": (
        "This conversation is a running app's: your reply goes back to the app, "
        "which tells the person its own way."
    ),
}


@dataclass(frozen=True)
class Outcome:
    sent: bool
    devices: int
    schedule_id: str | None
    note: str
    notification_id: str | None = None


class _Gone:
    """A turn of a schedule run whose schedule no longer exists."""


GONE = _Gone()


async def schedule_of_turn(db: Database, session: Session) -> dict[str, Any] | None | _Gone:
    """The schedule whose fire this turn is part of: its row; None when the
    turn is the conversation's own; `GONE` when it belongs to a schedule run
    whose schedule is gone (deleted, or a one-time one already done)."""
    rows: list[dict[str, Any]] | None = None
    schedule_id = session._turn_schedule_id
    if schedule_id is None and session.origin == "schedule":
        rows = await db.load_schedules(user_id=UNSCOPED)  # unscoped: matched by this session's id, which the caller owns
        row = next((r for r in rows if r.get("last_run_session_id") == session.id), None)
        return row if row is not None else GONE
    if schedule_id is None:
        return None
    rows = await db.load_schedules(user_id=UNSCOPED)  # unscoped: the id came from this session's own turn
    row = next((r for r in rows if r["id"] == schedule_id), None)
    return row if row is not None else GONE


async def notify(
    *,
    db: Database,
    notifier_manager: Any,
    session: Session,
    title: str,
    body: str = "",
    quiet: bool = False,
    now: datetime | None = None,
) -> Outcome:
    """Tell the person of `session` — or say why not."""
    title = " ".join(title.split())[:TITLE_MAX]
    body = body.strip()[:BODY_MAX]
    now = now or datetime.now(UTC)

    why_not = _NOT_THE_PERSONS.get(session.origin)
    if why_not is not None:
        return Outcome(False, 0, None, f"Not sent. {why_not}")

    schedule = await schedule_of_turn(db, session)
    if isinstance(schedule, _Gone):
        return Outcome(
            False,
            0,
            None,
            "Not sent: this run's schedule no longer exists. Leave the result "
            "in this conversation for the user to read.",
        )
    schedule_id = schedule["id"] if schedule else None
    if schedule and not schedule.get("notify"):
        return Outcome(
            False,
            0,
            schedule_id,
            f"Not sent: notifications are off for the schedule "
            f"“{schedule.get('name')}”. The user turns them on on "
            f"the Schedules page; leave the result in this conversation for "
            f"them to read.",
        )

    if session.agent_id is not None:
        since = (now - timedelta(hours=1)).isoformat()
        if await db.count_agent_notifications_since(session.agent_id, since) >= HOURLY_CAP:
            return Outcome(
                False,
                0,
                schedule_id,
                f"Not sent: you have told the user {HOURLY_CAP} times in the "
                f"last hour, the most an Agent may. Leave it in this "
                f"conversation.",
            )

    agent = await db.get_agent(session.agent_id, session.user_id) if session.agent_id else None
    who = (agent or {}).get("name") or "Your Agent"
    devices = 0
    if notifier_manager is not None:
        from .notifiers import NotifierEvent

        try:
            devices = await notifier_manager.fire(
                NotifierEvent(
                    type=AGENT_NOTIFY,
                    title=f"{who} · {title}",
                    message=body,
                    session_id=session.id,
                    session_name=session.name,
                    extra={
                        "agent": who,
                        "schedule_id": schedule_id,
                        "quiet": quiet,
                    },
                ),
                session.user_id,
            )
        except Exception:
            logger.exception("notification failed for session %s", session.id)

    nid = uuid.uuid4().hex[:12]
    await db.record_agent_notification(
        notification_id=nid,
        user_id=session.user_id,
        agent_id=session.agent_id,
        session_id=session.id,
        schedule_id=schedule_id,
        title=title,
        body=body,
        quiet=quiet,
        devices=devices,
        created_at=now.isoformat(),
    )
    if devices:
        note = f"Sent to {devices} of the user's device{'s' if devices != 1 else ''}."
    else:
        note = (
            "Recorded, but no device of the user's has notifications on, so "
            "nothing rang: they will see it in this conversation."
        )
    return Outcome(True, devices, schedule_id, note, nid)
