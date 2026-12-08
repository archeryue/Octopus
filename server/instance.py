"""This running process, as the deploy pipeline sees it (deploy-pipeline.md §7).

Three facts EndlexAPI and the UI need about the instance rather than about
anybody's data:

* **which build it is** — `release.json`, written into the image at build time;
* **whether it is passive** — serving a copy of the data (the pre-release check
  or the bak.endlex.ai mirror), so it must start nothing that acts on the world;
* **whether it is draining** — a release is waiting for the work in flight to
  finish, so nothing new may start;
* **whether it is stopping** — it has been told to exit (SIGTERM from `docker
  stop`, or Ctrl-C), so a request parked waiting for something must answer now.

All of it lives in memory. A drain ends with the process that drained, which is
the point: the next process starts undrained.

Stopping matters because of the order uvicorn exits in: it waits for every open
request to finish *before* it runs the application's shutdown, and it waits
without a limit unless told one. A long-poll parked for a person's answer (a
connector action's Confirm) would hold the exit until `docker stop`'s timeout
and its SIGKILL, and then nothing in `lifespan`'s teardown runs — the CLIs are
not stopped, the Ledger is not flushed, the database is not closed. So the
signal is seen the moment it arrives (`watch_exit_signals`), before uvicorn
starts waiting, and a waiter answers at once (`until_stopping`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import settings

logger = logging.getLogger(__name__)

# Written by the Dockerfile (`GIT_SHA`, `RELEASE` build args). Absent when the
# server runs from a checkout, which is what "dev" reports.
RELEASE_FILE = Path(__file__).resolve().parent.parent / "release.json"

# What uvicorn treats as "exit" (`uvicorn.server.HANDLED_SIGNALS`).
EXIT_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class TurnsRefused(ValueError):
    """A turn that this instance will not start right now.

    A ValueError for the same reason `AccountDisabled` is one: every caller that
    starts a turn already treats one as "this message cannot run" — the socket
    answers with an error frame, a route with an error status.
    """

    status_code = 503


@dataclass(frozen=True)
class Release:
    sha: str
    release: str

    @classmethod
    def load(cls, path: Path = RELEASE_FILE) -> Release:
        try:
            raw = json.loads(path.read_text())
        except FileNotFoundError:
            return cls(sha="dev", release="dev")
        except (OSError, ValueError):
            # A broken release.json is a broken image: say so in /health
            # rather than pretending to be a development checkout.
            logger.exception("release.json is unreadable")
            return cls(sha="unknown", release="unknown")
        return cls(sha=str(raw.get("sha") or "unknown"), release=str(raw.get("release") or "unknown"))


class Instance:
    def __init__(self) -> None:
        self.release = Release.load()
        self.started_at = datetime.now(UTC).isoformat()
        self.draining_since: str | None = None
        # Passive only: the newest write in the copied database, which is what
        # "data as of" means to someone looking at the mirror.
        self.data_as_of: str | None = None
        self._stopping = False
        self._stop_waiters: set[asyncio.Future[None]] = set()

    @property
    def passive(self) -> bool:
        return settings.passive

    @property
    def draining(self) -> bool:
        return self.draining_since is not None

    def state(self) -> dict[str, Any]:
        """What the browser is told (the `server_state` frame)."""
        return {
            "type": "server_state",
            "passive": self.passive,
            "draining": self.draining,
            "release": self.release.release,
            "data_as_of": self.data_as_of,
        }

    def refuse_turn(self, *, new_work: bool) -> None:
        """Raise `TurnsRefused` if a turn may not start.

        Passive refuses every turn: an agent run against a copy of the data
        would act on the world with the live install's credentials. Draining
        refuses only *new* work — a person's message, an application's request,
        a build. A continuation of work already in flight (a bg result, a
        delegation reply) is let through, because that work
        is what the drain is waiting for, and refusing its next step would
        drop it rather than let it finish.
        """
        if self.passive:
            raise TurnsRefused(
                "This is a read-only copy of Octopus; nothing runs here."
            )
        if new_work and self.draining:
            raise TurnsRefused(
                "Octopus is updating. Your message was not sent — try again in a "
                "minute."
            )

    @property
    def stopping(self) -> bool:
        return self._stopping

    def start_serving(self) -> None:
        """A server has started on this instance: it is not stopping. One per
        process in production; a test runs many against this singleton."""
        self._stopping = False

    def mark_stopping(self) -> None:
        """This process is exiting: wake everything parked in `until_stopping`.
        Idempotent."""
        if self._stopping:
            return
        self._stopping = True
        for fut in self._stop_waiters:
            if not fut.done():
                fut.set_result(None)
        self._stop_waiters.clear()

    async def until_stopping(self) -> None:
        """Return once the process is told to exit (at once if it has been).

        A future per waiter rather than one `asyncio.Event`, because an Event
        binds to the loop it is first awaited on, and tests run many loops
        against this one singleton."""
        if self._stopping:
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._stop_waiters.add(fut)
        try:
            await fut
        finally:
            self._stop_waiters.discard(fut)

    def watch_exit_signals(self) -> Callable[[], None]:
        """Mark the process stopping the moment SIGTERM or SIGINT arrives, then
        let the server's own handler run as before. Returns the undo.

        Called from `lifespan` startup, where uvicorn has already installed its
        handlers (`Server.capture_signals` wraps startup), so this chains onto
        whichever server is running — `octopus serve`, the `uvicorn` command the
        e2e suite starts, anything else. A signal handler runs between
        bytecodes on the main thread, so it only schedules the wake-up, onto
        the loop through its thread-safe door. Off the main thread (a test
        client) signals cannot be watched, and there is nothing to undo.
        """
        if threading.current_thread() is not threading.main_thread():
            return lambda: None
        loop = asyncio.get_running_loop()
        previous: dict[int, Any] = {}

        def on_exit(sig: int, frame: Any) -> None:
            loop.call_soon_threadsafe(self.mark_stopping)
            prev = previous.get(sig)
            if callable(prev):
                prev(sig, frame)
            elif prev == signal.SIG_DFL:
                # Nobody was handling it: do what the signal would have done.
                signal.signal(sig, signal.SIG_DFL)
                signal.raise_signal(sig)
            # SIG_IGN (or None, a handler not set from Python): ignored before,
            # ignored still.

        for sig in EXIT_SIGNALS:
            previous[sig] = signal.signal(sig, on_exit)

        def undo() -> None:
            for sig, prev in previous.items():
                # Only if it is still ours: the server may have put its
                # originals back already, and those must stay.
                if signal.getsignal(sig) is on_exit:
                    signal.signal(sig, prev)

        return undo

    def reset(self) -> None:
        """Forget the drain and the stop — for tests, which share the
        singleton."""
        self.draining_since = None
        self.data_as_of = None
        self._stopping = False
        self._stop_waiters.clear()


instance = Instance()
