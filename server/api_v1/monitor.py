"""`/api/v1/monitor` — what the server knows about itself (octo-cli.md §7.5).

Install-wide, so `monitor:read` is an admin's (multi-tenancy.md §8). The canned
reports are `monitor/query.py`'s, the same functions the Monitor application and
`octopus monitor` serve; `events` and `samples` are the raw rows behind them,
filtered and paged, so a question no report anticipated needs no `sqlite3`;
`logs` and `server` are what an operator used to read from journald and
`systemctl`.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import Annotated, Any

import aiosqlite
from fastapi import APIRouter, HTTPException, Query, status

from .. import deps
from ..config import settings
from ..instance import instance
from ..monitor import query
from ..monitor.logbuffer import log_buffer
from .caller import Caller, require
from .models import EventItem, LogItem, LogPage, SampleItem, ServerState
from .paging import CursorParam, Limit, Page, decode_cursor, encode_cursor
from .paging import window_start as _window


async def _connect() -> aiosqlite.Connection:
    """The metrics file, read-only, opened per request: these are human-paced
    queries against a file the writer already owns."""
    if not os.path.exists(settings.metrics_db_path):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No metrics yet — the store is created when the server starts.",
        )
    return await aiosqlite.connect(f"file:{settings.metrics_db_path}?mode=ro", uri=True)

router = APIRouter(prefix="/monitor", tags=["v1"])

Window = Query("24h", description="How far back: 30m, 24h, 7d")

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}





@router.get("/server", response_model=ServerState)
async def server_state(_caller: Annotated[Caller, require("monitor:read")]):
    started = datetime.fromisoformat(instance.started_at)
    return ServerState(
        release=instance.release.release,
        sha=instance.release.sha,
        started_at=instance.started_at,
        uptime_seconds=int((datetime.now(UTC) - started).total_seconds()),
        passive=instance.passive,
        draining=instance.draining,
        draining_since=instance.draining_since,
        accounts=await deps.accounts_exist(),
    )


@router.get("/overview")
async def overview(
    _caller: Annotated[Caller, require("monitor:read")], window: str = Window
) -> dict[str, Any]:
    _window(window)
    conn = await _connect()
    try:
        return await query.overview(conn, window)
    finally:
        await conn.close()


@router.get("/reports/{name}")
async def report(
    _caller: Annotated[Caller, require("monitor:read")], name: str, window: str = Window
) -> dict[str, Any]:
    fn = query.REPORTS.get(name)
    if fn is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Unknown report {name!r}. Available: {', '.join(sorted(query.REPORTS))}",
        )
    _window(window)
    conn = await _connect()
    try:
        return {"report": name, "window": window, "rows": await fn(conn, window)}
    finally:
        await conn.close()


async def _page(
    conn: aiosqlite.Connection,
    table: str,
    where: list[str],
    params: list[Any],
    cursor: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], str | None]:
    """Newest first, keyed on rowid — the order rows were written in, and
    unique, which `ts` alone is not."""
    after = decode_cursor(cursor, arity=1)
    if after is not None:
        where = [*where, "rowid < ?"]
        params = [*params, int(after[0])]
    sql = (
        f"SELECT rowid AS id, * FROM {table} "  # noqa: S608 - table is a literal
        f"WHERE {' AND '.join(where) or '1'} ORDER BY rowid DESC LIMIT ?"
    )
    cur = await conn.execute(sql, (*params, limit + 1))
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r, strict=True)) for r in await cur.fetchall()]
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (encode_cursor([rows[-1]["id"]]) if more and rows else None)


def _json(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


@router.get("/events", response_model=Page[EventItem])
async def events(
    _caller: Annotated[Caller, require("monitor:read")],
    window: str = Window,
    kind: str | None = Query(None, description="http, turn, turn_interrupt, delegation, schedule_fire, connector_call, db_flush, …"),
    ok: bool | None = Query(None, description="Only successes (true) or failures (false)"),
    error_code: str | None = Query(None, description="e.g. 404, timeout"),
    failed: bool | None = Query(None, description="true: rows with ok = 0 or an error code"),
    route: str | None = Query(None, description="http only: the route template matches this glob, e.g. /api/sessions/*"),
    exclude_route: str | None = Query(None, description="http only: leave out routes matching this glob, e.g. /mcp/*"),
    long_poll: bool | None = Query(None, description="http only: false leaves out long-polls"),
    session: str | None = Query(None, description="A session id"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Raw events, newest first."""
    where, params = ["ts >= ?"], [_window(window)]
    if kind is not None:
        where.append("kind = ?")
        params.append(kind)
    if ok is not None:
        where.append("ok = ?")
        params.append(int(ok))
    if error_code is not None:
        where.append("error_code = ?")
        params.append(error_code)
    if failed is True:
        where.append("(ok = 0 OR error_code IS NOT NULL)")
    elif failed is False:
        where.append("(ok IS NOT 0 AND error_code IS NULL)")
    if route is not None:
        where.append("json_extract(detail, '$.route') GLOB ?")
        params.append(route)
    if exclude_route is not None:
        where.append("IFNULL(json_extract(detail, '$.route'), '') NOT GLOB ?")
        params.append(exclude_route)
    if long_poll is True:
        where.append("json_extract(detail, '$.long_poll') IS NOT NULL")
    elif long_poll is False:
        where.append("json_extract(detail, '$.long_poll') IS NULL")
    if session is not None:
        where.append("session_id = ?")
        params.append(session)
    conn = await _connect()
    try:
        rows, nxt = await _page(conn, "events", where, params, cursor, limit)
    finally:
        await conn.close()
    items = [
        EventItem(
            **{**r, "ok": None if r["ok"] is None else bool(r["ok"]), "detail": _json(r["detail"])}
        )
        for r in rows
    ]
    return Page[EventItem](items=items, next_cursor=nxt)


