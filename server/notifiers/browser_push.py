"""Browser push notifier — one browser on one device, subscribed by its
person (docs/plans/browser-notifications.md, `server/webpush.py`).

It takes only what someone must act on: an Agent asking its person. A device
the person subscribed long ago keeps working until they turn it off there, or
the browser drops the subscription — the push service then answers 404/410
and the target is removed, rather than tried on every question for ever.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .. import webpush
from .base import NotifierBase, NotifierEvent

QUESTION_PENDING = "question_pending"


class BrowserPushNotifier(NotifierBase):
    type = "browser_push"
    # Only what must be seen. Every push has to show a notification (Chrome
    # shows one of its own for a push that does not, Safari counts it against
    # the site), so a question answered elsewhere is closed by the page, not
    # by a second push.
    events = frozenset({QUESTION_PENDING})

    def __init__(
        self,
        *,
        id: str,
        label: str,
        config: dict[str, Any],
        keys: Callable[[], Awaitable[webpush.VapidKeys]],
        on_gone: Callable[[str], Awaitable[None]],
    ) -> None:
        super().__init__(id=id, label=label, config=config)
        self._keys = keys
        self._on_gone = on_gone

    async def send(self, event: NotifierEvent) -> None:
        subscription = webpush.Subscription.parse(self.config)
        extra = event.extra or {}
        payload: dict[str, Any] = {
            "type": event.type,
            "title": event.title,
            "body": event.message,
            "session_id": event.session_id,
            "question_id": extra.get("question_id"),
        }
        # A push not yet delivered is replaced by a later one about the same
        # question.
        topic = f"q:{extra.get('question_id') or event.session_id}"
        result = await webpush.send(
            subscription,
            payload,
            await self._keys(),
            subject=str(self.config.get("origin") or "https://octopus.invalid"),
            topic=topic,
        )
        if result.gone:
            await self._on_gone(self.id)
