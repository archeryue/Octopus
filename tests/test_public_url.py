"""The address outside apps and provider sign-ins are given (server/public_url.py)."""

import pytest
from starlette.requests import HTTPConnection

from server import public_url


@pytest.mark.parametrize(
    ("setting", "headers", "expected"),
    [
        (None, {"host": "octo.example"}, "http://octo.example"),
        (
            None,
            {"host": "127.0.0.1:8000", "x-forwarded-host": "octo.example", "x-forwarded-proto": "https"},
            "https://octo.example",
        ),
        (
            None,
            {"host": "octo.example", "x-forwarded-proto": "https, http"},
            "https://octo.example",
        ),
        ("https://set.example/", {"host": "octo.example"}, "https://set.example"),
    ],
)
def test_the_setting_wins_and_otherwise_the_request_says(monkeypatch, setting, headers, expected):
    monkeypatch.setattr(public_url.settings, "public_base_url", setting)
    request = HTTPConnection(
        {
            "type": "http",
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
            "path": "/",
            "query_string": b"",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )
    assert public_url.public_origin(request) == expected
