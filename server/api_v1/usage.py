"""`/api/v1/usage` — what the account spent, by engine, Agent and model
(docs/plans/usage.md §7).

The person's, like their conversations: rows are their own account's, and a
session caller sees the Agents it `may_read_agent`, the rest folded into one
`~other` group so a total stays the total. The calendar — the person's time
zone, and a week that starts on the day and hour a plan resets — is applied
here to the hourly sums the database returns.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, status

from ..deps import SessionMgr
from ..harness import backend_display_name
from .caller import Caller, require
from .models import UsageBucket, UsageCounts, UsageGroup, UsageSession, UsageSummary
from .paging import window_start

router = APIRouter(prefix="/usage", tags=["v1"])

By = Literal["backend", "agent", "model"]
Per = Literal["day", "week"]
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_COUNT_KEYS = tuple(UsageCounts.model_fields)
_NO_AGENT = {
    "~outside": "Outside Octopus",
    "~unplaced": "Not placed",
    "~other": "Other Agents",
}

Since = Query(
    "30d",
    description="How far back (7d, 30d, 90d…), or `all`; ignored when `from` is given",
)
From = Query(None, alias="from", description="ISO time the range starts at")
SplitBy = Query("backend", description="Split by engine, Agent or model")
PerQ = Query("week", description="One bucket per day or week")
Tz = Query("UTC", description="IANA time zone the calendar is read in")
WeekStart = Query("mon", description="The weekday a week starts on (mon…sun)")
WeekHour = Query(0, ge=0, le=23, description="The hour a week starts at")
SessionLimit = Query(20, ge=1, le=200, description="At most this many sessions")
To = Query(None, alias="to", description="ISO time the range ends before (default now)")


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown time zone {tz!r}"
        ) from None


def _iso(value: str, what: str) -> datetime:
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unreadable {what} time {value!r}"
        ) from None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _range(since: str, start: str | None, end: str | None) -> tuple[datetime | None, datetime]:
    stop = _iso(end, "end") if end else datetime.now(UTC)
    if start:
        return _iso(start, "start"), stop
    if since == "all":
        return None, stop
    return datetime.fromtimestamp(window_start(since), UTC), stop


def _db(session_manager: SessionMgr) -> Any:
    db = session_manager.db
    if db is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database not ready")
    return db


def _add(into: dict[str, Any], row: dict[str, Any]) -> None:
    for k in _COUNT_KEYS:
        into[k] = into.get(k, 0) + (row.get(k) or 0)


def _bucket_start(t: datetime, per: str, zone: ZoneInfo, week_start: int, week_hour: int) -> datetime:
    local = t.astimezone(zone)
    if per == "day":
        return local.replace(hour=0, minute=0, second=0, microsecond=0)
    back = (local.weekday() - week_start) % 7
    start = (local - timedelta(days=back)).replace(hour=week_hour, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=7)
    return start


async def _labels(db: Any, caller: Caller, by: str, keys: set[str]) -> dict[str, str]:
    if by == "backend":
        return {k: backend_display_name(k) for k in keys}
    if by == "model":
        return {k: k or "Unknown model" for k in keys}
    agents = {
        a["id"]: a.get("name") or a["id"]
        for a in await db.load_agents(include_archived=True, user_id=caller.user_id)
    }
    return {k: _NO_AGENT.get(k) or agents.get(k) or "A deleted Agent" for k in keys}


def _fold(caller: Caller, by: str, key: Any) -> str:
    """The group a record's key is shown under, for this caller."""
    key = "" if key is None else str(key)
    if by == "agent" and not key.startswith("~") and not caller.may_read_agent(key):
        return "~other"
    return key


