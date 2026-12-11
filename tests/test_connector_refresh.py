"""Refresh failures are classified (multi-tenancy-gaps.md C7).

Every failed refresh used to mark the installation for reconnect, so a Google
503 or a timeout made the user sign in again — and broke every schedule that
used the connector until they did. Only a revoked grant does that now.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from server.connector_manager import (
    ConnectorError,
    ConnectorManager,
    ConnectorUnavailable,
    serialize_secret,
)
from server.connectors import oauth
from server.connectors.oauth import ConnectorRefreshError, post_refresh
from server.crypto import encrypt
from server.database import Database
from server.mcp_servers.connectors import _shared, gmail
from server.oauth_providers import OAuthTokenSet


class _Client:
    def __init__(self, reply: Any) -> None:
        self.reply = reply

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, data=None, headers=None):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _resp(status: int, body: Any = None, raw: bytes | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://oauth.test/token")
    if raw is not None:
        return httpx.Response(status, content=raw, request=req)
    return httpx.Response(status, json=body or {}, request=req)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "code", "revoked"),
    [
        (_resp(400, {"error": "invalid_grant"}), "invalid_grant", True),
        (_resp(401, {"error": "invalid_client"}), "invalid_client", True),
        (_resp(400, {"error": "unauthorized_client"}), "unauthorized_client", True),
        (_resp(503, raw=b"<html>busy</html>"), "http_503", False),
        (_resp(429, {}), "http_429", False),
        (_resp(500, {"error": "server_error"}), "server_error", False),
        (httpx.ConnectTimeout("slow"), "network_error", False),
    ],
)
async def test_a_refresh_failure_is_classified(monkeypatch, reply, code, revoked):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Client(reply))
    with pytest.raises(ConnectorRefreshError) as e:
        await post_refresh("https://oauth.test/token", {}, timeout=1)
    assert (e.value.code, e.value.revoked) == (code, revoked)


@pytest.fixture
async def installed(monkeypatch):
    """One Gmail installation whose token is due a refresh."""
    from server import deps

    db = Database(":memory:")
    await db.initialize()
    ts = OAuthTokenSet(access_token="old", refresh_token="rt", expires_at_epoch=time.time() - 10)
    await db.save_connector_installation(
        installation_id="i1", kind="gmail", label="g", auth_type="oauth",
        secret_encrypted=encrypt(serialize_secret(ts), await deps.data_key_for(None)),
        created_at="t", user_id=None,
    )
    mgr = ConnectorManager(db)

    async def creds(kind):
        return ("cid", "cs")

    monkeypatch.setattr(mgr, "resolve_client_creds", creds)
    yield db, mgr
    await db.close()


def _provider_fails(monkeypatch, *, code: str, revoked: bool) -> None:
    from server.connectors.gmail import GmailConnector

    async def refresh(self, **kw):
        raise ConnectorRefreshError("x", code=code, revoked=revoked)

    monkeypatch.setattr(GmailConnector.oauth.__class__, "refresh", refresh)


@pytest.mark.asyncio
async def test_a_transient_failure_leaves_the_installation_alone(installed, monkeypatch):
    db, mgr = installed
    _provider_fails(monkeypatch, code="http_503", revoked=False)
    with pytest.raises(ConnectorUnavailable):
        await mgr.get_access_token("i1", None)
    row = await db.get_connector_installation("i1", None)
    assert not row["needs_reconnect"], "a 503 marked the installation for reconnect"


@pytest.mark.asyncio
async def test_a_revoked_grant_marks_the_installation(installed, monkeypatch):
    db, mgr = installed
    _provider_fails(monkeypatch, code="invalid_grant", revoked=True)
    with pytest.raises(ConnectorError) as e:
        await mgr.get_access_token("i1", None)
    assert not isinstance(e.value, ConnectorUnavailable)
    row = await db.get_connector_installation("i1", None)
    assert row["needs_reconnect"] and row["last_refresh_error_code"] == "invalid_grant"


# --------------------------------------- a provider 401 inside a tool


class _ToolResp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self._body = body or {}
        self.text = ""
        self.content = b"x"
        self.headers: dict[str, str] = {}

    def json(self):
        return self._body


@pytest.fixture
def tool_host(monkeypatch):
    """The host's /token route, as a tool sees it."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "i1")
    state: dict[str, Any] = {"token": "stale", "fresh": "new", "forced": 0, "marked": []}

    def get(url, params=None, headers=None, timeout=None):
        if params and params.get("force_refresh"):
            state["forced"] += 1
            state["token"] = state["fresh"]
        return _ToolResp(200, {"access_token": state["token"], "expires_at_epoch": 0})

    def post(url, params=None, headers=None, timeout=None):
        state["marked"].append(params)
        return _ToolResp(204)

    monkeypatch.setattr(_shared.httpx, "get", get)
    monkeypatch.setattr(_shared.httpx, "post", post)
    return state


def test_a_provider_401_refreshes_and_retries_once(tool_host, monkeypatch):
    seen: list[str] = []

    def provider(method, url, headers=None, **kw):
        seen.append(headers["Authorization"])
        return _ToolResp(401) if headers["Authorization"] == "Bearer stale" else _ToolResp(200, {"labels": []})

    monkeypatch.setattr(gmail.httpx, "request", provider)
    out = gmail.list_labels()
    assert seen == ["Bearer stale", "Bearer new"]
    assert tool_host["forced"] == 1 and tool_host["marked"] == []
    assert "Error" not in out


def test_a_401_that_survives_a_refresh_marks_the_installation(tool_host, monkeypatch):
    tool_host["fresh"] = "stale"  # the refresh hands back the same rejected token
    monkeypatch.setattr(gmail.httpx, "request", lambda *a, **k: _ToolResp(401))
    out = gmail.list_labels()
    assert tool_host["forced"] == 1
    assert tool_host["marked"] == [{"error_code": "invalid_grant"}]
    assert "reconnect" in out.lower()


def test_a_503_from_the_host_says_try_again_not_reconnect(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "i1")
    monkeypatch.setattr(_shared.httpx, "get", lambda *a, **k: _ToolResp(503))
    out = gmail.list_labels()
    assert out == _shared.TEMPORARILY_UNAVAILABLE


def test_post_refresh_is_what_every_provider_uses():
    """No provider keeps its own copy of the old 'any failure is revocation'."""
    import inspect

    from server.connectors import discovery
    from server.connectors import gmail as gmail_conn

    assert "refresh_body" in inspect.getsource(oauth.post_refresh)
    for mod, shared in ((gmail_conn, "post_refresh"), (discovery, "refresh_body")):
        assert shared in inspect.getsource(mod)
        assert "err.code = " not in inspect.getsource(mod)
    assert oauth.REVOKED_CODES == {"invalid_grant", "invalid_client", "unauthorized_client"}
