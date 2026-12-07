"""The server's own recent log records, kept in memory (octo-cli.md §7.5).

An operator reading why something failed used to run `journalctl -u …`. In
the Docker image there is no journald a process inside the container can
read, and an agent doing the nightly check has no business holding a shell
on the host anyway. So the process keeps what it logged, bounded, and serves
it through `/api/v1/monitor/logs` to whoever holds `monitor:read`.

- **Bounded**: the newest `capacity` records; older ones fall off. A restart
  empties it — `/monitor/server`'s `started_at` says when that was.
- **Not the access log**: every request is already an `http` event in the
  metrics store, with its route, status and duration.
- **Bearers redacted**: a message that quotes an `Authorization` header or a
  `?token=` query keeps its shape and loses the secret.
"""

from __future__ import annotations

import itertools
import logging
import re
import threading
from collections import deque
from dataclasses import dataclass

from ..log_redaction import ACCESS_LOGGER, redact_query

CAPACITY = 5000

_BEARER = re.compile(r"(Bearer\s+)[^\s\"',]+", re.IGNORECASE)
_URLISH = re.compile(r"\S*\?\S+")


@dataclass(frozen=True)
class LogRecord:
    seq: int
    ts: float
    level: str
    levelno: int
    logger: str
    message: str


def _redact(text: str) -> str:
    text = _BEARER.sub(r"\1[redacted]", text)
    return _URLISH.sub(lambda m: redact_query(m.group(0)), text)


class LogBuffer(logging.Handler):
    def __init__(self, capacity: int = CAPACITY) -> None:
        super().__init__(level=logging.INFO)
        self._records: deque[LogRecord] = deque(maxlen=capacity)
        self._seq = itertools.count(1)
        # `logging` calls handlers from any thread (a worker-thread tool body,
        # the runtime's readers); a deque append is atomic, the seq is not.
        self._guard = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == ACCESS_LOGGER:
            return
        try:
            message = record.getMessage()
            if record.exc_info:
                message = f"{message}\n{logging.Formatter().formatException(record.exc_info)}"
            elif record.exc_text:
                message = f"{message}\n{record.exc_text}"
            message = _redact(message)
            with self._guard:
                self._records.append(
                    LogRecord(
                        seq=next(self._seq),
                        ts=record.created,
                        level=record.levelname,
                        levelno=record.levelno,
                        logger=record.name,
                        message=message,
                    )
                )
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)

    def query(
        self,
        *,
        since: float | None = None,
        min_level: int = logging.INFO,
        logger: str | None = None,
        contains: str | None = None,
        after_seq: int | None = None,
        limit: int = 200,
    ) -> tuple[list[LogRecord], bool]:
        """Matching records, oldest first, and whether more matched than
        `limit` (the newest `limit` are the ones returned)."""
        with self._guard:
            records = list(self._records)
        needle = contains.lower() if contains else None
        hits = [
            r
            for r in records
            if r.levelno >= min_level
            and (since is None or r.ts >= since)
            and (after_seq is None or r.seq > after_seq)
            and (logger is None or r.logger == logger or r.logger.startswith(logger + "."))
            and (needle is None or needle in r.message.lower())
        ]
        return hits[-limit:], len(hits) > limit

    def clear(self) -> None:
        with self._guard:
            self._records.clear()


log_buffer = LogBuffer()


def install(root: logging.Logger | None = None) -> None:
    """Attach the buffer to the root logger, once."""
    target = root or logging.getLogger()
    if log_buffer not in target.handlers:
        target.addHandler(log_buffer)
