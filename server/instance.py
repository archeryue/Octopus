"""This running process, as the deploy pipeline sees it (deploy-pipeline.md §7).

Three facts EndlexAPI and the UI need about the instance rather than about
anybody's data:

* **which build it is** — `release.json`, written into the image at build time;
* **whether it is passive** — serving a copy of the data (the pre-release check
  or the bak.endlex.ai mirror), so it must start nothing that acts on the world;
* **whether it is draining** — a release is waiting for the work in flight to
  finish, so nothing new may start.

All of it lives in memory. A drain ends with the process that drained, which is
the point: the next process starts undrained.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import settings

logger = logging.getLogger(__name__)

# Written by the Dockerfile (`GIT_SHA`, `RELEASE` build args). Absent when the
# server runs from a checkout, which is what "dev" reports.
RELEASE_FILE = Path(__file__).resolve().parent.parent / "release.json"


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
        delegation reply, a research report) is let through, because that work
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

    def reset(self) -> None:
        """Forget the drain — for tests, which share the singleton."""
        self.draining_since = None
        self.data_as_of = None


instance = Instance()
