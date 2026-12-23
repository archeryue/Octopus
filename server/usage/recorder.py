"""A turn's usage, recorded as it ends (docs/plans/usage.md §4).

Backend-neutral: each engine's parser has already turned its report into a
`TurnUsage`, and the one engine-specific question left — which model a turn
ran on when its event does not say — is the profile's `usage_model` hook.

When the report carries running totals (`cumulative`) and the same engine
session left totals on its previous turn row, the turn is the difference, per
model, which counts a sub-agent's model the turn's own counts leave out and
takes the engine's own money figure. Otherwise the turn's own counts are
priced from the list (`pricing.py`). A failure here is logged, never raised:
counting a turn must not end it.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..harness import HarnessCredential, TokenCounts, TurnUsage, get_harness
from .pricing import list_cost

if TYPE_CHECKING:
    from ..db import Database
    from ..sessions.base import Session

logger = logging.getLogger(__name__)

#: The `history_state` key naming when live recording began: history readers
#: take only what happened before it (usage.md §6.1).
LIVE_SINCE = "usage_live_since"

_COUNT_FIELDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output", "reasoning")


def counts_from(value: Any) -> TokenCounts | None:
    """`TokenCounts` from the dict `asdict` made of one, or None."""
    if not isinstance(value, dict):
        return None
    kwargs: dict[str, Any] = {}
    for k in _COUNT_FIELDS:
        v = value.get(k, 0)
        kwargs[k] = v if isinstance(v, int) else 0
    cost = value.get("cost_usd")
    kwargs["cost_usd"] = float(cost) if isinstance(cost, (int, float)) else None
    return TokenCounts(**kwargs)


def row_for(
    *,
    counts: TokenCounts,
    model: str | None,
    cost_from_engine: bool,
    **fields: Any,
) -> dict[str, Any]:
    """One `usage_records` row for `counts`, its money settled: the engine's
    own figure when it gave one, else the list price, else unpriced."""
    cost: float | None
    if cost_from_engine and counts.cost_usd is not None:
        cost, basis = max(counts.cost_usd, 0.0), "engine"
    else:
        cost = list_cost(model, counts)
        basis = "list" if cost is not None else "unpriced"
    return {
        "model": model,
        "input_tokens": counts.input,
        "cache_write_5m_tokens": counts.cache_write_5m,
        "cache_write_1h_tokens": counts.cache_write_1h,
        "cache_read_tokens": counts.cache_read,
        "output_tokens": counts.output,
        "reasoning_tokens": counts.reasoning,
        "cost_usd": cost,
        "cost_basis": basis,
        **fields,
    }


def turn_rows(
    usage: TurnUsage,
    previous: dict[str, Any] | None,
    *,
    model: str | None,
) -> list[tuple[str | None, TokenCounts, bool]]:
    """`(model, counts, cost from engine)` for each model the turn used.

    The difference from `previous` when both reports are cumulative and every
    model's counters only grew; otherwise the turn's own counts under `model`.
    """
    cumulative = usage.cumulative
    if cumulative and previous is None and _first_of_its_session(usage):
        # The engine session began with this turn: its totals are the turn,
        # sub-agents' models and the engine's own money included.
        previous = {}
    if cumulative and previous is not None:
        earlier = {k: counts_from(v) for k, v in previous.items()}
        diffs: list[tuple[str | None, TokenCounts, bool]] = []
        sane = True
        for name, now in cumulative.items():
            before = earlier.get(name) or TokenCounts(cost_usd=0.0)
            delta = now.minus(before)
            if delta.is_negative():
                sane = False
                break
            if delta.total() or (delta.cost_usd or 0) > 0:
                diffs.append((name, delta, True))
        if sane:
            return diffs
    if usage.turn.total() == 0:
        return []
    return [(model, usage.turn, False)]


def _first_of_its_session(usage: TurnUsage) -> bool:
    """Whether the running totals are only this turn's: the turn's model has
    no more in its totals than the turn itself used. A resumed conversation's
    totals carry its earlier turns, so they are larger."""
    if not usage.cumulative or usage.model not in usage.cumulative:
        return False
    total = usage.cumulative[usage.model]
    t = usage.turn
    return (
        total.input == t.input
        and total.cache_read == t.cache_read
        and total.cache_write_5m + total.cache_write_1h == t.cache_write_5m + t.cache_write_1h
        and total.output == t.output
    )


async def record_turn(
    db: Database,
    *,
    session: Session,
    usage: TurnUsage,
    credential: HarnessCredential | None,
    credential_id: str | None,
) -> None:
    """Record what one turn of `session` used. Never raises."""
    try:
        await _record_turn(db, session, usage, credential, credential_id)
    except Exception:
        logger.exception("session %s: could not record the turn's usage", session.id)


async def _record_turn(
    db: Database,
    session: Session,
    usage: TurnUsage,
    credential: HarnessCredential | None,
    credential_id: str | None,
) -> None:
    now = datetime.now(UTC).isoformat()
    if await db.history_state(LIVE_SINCE) is None:
        await db.set_history_state(LIVE_SINCE, now)
    backend = session.backend
    engine_session = session.claude_session_id
    model = usage.model
    if model is None:
        hook = get_harness(backend).profile.usage_model
        if hook is not None and engine_session:
            try:
                model = await hook(session.user_id, credential, engine_session)
            except Exception:
                logger.warning("session %s: could not read which model the turn ran on", session.id)
        model = model or session.model
    previous = (
        await db.last_usage_cumulative(backend, engine_session)
        if usage.cumulative and engine_session
        else None
    )
    parts = turn_rows(usage, previous, model=model)
    cumulative = (
        {name: asdict(c) for name, c in usage.cumulative.items()} if usage.cumulative else None
    )
    rows = []
    for i, (name, counts, from_engine) in enumerate(parts):
        rows.append(row_for(
            counts=counts,
            model=name,
            cost_from_engine=from_engine,
            user_id=session.user_id,
            session_id=session.id,
            agent_id=session.agent_id,
            credential_id=credential_id,
            backend=backend,
            at=now,
            source="turn",
            source_key=f"{session.id}:{now}:{i}",
            engine_session=engine_session,
            placement="session",
            # The running totals ride on the turn's first row, which is what
            # the next turn's difference is read from.
            cumulative=cumulative if i == 0 else None,
        ))
    if not rows and cumulative is not None:
        # Nothing new, but the totals still move the baseline forward.
        rows.append(row_for(
            counts=TokenCounts(), model=model, cost_from_engine=False,
            user_id=session.user_id, session_id=session.id, agent_id=session.agent_id,
            credential_id=credential_id, backend=backend, at=now, source="turn",
            source_key=f"{session.id}:{now}:0", engine_session=engine_session,
            placement="session", cumulative=cumulative,
        ))
    await db.insert_usage(rows)
