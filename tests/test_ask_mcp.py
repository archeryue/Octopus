"""The `ask.user` tool's wait for an answer (mcp_servers/ask.py)."""

from __future__ import annotations

import httpx
import pytest

from server.mcp_servers import ask


class _Resp:
    def __init__(self, status: int, body: dict | None = None) -> None:
        self.status_code = status
        self._body = body or {}
        self.text = ""

    def json(self):
        return self._body


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s1")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setattr(ask.httpx, "post", lambda *a, **k: _Resp(201, {"question_id": "q1"}))
    sleeps: list[float] = []
    monkeypatch.setattr(ask.time, "sleep", sleeps.append)
    return sleeps


_Q = [{"question": "which?", "options": [{"label": "a", "description": ""},
                                          {"label": "b", "description": ""}]}]


def test_an_unreachable_host_is_retried_with_backoff_not_in_a_tight_loop(host, monkeypatch):
    """A refused connection was retried at once, forever: one waiting
    question spun a CPU core for up to 35 minutes when the host went down."""
    replies = iter([httpx.ConnectError("refused")] * 6 + [_Resp(200, {"answer": "a"})])

    def get(*a, **k):
        r = next(replies)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(ask.httpx, "get", get)
    assert ask.ask_user(_Q) == "a"
    assert host == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_a_408_is_retried_at_once_and_resets_the_backoff(host, monkeypatch):
    replies = iter([httpx.ConnectError("refused"), _Resp(408), httpx.ConnectError("refused"),
                    _Resp(200, {"answer": "b"})])

    def get(*a, **k):
        r = next(replies)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(ask.httpx, "get", get)
    assert ask.ask_user(_Q) == "b"
    assert host == [1.0, 1.0]
