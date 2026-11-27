"""Disconnecting withdraws the grant at the provider (multi-tenancy-gaps.md C6).

Deleting an installation removed the local rows only; the refresh token stayed
valid at Google and the GitHub grant stayed authorised.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from server import deps
from server.connector_manager import ConnectorManager, _serialize_token_set
from server.connectors.gmail import GmailOAuthProvider
from server.connectors.oauth import ConnectorRevokeError
from server.crypto import encrypt
from server.database import Database
from server.oauth_providers import OAuthTokenSet


@pytest.fixture
async def gmail_install(monkeypatch):
    db = Database(":memory:")
    await db.initialize()
    ts = OAuthTokenSet(access_token="at", refresh_token="rt-1", expires_at_epoch=time.time() + 3600)
    await db.save_connector_installation(
        installation_id="i1", kind="gmail", label="g", auth_type="oauth",
        secret_encrypted=encrypt(_serialize_token_set(ts), await deps.data_key_for(None)),
        created_at="t", user_id=None,
    )
    mgr = ConnectorManager(db)

    async def creds(kind):
        return ("cid", "cs")

    monkeypatch.setattr(mgr, "resolve_client_creds", creds)
    yield db, mgr
    await db.close()


@pytest.mark.asyncio
async def test_disconnect_revokes_with_the_refresh_token_then_deletes(gmail_install, monkeypatch):
    db, mgr = gmail_install
    calls: list[dict[str, Any]] = []

    async def revoke(self, *, client_id, client_secret, token_set):
        calls.append({"token": token_set.refresh_token, "client_id": client_id})

    monkeypatch.setattr(GmailOAuthProvider, "revoke", revoke)
    assert await mgr.delete_installation("i1", None) is True
    assert calls == [{"token": "rt-1", "client_id": "cid"}]
    assert await db.get_connector_installation("i1", None) is None


@pytest.mark.asyncio
async def test_a_failed_revoke_still_disconnects_and_says_so(gmail_install, monkeypatch):
    db, mgr = gmail_install

    async def revoke(self, **kw):
        raise ConnectorRevokeError("revoke answered HTTP 503")

    monkeypatch.setattr(GmailOAuthProvider, "revoke", revoke)
    assert await mgr.delete_installation("i1", None) is False
    assert await db.get_connector_installation("i1", None) is None


@pytest.mark.asyncio
async def test_gmail_revokes_at_googles_endpoint(monkeypatch):
    import httpx

    seen: dict[str, Any] = {}

    class Client:
        def __init__(self, **kw): ...
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def post(self, url, data=None, auth=None):
            seen.update(url=url, data=data)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    await GmailOAuthProvider().revoke(
        client_id="cid", client_secret="cs",
        token_set=OAuthTokenSet(access_token="at", refresh_token="rt", expires_at_epoch=0),
    )
    assert seen == {"url": "https://oauth2.googleapis.com/revoke", "data": {"token": "rt"}}