@router.get("/summary", response_model=UsageSummary)
async def summary(
    caller: Annotated[Caller, require("usage:read")],
    session_manager: SessionMgr,
    since: str = Since,
    start: str | None = From,
    end: str | None = To,
    by: By = SplitBy,
    per: Per = PerQ,
    tz: str = Tz,
    week_start: str = WeekStart,
    week_hour: int = WeekHour,
):
    """Totals, the split by `by`, and a bucket per day or week."""
    if week_start not in _WEEKDAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "week_start is mon…sun")
    zone = _zone(tz)
    lo, hi = _range(since, start, end)
    if lo is not None and start is None:
        # A range given as "the last 30 days" starts where its first day or
        # week does, so no bucket is drawn half-empty (usage.md §7).
        lo = _bucket_start(lo, per, zone, _WEEKDAYS.index(week_start), week_hour).astimezone(UTC)
    db = _db(session_manager)
    lo_s = lo.isoformat() if lo else None
    hourly = await db.usage_hourly(caller.user_id, lo_s, hi.isoformat(), by)
    groups: dict[str, dict[str, Any]] = defaultdict(dict)
    buckets: dict[datetime, dict[str, Any]] = {}
    totals: dict[str, Any] = {}
    for row in hourly:
        key = _fold(caller, by, row["key"])
        _add(groups[key], row)
        _add(totals, row)
        hour = datetime.fromisoformat(row["hour"] + ":00:00+00:00")
        b = _bucket_start(hour, per, zone, _WEEKDAYS.index(week_start), week_hour)
        bucket = buckets.setdefault(b, {"by_group": defaultdict(float)})
        _add(bucket, row)
        bucket["by_group"][key] += row["cost_usd"]
    spans = {
        _fold(caller, by, g["key"]): g
        for g in await db.usage_groups(caller.user_id, lo_s, hi.isoformat(), by)
    }
    labels = await _labels(db, caller, by, set(groups))
    first_at, _ = await db.usage_bounds(caller.user_id)
    return UsageSummary(
        start=lo_s,
        end=hi.isoformat(),
        tz=tz,
        per=per,
        by=by,
        first_at=first_at,
        totals=UsageCounts(**totals),
        groups=sorted(
            (
                UsageGroup(
                    key=k, label=labels.get(k, k), **v,
                    first_at=(spans.get(k) or {}).get("first_at"),
                    last_at=(spans.get(k) or {}).get("last_at"),
                )
                for k, v in groups.items()
            ),
            key=lambda g: -g.cost_usd,
        ),
        buckets=[
            UsageBucket(
                start=b.isoformat(),
                by_group={k: round(v, 6) for k, v in d.pop("by_group").items()},
                **d,
            )
            for b, d in sorted(buckets.items())
        ],
    )


@router.get("/sessions", response_model=list[UsageSession])
async def sessions(
    caller: Annotated[Caller, require("usage:read")],
    session_manager: SessionMgr,
    since: str = Since,
    start: str | None = From,
    end: str | None = To,
    limit: int = SessionLimit,
):
    """The sessions that spent most in the range, most first."""
    lo, hi = _range(since, start, end)
    db = _db(session_manager)
    rows = [
        r for r in await db.usage_groups(
            caller.user_id, lo.isoformat() if lo else None, hi.isoformat(), "session"
        )
        if r["key"]
    ]
    ids = [r["key"] for r in rows]
    owners = await db.usage_session_agents(caller.user_id, ids)
    rows = [r for r in rows if caller.may_read_agent(owners.get(r["key"], (None, ""))[0])]
    rows.sort(key=lambda r: -r["cost_usd"])
    rows = rows[:limit]
    names = await db.usage_session_names([r["key"] for r in rows])
    agent_names = {
        a["id"]: a.get("name")
        for a in await db.load_agents(include_archived=True, user_id=caller.user_id)
    }
    out = []
    for r in rows:
        agent, backend = owners.get(r["key"], (None, ""))
        counts = {k: r[k] for k in _COUNT_KEYS}
        out.append(UsageSession(
            session_id=r["key"],
            name=names.get(r["key"]),
            agent_id=agent,
            agent_name=agent_names.get(agent) if agent else None,
            backend=backend,
            first_at=r["first_at"],
            last_at=r["last_at"],
            **counts,
        ))
    return out
