"""Keep bearers out of the access log.

A bearer has to ride in a URL wherever the browser cannot set a header: the
live stream (`/ws?token=…`), an attachment an `<img>` loads
(`/api/…/attachments/…?token=…`), an application in an iframe
(`/apps/…?token=…`). uvicorn's access log writes every request's full path, so
each of those requests put a working credential, in plain text, into journald
— readable by anyone who can read the service's logs, and kept for as long as
the journal is.

This filter rewrites the path an access-log record carries before any handler
formats it: the values of the query parameters below become `[redacted]`, and
everything else in the line — method, path, the other parameters, status —
stays as it was, so the log keeps its use for debugging.
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qsl, urlencode

# Query parameters whose values are secrets. `token` and `access_token` are
# bearers; `code` is an OAuth authorization code on its way back from a
# provider, single-use but exchangeable for one until it is.
SECRET_PARAMS = frozenset({"token", "access_token", "code"})

REDACTED = "[redacted]"

ACCESS_LOGGER = "uvicorn.access"


def redact_query(path: str) -> str:
    """`path` with the value of every secret query parameter replaced."""
    base, sep, query = path.partition("?")
    if not sep or not query:
        return path
    pairs = parse_qsl(query, keep_blank_values=True)
    if not any(name in SECRET_PARAMS for name, _ in pairs):
        return path
    redacted = [(name, REDACTED if name in SECRET_PARAMS else value) for name, value in pairs]
    return f"{base}?{urlencode(redacted, safe='[]')}"


class RedactQuerySecrets(logging.Filter):
    """Redacts the request path in a uvicorn access-log record.

    uvicorn logs each request as `'%s - "%s %s HTTP/%s" %d'` with the
    arguments `(client, method, full_path, http_version, status)`, so the path
    is the third argument. Any record of another shape passes through
    untouched; the filter never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], redact_query(args[2]), *args[3:])
        return True


def install() -> None:
    """Attach the filter to uvicorn's access logger, once."""
    logger = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, RedactQuerySecrets) for f in logger.filters):
        logger.addFilter(RedactQuerySecrets())
