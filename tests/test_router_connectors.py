"""Tests for the /api/connectors routes (connectors.md §5.5 / §8): auth,
in-app OAuth-client config, catalog availability, the OAuth install flow,
installation CRUD, the internal token route, and agent-scoped enable routes."""

from __future__ import annotations

import time

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.connector_manager import ConnectorManager
from server.connectors.base import ConnectorBase
from server.connectors.registry import KIND_REGISTRY, register
from server.database import Database
from server.main import app
from server.oauth_providers import OAuthTokenSet
from server.routers import agents as agents_mod
from server.routers import connectors as connectors_mod
from server.session_manager import session_manager

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeProvider:
    kind = "fakekind"
    authorize_url = "https://fake/auth"
    token_url = "https://fake/token"
    default_scopes = ["s"]
    pkce = True

    def build_authorize_url(self, *, client_id, redirect_uri, code_challenge, state):
        return f"{self.authorize_url}?client_id={client_id}&state={state}"

    async def exchange_code(
        self, *, client_id, client_secret, code, redirect_uri, code_verifier, state
    ):
        return OAuthTokenSet("at-" + code, "rt", time.time() + 3600, scopes=["s"])

    async def refresh(self, *, client_id, client_secret, refresh_token):
        return OAuthTokenSet("at2", refresh_token, time.time() + 3600)


class FakeConnector(ConnectorBase):
    kind = "fakekind"
    display_name = "Fake"
    category = "test"
    allows_multiple = True
    oauth = FakeProvider()
    tools = ("search",)

    async def fetch_external_identity(self, token_set):
        return ("ext-1", "me@example.com")


@pytest.fixture
async def client():
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    connectors_mod.set_manager(ConnectorManager(db))

    saved = dict(KIND_REGISTRY)
    KIND_REGISTRY.clear()
    register(FakeConnector())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    KIND_REGISTRY.clear()
    KIND_REGISTRY.update(saved)
    await db.close()


async def _configure(client, kind="fakekind"):
    r = await client.put(
        f"/api/connectors/{kind}/oauth-client",
        json={"client_id": "cid", "client_secret": "csec"},
        headers=HEADERS,
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _start(client, kind="fakekind", **body):
    return await client.post(
        "/api/connectors/oauth/start", json={"kind": kind, **body}, headers=HEADERS
    )


async def _install(client, code="abc"):
    """Configure the OAuth client, then run the full OAuth flow."""
    await _configure(client)
    r = await _start(client)
    assert r.status_code == 201, r.text
    login_id = r.json()["login_id"]
    raw_state = connectors_mod._login_mgr.get(login_id).state
    cb = await client.get(
        "/api/connectors/oauth/callback",
        params={"code": code, "state": f"{login_id}:{raw_state}"},
    )
    assert cb.status_code == 200
    insts = (await client.get("/api/connectors", headers=HEADERS)).json()
    return insts[-1], login_id


async def _new_agent(client, name="Researcher"):
    r = await client.post("/api/agents", json={"name": name}, headers=HEADERS)
    assert r.status_code == 201, r.text
    return r.json()["id"]


# --- auth + catalog --------------------------------------------------------


@pytest.mark.asyncio
async def test_requires_auth(client):
    assert (await client.get("/api/connectors")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_catalog_lists_registered_kinds(client):
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=HEADERS)).json()
    }
    assert cat["fakekind"]["display_name"] == "Fake"
    assert cat["fakekind"]["available"] is False  # not configured yet


# --- in-app OAuth client config -------------------------------------------


@pytest.mark.asyncio
async def test_oauth_client_set_get_delete(client):
    g = await client.get("/api/connectors/fakekind/oauth-client", headers=HEADERS)
    assert g.status_code == 200
    assert g.json()["configured"] is False
    assert g.json()["redirect_uri"].endswith("/api/connectors/oauth/callback")
    assert "client_secret" not in g.json()  # secret never returned

    p = await _configure(client)
    assert p["configured"] is True and p["client_id"] == "cid" and p["source"] == "db"

    # Catalog availability flips on.
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=HEADERS)).json()
    }
    assert cat["fakekind"]["available"] is True

    d = await client.delete(
        "/api/connectors/fakekind/oauth-client", headers=HEADERS
    )
    assert d.status_code == 204
    g2 = await client.get("/api/connectors/fakekind/oauth-client", headers=HEADERS)
    assert g2.json()["configured"] is False

    # Unknown kind.
    assert (
        await client.get("/api/connectors/ghost/oauth-client", headers=HEADERS)
    ).status_code == 404


# --- custom connectors -----------------------------------------------------


@pytest.mark.asyncio
async def test_create_and_delete_custom_connector(client):
    r = await client.post(
        "/api/connectors/custom",
        json={
            "kind": "linear",
            "display_name": "Linear",
            "authorize_url": "https://l/auth",
            "token_url": "https://l/tok",
            "scopes": ["read"],
            "pkce": True,
            "api_base": "https://api.linear.app",
            "client_id": "cid",
            "client_secret": "csec",
        },
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "linear" and body["custom"] is True
    assert body["available"] is True  # creds set during create

    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=HEADERS)).json()
    }
    assert cat["linear"]["custom"] is True

    assert (
        await client.delete("/api/connectors/custom/linear", headers=HEADERS)
    ).status_code == 204
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=HEADERS)).json()
    }
    assert "linear" not in cat
    assert (
        await client.delete("/api/connectors/custom/ghost", headers=HEADERS)
    ).status_code == 404


# --- OAuth install flow ----------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_start_unknown_kind(client):
    assert (await _start(client, kind="ghost")).status_code == 404


@pytest.mark.asyncio
async def test_oauth_start_unconfigured_kind(client):
    # Registered but no OAuth client set → cannot start.
    assert (await _start(client)).status_code == 400


