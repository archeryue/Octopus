"""History: what the engines kept of the turns before usage was recorded
(docs/plans/usage.md §6).

Each engine's profile names its own reader (`usage_history`); this module only
decides where to look, whose a record is, and when to stop. It runs once per
install, in the background, and takes only records from before live recording
began (`recorder.LIVE_SINCE`), so a turn is never counted twice; every row is
`INSERT OR IGNORE` on its source key, so a run that stopped part-way resumes.

Placement (§6.3), in order: the record's engine session is a session's current
resume id; else it ran in a working directory during the life of exactly one
session there (that session), or of several sessions of one Agent (that
Agent); else it is "outside" Octopus (no session ever ran there) or
"unplaced". The owner is the session's, else the account whose directory the
work ran under, else the install's first admin.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..harness import HistoryUsage, UsageHistoryContext, all_backends, get_harness
from ..runtime import get_runtime
from .recorder import LIVE_SINCE, row_for

if TYPE_CHECKING:
    from ..db import Database

logger = logging.getLogger(__name__)

#: The `history_state` key set when a backfill has finished.
DONE = "usage_backfilled_at"

#: How long after a session's last recorded activity a record in its
#: directory is still taken as its work — the Ledger's activity is the last
#: event it saw, and an engine's last write can trail it.
_SLACK = timedelta(minutes=30)

_BATCH = 500
_USER_DIR = re.compile(r"/users/([0-9a-f]{12})(?:/|$)")


def _parse(at: str | None) -> datetime | None:
    if not at:
        return None
    try:
        t = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


@dataclass
class _Place:
    user_id: str | None
    session_id: str | None
    agent_id: str | None
    placement: str
    credential_id: str | None = None


@dataclass
class Placer:
    """Where history records go, from the install's sessions and sign-ins."""

    sessions: list[dict[str, Any]]
    credentials: list[dict[str, Any]]
    people: list[str]
    admin: str | None
    by_resume: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_dir: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    cred_owner: dict[str, str | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for s in self.sessions:
            if s.get("claude_session_id"):
                self.by_resume[s["claude_session_id"]] = s
            if s.get("working_dir"):
                self.by_dir[s["working_dir"].rstrip("/")].append(s)
        self.cred_owner = {c["id"]: c["user_id"] for c in self.credentials}

    def _owner_of_path(self, path: str | None) -> str | None:
        if not path:
            return None
        m = _USER_DIR.search(path)
        return m.group(1) if m and m.group(1) in self.people else None

    def place(self, backend: str, record: HistoryUsage) -> _Place:
        cred = record.credential_id
        for resume in (record.engine_session, record.parent_engine_session):
            s = self.by_resume.get(resume) if resume else None
            if s is not None:
                return _Place(s["user_id"], s["id"], s["agent_id"], "session", cred or s.get("credential_id"))
        fallback_owner = (
            self.cred_owner.get(cred) if cred else None
        ) or self._owner_of_path(record.working_dir) or self.admin
        wd = (record.working_dir or "").rstrip("/")
        here = self.by_dir.get(wd, []) if wd else []
        if not here:
            return _Place(fallback_owner, None, None, "outside", cred)
        at = _parse(record.at)
        live = []
        for s in here:
            start = _parse(s.get("created_at"))
            end = _parse(s.get("last_activity_at")) or start
            if at and start and end and start - _SLACK <= at <= end + _SLACK:
                live.append(s)
        same_engine = [s for s in live if s.get("backend") == backend] or live
        if len(same_engine) == 1:
            s = same_engine[0]
            return _Place(s["user_id"], s["id"], s["agent_id"], "session", cred)
        agents = {s.get("agent_id") for s in same_engine}
        if same_engine and len(agents) == 1:
            s = same_engine[0]
            return _Place(s["user_id"], None, s.get("agent_id"), "agent", cred)
        owners = {s.get("user_id") for s in (same_engine or here)}
        owner = owners.pop() if len(owners) == 1 else fallback_owner
        return _Place(owner, None, None, "unplaced", cred)


def _homes(backend: str, tenant: str | None, credentials: list[dict[str, Any]]) -> tuple[tuple[str | None, str], ...]:
    profile = get_harness(backend).profile
    if profile.credential_home is None:
        return ()
    return tuple(
        (c["id"], profile.credential_home(tenant, c["id"]))
        for c in credentials
        if c["backend"] == backend and c["user_id"] == tenant
    )


async def backfill(db: Database) -> int:
    """Read every engine's history into `usage_records`. Returns how many
    records were added. Safe to run again: nothing is added twice."""
    cutoff_raw = await db.history_state(LIVE_SINCE)
    if cutoff_raw is None:
        cutoff_raw = datetime.now(UTC).isoformat()
        await db.set_history_state(LIVE_SINCE, cutoff_raw)
    cutoff = _parse(cutoff_raw)
    people, admin = await db.usage_placement_people()
    credentials = await db.usage_placement_credentials()
    placer = Placer(
        sessions=await db.usage_placement_sessions(),
        credentials=credentials,
        people=people,
        admin=admin,
    )
    rt = get_runtime()
    tenants: list[str | None] = list(people) if people else [None]
    added = 0
    for backend in all_backends():
        reader = get_harness(backend).profile.usage_history
        if reader is None:
            continue
        # Runtimes can share one home (a single box): a tenant whose runtime
        # home another already read is read only for its own sign-ins.
        homes_read: set[str] = set()
        for tenant in tenants:
            try:
                home = await rt.home(tenant)
            except Exception:  # noqa: BLE001 — an offline runtime is retried next start
                logger.warning("usage backfill: runtime of %s is unreachable", tenant)
                raise
            own_homes = _homes(backend, tenant, credentials)
            if home in homes_read and not own_homes:
                continue
            ctx = UsageHistoryContext(tenant=tenant, homes=own_homes)
            first_visit = home not in homes_read
            homes_read.add(home)
            batch: list[dict[str, Any]] = []
            async for record in reader(ctx):
                if not first_visit and record.credential_id is None:
                    continue  # the shared home's own records were read already
                at = _parse(record.at)
                if at is None or (cutoff is not None and at >= cutoff):
                    continue
                place = placer.place(backend, record)
                batch.append(row_for(
                    counts=record.counts,
                    model=record.model,
                    cost_from_engine=False,
                    user_id=place.user_id,
                    session_id=place.session_id,
                    agent_id=place.agent_id,
                    credential_id=place.credential_id,
                    backend=backend,
                    at=at.astimezone(UTC).isoformat(),
                    source=record.source,
                    source_key=record.source_key,
                    engine_session=record.engine_session,
                    placement=place.placement,
                ))
                if len(batch) >= _BATCH:
                    added += await db.insert_usage(batch)
                    batch = []
            added += await db.insert_usage(batch)
    return added


async def backfill_once(db: Database) -> None:
    """`backfill`, unless it has finished before; stamps it when it does."""
    if await db.history_state(DONE) is not None:
        return
    try:
        added = await backfill(db)
    except Exception:
        logger.exception("usage backfill failed; retried next start")
        return
    await db.set_history_state(DONE, datetime.now(UTC).isoformat())
    logger.info("usage backfill: %d earlier records", added)
