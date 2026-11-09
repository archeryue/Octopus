"""Bearers never reach the access log (multi-tenancy-gaps / roadmap item 1).

`/ws?token=…`, attachment URLs and application iframes carry a bearer in the
query string, and uvicorn's access log wrote every one of them to journald in
plain text.
"""

from __future__ import annotations

import io
import logging

import pytest
from uvicorn.config import LOGGING_CONFIG, Config

from server import log_redaction
from server.log_redaction import REDACTED, RedactQuerySecrets, redact_query


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/ws?token=s3cret", f"/ws?token={REDACTED}"),
        ("/api/sessions/a/attachments/b?token=s3cret", f"/api/sessions/a/attachments/b?token={REDACTED}"),
        ("/apps/a1/index.html?token=s3cret&v=2", f"/apps/a1/index.html?token={REDACTED}&v=2"),
        ("/api/connectors/oauth/callback?code=4%2F0Ab&state=xyz",
         f"/api/connectors/oauth/callback?code={REDACTED}&state=xyz"),
        ("/x?access_token=abc", f"/x?access_token={REDACTED}"),
        ("/api/sessions", "/api/sessions"),
        ("/api/sessions?limit=50", "/api/sessions?limit=50"),
        ("/ws?", "/ws?"),
    ],
)
def test_secret_query_values_are_redacted_and_nothing_else_changes(path, expected):
    assert redact_query(path) == expected


def _access_record(path: str) -> logging.LogRecord:
    """A record shaped exactly like uvicorn's access log line."""
    return logging.LogRecord(
        name="uvicorn.access", level=logging.INFO, pathname=__file__, lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:5000", "GET", path, "1.1", 101), exc_info=None,
    )


def test_the_filter_rewrites_only_the_path_and_never_drops_a_record():
    record = _access_record("/ws?token=s3cret")
    assert RedactQuerySecrets().filter(record) is True
    assert record.getMessage() == f'127.0.0.1:5000 - "GET /ws?token={REDACTED} HTTP/1.1" 101'

    other = logging.LogRecord("x", logging.INFO, __file__, 1, "plain %s", ("text",), None)
    assert RedactQuerySecrets().filter(other) is True
    assert other.getMessage() == "plain text"


def test_the_server_installs_it_and_uvicorns_logging_setup_keeps_it():
    """Installed when the app is imported; uvicorn then configures its loggers
    (dictConfig), which replaces handlers but must leave the filter — checked
    by running uvicorn's own setup and formatting a line through its handler."""
    import server.main  # noqa: F401  (installs at import)

    access = logging.getLogger(log_redaction.ACCESS_LOGGER)
    assert any(isinstance(f, RedactQuerySecrets) for f in access.filters)

    Config(app="server.main:app", log_config=LOGGING_CONFIG).configure_logging()
    assert any(isinstance(f, RedactQuerySecrets) for f in access.filters)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    access.addHandler(handler)
    try:
        access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", "/ws?token=s3cret", "1.1", 101)
    finally:
        access.removeHandler(handler)
    line = stream.getvalue()
    assert "s3cret" not in line
    assert f"token={REDACTED}" in line


def test_install_is_idempotent():
    log_redaction.install()
    log_redaction.install()
    access = logging.getLogger(log_redaction.ACCESS_LOGGER)
    assert sum(isinstance(f, RedactQuerySecrets) for f in access.filters) == 1