@pytest.mark.asyncio
async def test_oauth_flow_installs_and_reports_success(client):
    inst, login_id = await _install(client)
    assert inst["kind"] == "fakekind"
    assert inst["label"] == "me@example.com"
    assert inst["external_account_id"] == "ext-1"
    st = await client.get(
        f"/api/connectors/oauth/status/{login_id}", headers=HEADERS
    )
    assert st.status_code == 200
    assert st.json()["status"] == "success"
    assert st.json()["installation_id"] == inst["id"]


@pytest.mark.asyncio
async def test_oauth_callback_rejects_bad_state(client):
    await _configure(client)
    r = await _start(client)
    login_id = r.json()["login_id"]
    cb = await client.get(
        "/api/connectors/oauth/callback",
        params={"code": "abc", "state": f"{login_id}:tampered"},
    )
    assert cb.status_code == 200  # HTML page either way
    assert "failed" in cb.text.lower()
    assert (await client.get("/api/connectors", headers=HEADERS)).json() == []


@pytest.mark.asyncio
async def test_oauth_status_unknown_login(client):
    r = await client.get("/api/connectors/oauth/status/nope", headers=HEADERS)
    assert r.status_code == 404


# --- installation management ----------------------------------------------


@pytest.mark.asyncio
async def test_patch_and_delete_installation(client):
    inst, _ = await _install(client)
    iid = inst["id"]
    p = await client.patch(
        f"/api/connectors/{iid}",
        json={"label": "Work"},
        headers=HEADERS,
    )
    assert p.status_code == 200
    assert p.json()["label"] == "Work"
    assert "enable_by_default" not in p.json()

    # The fake provider has no revoke endpoint: removed here, `revoked` null.
    gone = await client.delete(f"/api/connectors/{iid}", headers=HEADERS)
    assert gone.status_code == 200 and gone.json() == {"revoked": None}
    assert (await client.delete(f"/api/connectors/{iid}", headers=HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_token_route(client):
    inst, _ = await _install(client, code="xyz")
    r = await client.get(f"/api/connectors/{inst['id']}/token", headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["access_token"] == "at-xyz"
    assert (
        await client.get("/api/connectors/ghost/token", headers=HEADERS)
    ).status_code == 404


@pytest.mark.asyncio
async def test_mark_needs_reconnect_route(client):
    inst, _ = await _install(client)
    r = await client.post(
        f"/api/connectors/{inst['id']}/mark-needs-reconnect",
        params={"error_code": "invalid_grant"},
        headers=HEADERS,
    )
    assert r.status_code == 204
    rows = (await client.get("/api/connectors", headers=HEADERS)).json()
    assert rows[0]["needs_reconnect"] is True
    assert rows[0]["last_refresh_error_code"] == "invalid_grant"


# --- agent-scoped enablement ----------------------------------------------


@pytest.mark.asyncio
async def test_agent_enable_disable_and_replace(client):
    inst, _ = await _install(client)
    agent_id = await _new_agent(client)

    g = await client.get(f"/api/agents/{agent_id}/connectors", headers=HEADERS)
    assert g.json()["installation_ids"] == []

    t = await client.patch(
        f"/api/agents/{agent_id}/connectors/{inst['id']}",
        json={"enabled": True},
        headers=HEADERS,
    )
    assert t.status_code == 204
    g = await client.get(f"/api/agents/{agent_id}/connectors", headers=HEADERS)
    assert g.json()["installation_ids"] == [inst["id"]]

    p = await client.put(
        f"/api/agents/{agent_id}/connectors",
        json={"installation_ids": []},
        headers=HEADERS,
    )
    assert p.status_code == 200
    assert p.json()["installation_ids"] == []


@pytest.mark.asyncio
async def test_agent_enable_unknown_installation(client):
    agent_id = await _new_agent(client)
    t = await client.patch(
        f"/api/agents/{agent_id}/connectors/ghost",
        json={"enabled": True},
        headers=HEADERS,
    )
    assert t.status_code == 404


# --- the callback is bound to the browser that started it (C3) ------------


async def _started_in(client):
    await _configure(client)
    r = await _start(client)
    assert r.status_code == 201, r.text
    assert "octopus_oauth_bind" in r.headers.get("set-cookie", "")
    login_id = r.json()["login_id"]
    return login_id, connectors_mod._login_mgr.get(login_id).state


@pytest.mark.asyncio
async def test_a_callback_from_another_browser_installs_nothing(client):
    """Someone starts a login in their own account and sends the consent URL
    to you; you consent. Your mailbox used to land in their account."""
    login_id, raw_state = await _started_in(client)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        cb = await other.get(
            "/api/connectors/oauth/callback",
            params={"code": "victims", "state": f"{login_id}:{raw_state}"},
        )
        assert cb.status_code == 200
        assert "different browser" in cb.text
        other.cookies.set("octopus_oauth_bind", "a-guess", path="/api/connectors/oauth")
        cb = await other.get(
            "/api/connectors/oauth/callback",
            params={"code": "victims", "state": f"{login_id}:{raw_state}"},
        )
        assert "different browser" in cb.text
    assert (await client.get("/api/connectors", headers=HEADERS)).json() == []


@pytest.mark.asyncio
async def test_the_starting_browser_completes_its_own_login(client):
    inst, _ = await _install(client)
    assert inst["kind"] == "fakekind"


@pytest.mark.asyncio
async def test_the_bind_cookie_is_httponly_lax_and_scoped(client):
    await _configure(client)
    r = await _start(client)
    header = r.headers["set-cookie"].lower()
    for part in ("octopus_oauth_bind=", "httponly", "samesite=lax", "path=/api/connectors/oauth"):
        assert part in header, header