@router.get("/samples", response_model=Page[SampleItem])
async def samples(
    _caller: Annotated[Caller, require("monitor:read")],
    window: str = Window,
    metric: str | None = Query(None, description="server_pss_mb, engine_pss_mb, engine_process_count, held_process_count, db_size_mb, db_wal_mb, …"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Raw gauge samples (about one a minute per metric), newest first."""
    where, params = ["ts >= ?"], [_window(window)]
    if metric is not None:
        where.append("metric = ?")
        params.append(metric)
    conn = await _connect()
    try:
        rows, nxt = await _page(conn, "samples", where, params, cursor, limit)
    finally:
        await conn.close()
    items = [SampleItem(**{**r, "labels": _json(r["labels"])}) for r in rows]
    return Page[SampleItem](items=items, next_cursor=nxt)


@router.get("/logs", response_model=LogPage)
async def logs(
    _caller: Annotated[Caller, require("monitor:read")],
    window: str = Window,
    level: str = Query("info", description="The lowest level shown: debug, info, warning, error"),
    logger: str | None = Query(None, description="A logger and its children, e.g. server.scheduler"),
    contains: str | None = Query(None, description="Case-insensitive text the message contains"),
    after: int | None = Query(None, ge=0, description="Only records after this seq (to follow along)"),
    limit: int = Query(200, ge=1, le=2000),
)-> LogPage:
    """The server's own log since it started, oldest first; the newest
    `limit` when more matched (`more: true`)."""
    min_level = _LEVELS.get(level.lower())
    if min_level is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Unknown level {level!r}: use {', '.join(_LEVELS)}.",
        )
    records, more = log_buffer.query(
        since=_window(window),
        min_level=min_level,
        logger=logger,
        contains=contains,
        after_seq=after,
        limit=limit,
    )
    return LogPage(
        items=[
            LogItem(seq=r.seq, ts=r.ts, level=r.level, logger=r.logger, message=r.message)
            for r in records
        ],
        more=more,
        server_started_at=instance.started_at,
    )
