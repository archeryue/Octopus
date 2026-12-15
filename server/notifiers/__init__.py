"""Async notification targets — webhook, browser-push, email, etc.

A `Notifier` is a destination Octopus can poke when something happens
in the background (a session goes idle, an AskUserQuestion is pending,
a schedule fails). The framework is small on purpose: NotifierBase
defines the one method each target implements (`send`), and the
NotifierManager wires up triggers (currently: session-idle).

Concrete notifiers:
  - WebhookNotifier (server/notifiers/webhook.py): a session gone idle
  - BrowserPushNotifier (server/notifiers/browser_push.py): an Agent asking
    its person, on each device they turned notifications on

Add new types by writing a NotifierBase subclass + registering it in
NotifierManager._make.
"""

from .base import NotifierBase, NotifierEvent
from .browser_push import BrowserPushNotifier
from .manager import NotifierManager, notifier_manager
from .webhook import WebhookNotifier

__all__ = [
    "BrowserPushNotifier",
    "NotifierBase",
    "NotifierEvent",
    "NotifierManager",
    "notifier_manager",
    "WebhookNotifier",
]
