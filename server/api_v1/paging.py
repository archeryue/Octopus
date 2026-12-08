"""Pages and cursors for `/api/v1` lists (octo-cli.md §2.4, §7.1).

Every list answers `{items, next_cursor}`. The cursor is a keyset — the sort
key of the last row handed out — encoded so a client treats it as opaque.
An offset would skip a row or show one twice whenever the list moved between
two pages, which a session list does constantly.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import HTTPException, Query, status
from pydantic import BaseModel

MAX_LIMIT = 200
DEFAULT_LIMIT = 50

Limit = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="At most this many items")
CursorParam = Query(None, description="`next_cursor` from the previous page")


class Page[T](BaseModel):
    items: list[T]
    # Pass back as `cursor` for the next page; null when this was the last.
    next_cursor: str | None = None


def encode_cursor(key: Sequence[Any]) -> str:
    raw = json.dumps(list(key), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str | None, arity: int) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        key = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, binascii.Error):
        key = None
    if not isinstance(key, list) or len(key) != arity:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Malformed cursor")
    return key


def page_descending[T](
    rows: list[T], key: Callable[[T], tuple[Any, ...]], cursor: str | None, limit: int
) -> tuple[list[T], str | None]:
    """`rows` sorted newest-first by `key`, the page after `cursor`.

    For lists held in memory — sessions, schedules, agents, bg tasks — where
    the whole set is already at hand and only the page boundary matters."""
    ordered = sorted(rows, key=key, reverse=True)
    if not ordered:
        return [], None
    after = decode_cursor(cursor, arity=len(key(ordered[0])))
    if after is not None:
        bound = tuple(after)
        ordered = [r for r in ordered if key(r) < bound]
    page = ordered[:limit]
    more = len(ordered) > limit
    return page, (encode_cursor(key(page[-1])) if more and page else None)


def window_start(window: str) -> float:
    """The epoch second a window such as `30m`, `24h` or `7d` reaches back
    to. Strict, like the monitor's `query._since` is not: an agent that typed
    `24 h` must hear so rather than silently get a day of data."""
    m = re.fullmatch(r"([1-9][0-9]*)([mhd])", window)
    if m is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Unreadable window {window!r}: use a number and m, h or d (30m, 24h, 7d).",
        )
    return time.time() - int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
