"""An application telling its person on their devices (docs/plans/agent-notify.md §8).

An app's backend — a weight dashboard, a vault, a monitor someone built —
often knows first that something happened. With its person's grant it says so
the way an Agent does with `octox notify`: `POST $OCTOPUS_NOTIFY_API` with
`{title, body?, quiet?}` and its scoped `OCTOPUS_APP_TOKEN`.

* **Only with the person's grant.** `applications.allow_notifications` is off
  for every app, old and new, until the person turns it on on the
  Notifications page; an app asking without it is refused (403) and nothing is
  recorded. Turning it on is the person's own consent, so no Agent can do it
  for them (`person_routes.PERSON_ONLY`).
* **At most `HOURLY_CAP` an hour**, per app, so a backend stuck in a loop
  cannot ring a phone all night (429).
* **Told as the app.** The notification is titled with the app's name, one per
  app on the screen (a later one replaces the earlier), and a tap opens the
  app in Octopus (`/?app=<id>`).

Every notification sent is recorded (`app_notifications`) whether or not a
device was there to show it: the record is what the cap counts.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .agent_notify import BODY_MAX, HOURLY_CAP, TITLE_MAX

if TYPE_CHECKING:
    from .database import Database

logger = logging.getLogger(__name__)

APP_NOTIFY = "app_notify"


def app_page(app_id: str) -> str:
    """Where a tap takes the person: the app, opened in Octopus
    (`web/src/lib/pageLink.ts`)."""
    return f"/?app={app_id}"


class AppNotifyRefused(Exception):
    """The app may not tell its person now; `status_code` is the HTTP answer."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class AppNotified:
    notification_id: str
    devices: int
    #: How many more this hour, after this one.
    remaining: int


async def remaining_this_hour(db: Database, app_id: str, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    since = (now - timedelta(hours=1)).isoformat()
    return max(HOURLY_CAP - await db.count_app_notifications_since(app_id, since), 0)


async def notify(
    *,
    db: Database,
    notifier_manager: Any,
    app: dict[str, Any],
    title: str,
    body: str = "",
    quiet: bool = False,
    now: datetime | None = None,
) -> AppNotified:
    """Tell `app`'s person — or raise `AppNotifyRefused` saying why not."""
    title = " ".join(title.split())[:TITLE_MAX]
    body = body.strip()[:BODY_MAX]
    if not title:
        raise AppNotifyRefused(422, "A notification needs a title.")
    now = now or datetime.now(UTC)
    if app.get("archived"):
        raise AppNotifyRefused(403, "This app is archived.")
    if not app.get("allow_notifications"):
        raise AppNotifyRefused(
            403,
            "This app may not notify its person: they have not allowed it. "
            "They turn it on for this app on Octopus's Notifications page.",
        )
    left = await remaining_this_hour(db, app["id"], now)
    if left <= 0:
        raise AppNotifyRefused(
            429,
            f"This app has told its person {HOURLY_CAP} times in the last hour, "
            f"the most an app may.",
        )

    devices = 0
    if notifier_manager is not None:
        from .notifiers import NotifierEvent

        try:
            devices = await notifier_manager.fire(
                NotifierEvent(
                    type=APP_NOTIFY,
                    title=f"{app.get('name') or 'An app'} · {title}",
                    message=body,
                    extra={
                        "app_id": app["id"],
                        "app": app.get("name"),
                        "url": app_page(app["id"]),
                        "quiet": quiet,
                    },
                ),
                app.get("user_id"),
            )
        except Exception:
            logger.exception("notification failed for app %s", app["id"])

    nid = uuid.uuid4().hex[:12]
    await db.record_app_notification(
        notification_id=nid,
        user_id=app.get("user_id"),
        app_id=app["id"],
        title=title,
        body=body,
        quiet=quiet,
        devices=devices,
        created_at=now.isoformat(),
    )
    logger.info("app %s told its person (%d device(s)): %s", app["id"], devices, title)
    return AppNotified(nid, devices, left - 1)
