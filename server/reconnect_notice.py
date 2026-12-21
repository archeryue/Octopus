"""Telling a person that a sign-in needs them (docs/plans/durable-sign-ins.md §4).

An engine's sign-in or a Connector that stops working used to be found out by
a schedule failing — the Gmail triage at 09:00, the market brief at 10:00 — and
the person learned of it from the failure, or from the nightly report. Now the
moment one flips to needing a new sign-in, and when a year-long one is two
weeks from its end, the person's devices are told, once: a tap opens the page
where it is renewed.

Sent through the notifiers like everything else an Agent or Octopus tells its
person: each browser they turned notifications on in, and their webhooks.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

logger = logging.getLogger(__name__)

RECONNECT_NEEDED = "reconnect_needed"

#: Where a tap takes the person: the page each kind is signed in again on.
PAGES = {"engine": "engines", "connector": "connectors"}


def target(what: Literal["engine", "connector"]) -> str:
    """The address a tap opens, inside Octopus (`web/src/lib/pageLink.ts`)."""
    return f"/?view={PAGES[what]}"


async def tell_reconnect(
    notifier_manager: Any,
    *,
    user_id: str | None,
    what: Literal["engine", "connector"],
    key: str,
    title: str,
    body: str,
) -> int:
    """Tell the person; returns how many of their devices it went to. A
    failure to tell is logged and never raised: the sign-in's state is what
    matters, and it is recorded whatever a push service answers."""
    if notifier_manager is None:
        return 0
    from .notifiers import NotifierEvent

    try:
        return await notifier_manager.fire(
            NotifierEvent(
                type=RECONNECT_NEEDED,
                title=title,
                message=body,
                extra={"url": target(what), "key": f"{what}:{key}"},
            ),
            user_id,
        )
    except Exception:
        logger.exception("could not tell %s that %s %s needs a new sign-in", user_id, what, key)
        return 0
