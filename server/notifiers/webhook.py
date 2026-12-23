"""Webhook notifier — POST JSON to a URL.

Minimal: no retries, no auth headers, just a fire-and-forget POST with
a 5s timeout. Errors are logged and swallowed (the manager logs at a
higher level too).
"""

from __future__ import annotations

import logging

import httpx

from .base import NotifierBase, NotifierEvent

logger = logging.getLogger(__name__)


class WebhookNotifier(NotifierBase):
    type = "webhook"
    # A session going idle, an Agent telling its person something
    # (agent-notify.md §4), and a sign-in that needs them
    # (durable-sign-ins.md §4), and an app they allowed to (agent-notify.md
    # §8): a webhook is one more place the person is told.
    events = frozenset({"session_idle", "agent_notify", "reconnect_needed", "app_notify"})

    TIMEOUT_SECONDS = 5.0

    async def send(self, event: NotifierEvent) -> None:
        url = (self.config.get("url") or "").strip()
        if not url:
            logger.warning("Webhook notifier %s has no URL configured", self.id)
            return
        payload = event.to_payload()
        try:
            async with httpx.AsyncClient(timeout=self.TIMEOUT_SECONDS) as client:
                resp = await client.post(url, json=payload)
        except Exception as e:
            logger.warning(
                "Webhook %s POST to %s failed: %s", self.id, url, e
            )
            return
        if resp.status_code >= 400:
            logger.warning(
                "Webhook %s POST to %s returned %s",
                self.id,
                url,
                resp.status_code,
            )
