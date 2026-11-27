"""Tests for the /api/credentials REST endpoints."""

from __future__ import annotations

from datetime import UTC

import pytest
from httpx import ASGITransport, AsyncClient

from server.crypto import decrypt
from server.database import Database
from server.main import app
from server.routers import credentials as creds_router

TOKEN = "changeme"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def client():
    db = Database(":memory:")
    await db.initialize()
    creds_router.set_db(db)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, db
    await db.close()
    creds_router.set_db(None)


async def _stored(db, session_id: str) -> dict:
    """The session's row as the next boot will read it — the in-memory object
    agreeing is not the same as the change having been saved."""
    rows = await db.load_sessions(include_archived=True, user_id=None)
    return next(r for r in rows if r["id"] == session_id)


@pytest.mark.asyncio
async def test_create_returns_metadata_not_secret(client):
    c, db = client
    res = await c.post(
        "/api/credentials",
        json={
            "backend": "claude-code",
            "label": "Personal",
            "auth_type": "api_key",
            "secret": "sk-ant-abc",
        },
        headers=AUTH,
    )
    assert res.status_code == 201
    body = res.json()
    assert body["label"] == "Personal"
    assert body["backend"] == "claude-code"
    assert "secret" not in body
    assert "secret_encrypted" not in body
    # Confirm the secret really was stored (encrypted)
    rows = await db.load_credentials(user_id=None)
    assert len(rows) == 1
    assert decrypt(rows[0]["secret_encrypted"], TOKEN) == "sk-ant-abc"


@pytest.mark.asyncio
async def test_list_omits_secret(client):
    c, _ = client
    await c.post(
        "/api/credentials",
        json={"backend": "claude-code", "label": "L1", "secret": "x1"},
        headers=AUTH,
    )
    await c.post(
        "/api/credentials",
        json={"backend": "codex", "label": "L2", "secret": "x2"},
        headers=AUTH,
    )
    res = await c.get("/api/credentials", headers=AUTH)
    assert res.status_code == 200
    items = res.json()
    assert len(items) == 2
    for item in items:
        assert "secret" not in item
        assert "secret_encrypted" not in item
    assert {i["label"] for i in items} == {"L1", "L2"}


@pytest.mark.asyncio
async def test_update_renames_and_rotates_secret(client):
    c, db = client
    create = await c.post(
        "/api/credentials",
        json={"backend": "claude-code", "label": "Old", "secret": "old"},
        headers=AUTH,
    )
    cid = create.json()["id"]
    # Rename only
    res = await c.patch(
        f"/api/credentials/{cid}",
        json={"label": "New"},
        headers=AUTH,
    )
    assert res.status_code == 200
    assert res.json()["label"] == "New"
    # Rotate secret
    res = await c.patch(
        f"/api/credentials/{cid}",
        json={"secret": "rotated"},
        headers=AUTH,
    )
    assert res.status_code == 200
    row = await db.get_credential(cid, user_id=None)
    assert decrypt(row["secret_encrypted"], TOKEN) == "rotated"
    assert row["label"] == "New"  # unchanged


@pytest.mark.asyncio
async def test_update_unknown_returns_404(client):
    c, _ = client
    res = await c.patch(
        "/api/credentials/missing", json={"label": "x"}, headers=AUTH
    )
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_delete_then_404(client):
    c, _ = client
    create = await c.post(
        "/api/credentials",
        json={"backend": "claude-code", "label": "L", "secret": "x"},
        headers=AUTH,
    )
    cid = create.json()["id"]
    assert (await c.delete(f"/api/credentials/{cid}", headers=AUTH)).status_code == 204
    assert (await c.delete(f"/api/credentials/{cid}", headers=AUTH)).status_code == 404


@pytest.mark.asyncio
async def test_rejects_unauthenticated(client):
    c, _ = client
    res = await c.get("/api/credentials")
    assert res.status_code in (401, 403)
    res = await c.post(
        "/api/credentials",
        json={"backend": "claude-code", "label": "L", "secret": "x"},
    )
    assert res.status_code in (401, 403)


@pytest.mark.asyncio
async def test_create_rejects_empty_secret(client):
    c, _ = client
    res = await c.post(
        "/api/credentials",
        json={"backend": "claude-code", "label": "L", "secret": ""},
        headers=AUTH,
    )
    assert res.status_code == 422  # pydantic validation


# ---------------------------------------------------------------------------
# OAuth (in-app subscription login)
# ---------------------------------------------------------------------------


class _StubLoginSession:
    """Stand-in for server.oauth_login.LoginSession that the orchestrator
    would have produced. Lets the REST tests run without spawning a real
    `claude` subprocess."""

    def __init__(
        self,
        state,
        url=None,
        token=None,
        oauth_tokens=None,
        message=None,
    ):

        self.id = "login-xyz"
        self.state = state
        self.url = url
        self.token = token
        self.oauth_tokens = oauth_tokens
        self.message = message
        # The real LoginSession has more fields the router doesn't read;
        # we deliberately omit them to keep the stub small.

    def __getattr__(self, name):  # pragma: no cover — defensive
        return None


def _login_exists(monkeypatch, login_id: str = "login-xyz") -> None:
    """Let the route find the login record for `login_id`.

    `oauth/complete` and `oauth/cancel` check that the login belongs to the
    caller before acting on it — only the account that started a sign-in may
    finish it (multi-tenancy.md §5). A test that patches `submit_code` in
    isolation leaves the manager with no record at all, so that check would
    answer 404 for reasons the test is not about.
    """
    from server import oauth_login

    monkeypatch.setattr(
        oauth_login.OAuthLoginManager,
        "get",
        lambda self, lid: (
            _StubLoginSession(oauth_login.LoginState.awaiting_code)
            if lid == login_id
            else None
        ),
    )


@pytest.mark.asyncio
async def test_oauth_start_returns_login_id_and_url(client, monkeypatch):
    from server import oauth_login
    from server.oauth_login import LoginState

    async def fake_start(self, *, user_id=None):
        return _StubLoginSession(LoginState.awaiting_code, url="https://claude.ai/oauth/authorize?fake")

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "start", fake_start)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "claude-code"},
        headers=AUTH,
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["login_id"] == "login-xyz"
    assert body["device_url"].startswith("https://claude.ai/oauth/authorize")


@pytest.mark.asyncio
async def test_oauth_start_502_on_orchestrator_runtime_error(client, monkeypatch):
    """If the orchestrator raises (e.g. an upstream network blip during
    early initialization, in some future addition), surface it as a 502
    so the client knows the gateway / upstream failed rather than a
    user-input issue."""
    from server import oauth_login

    async def fake_start(self, *, user_id=None):
        raise RuntimeError("upstream unreachable")

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "start", fake_start)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "claude-code"},
        headers=AUTH,
    )
    assert res.status_code == 502
    assert "upstream unreachable" in res.json()["detail"]


@pytest.mark.asyncio
async def test_oauth_start_rejects_codex(client):
    """OAuth-redirect start is rejected for codex — its login method is
    device_code (the harness's `login.method` gates this, not a hardcoded
    backend check)."""
    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "codex"},
        headers=AUTH,
    )
    assert res.status_code == 400
    assert "codex" in res.json()["detail"].lower()


@pytest.mark.asyncio
async def test_oauth_complete_persists_credential(client, monkeypatch):
    from server import oauth_login
    from server.crypto import decrypt
    from server.oauth_login import LoginState

    async def fake_submit(self, login_id, code):
        assert login_id == "login-xyz"
        assert code == "the-code"
        return _StubLoginSession(
            LoginState.success, token="sk-ant-fake-oauth-token-abcdef1234567890"
        )

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch)

    c, db = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": "login-xyz", "code": "the-code", "label": "Personal"},
        headers=AUTH,
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["label"] == "Personal"
    assert body["auth_type"] == "oauth"
    assert body["backend"] == "claude-code"
    assert "secret" not in body  # never leaks the token

    rows = await db.load_credentials(user_id=None)
    assert len(rows) == 1
    assert decrypt(rows[0]["secret_encrypted"], TOKEN).startswith("sk-ant-fake-oauth")


@pytest.mark.asyncio
async def test_oauth_complete_persists_oauth_token_bundle(client, monkeypatch):
    """Pro/Max path: orchestrator returns oauth_tokens (no API key).
    Router should store the full bundle as JSON + populate token_expires_at."""
    import json
    import time

    from server import oauth_login
    from server.crypto import decrypt
    from server.oauth_login import LoginState
    from server.oauth_providers import OAuthTokenSet

    expires_at_epoch = time.time() + 3600
    ts = OAuthTokenSet(
        access_token="oat-fresh",
        refresh_token="ort-fresh",
        expires_at_epoch=expires_at_epoch,
        scopes=["user:inference", "user:profile"],
    )

    async def fake_submit(self, login_id, code):
        return _StubLoginSession(LoginState.success, oauth_tokens=ts)

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch)

    c, db = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": "login-xyz", "code": "the-code", "label": "Pro/Max"},
        headers=AUTH,
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["auth_type"] == "oauth"
    assert body["label"] == "Pro/Max"
    assert body["token_expires_at"] is not None

    rows = await db.load_credentials(user_id=None)
    assert len(rows) == 1
    decrypted = decrypt(rows[0]["secret_encrypted"], TOKEN)
    bundle = json.loads(decrypted)
    assert bundle["access_token"] == "oat-fresh"
    assert bundle["refresh_token"] == "ort-fresh"
    assert bundle["scopes"] == ["user:inference", "user:profile"]
    # expires_at_epoch round-trips
    assert abs(bundle["expires_at_epoch"] - expires_at_epoch) < 1
    # token_expires_at was set on the DB row
    assert rows[0]["token_expires_at"] is not None


@pytest.mark.asyncio
async def test_oauth_complete_returns_500_on_no_token(client, monkeypatch):
    from server import oauth_login
    from server.oauth_login import LoginState

    async def fake_submit(self, login_id, code):
        return _StubLoginSession(LoginState.error, message="token exchange failed")

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": "login-xyz", "code": "bad-code", "label": "L"},
        headers=AUTH,
    )
    assert res.status_code == 500


@pytest.mark.asyncio
async def test_oauth_complete_404_unknown_id(client, monkeypatch):
    from server import oauth_login

    async def fake_submit(self, login_id, code):
        raise KeyError(login_id)

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": "ghost", "code": "x", "label": "L"},
        headers=AUTH,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_oauth_cancel_is_idempotent(client, monkeypatch):
    from server import oauth_login

    called: list[str] = []

    async def fake_cancel(self, login_id):
        called.append(login_id)

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "cancel", fake_cancel)
    _login_exists(monkeypatch)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/cancel",
        json={"login_id": "login-xyz"},
        headers=AUTH,
    )
    assert res.status_code == 204
    res = await c.post(
        "/api/credentials/oauth/cancel",
        json={"login_id": "login-xyz"},
        headers=AUTH,
    )
    assert res.status_code == 204
    assert called == ["login-xyz", "login-xyz"]


@pytest.mark.asyncio
async def test_oauth_endpoints_require_auth(client):
    c, _ = client
    for path, body in [
        ("/api/credentials/oauth/start", {"backend": "claude-code"}),
        (
            "/api/credentials/oauth/complete",
            {"login_id": "x", "code": "y", "label": "L"},
        ),
        ("/api/credentials/oauth/cancel", {"login_id": "x"}),
    ]:
        res = await c.post(path, json=body)
        assert res.status_code in (401, 403), (path, res.status_code)


# ----------------------------------------------------- re-authorization in place
# harness-credential-reauth.md §5: re-auth updates the existing credential and
# clears its needs_reconnect flag, so agent/session bindings survive.


async def _flagged_credential(db, *, cid, backend, auth_type, secret):
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    await db.save_credential(
        credential_id=cid,
        backend=backend,
        label="Personal",
        auth_type=auth_type,
        secret_encrypted=encrypt(secret, settings.auth_token),
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    await db.update_credential(
        cid,
        status="needs_reconnect",
        needs_reconnect=True,
        last_refresh_error_code="invalid_credentials",
    )


@pytest.mark.asyncio
async def test_oauth_complete_reauth_updates_in_place(client, monkeypatch):
    from server import oauth_login
    from server.oauth_login import LoginState

    c, db = client
    await _flagged_credential(
        db, cid="claudecred01", backend="claude-code", auth_type="oauth",
        secret="sk-ant-old-token",
    )

    async def fake_submit(self, login_id, code):
        return _StubLoginSession(
            LoginState.success, token="sk-ant-fresh-token-1234567890"
        )

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch, "x")

    res = await c.post(
        "/api/credentials/oauth/complete",
        json={
            "login_id": "x", "code": "y", "label": "Personal",
            "credential_id": "claudecred01",
        },
        headers=AUTH,
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["id"] == "claudecred01"          # same row, not a new one
    assert body["needs_reconnect"] is False
    assert body["status"] == "active"

    rows = await db.load_credentials(user_id=None)
    assert len(rows) == 1                         # no duplicate credential minted
    assert decrypt(rows[0]["secret_encrypted"], TOKEN) == "sk-ant-fresh-token-1234567890"


@pytest.mark.asyncio
async def test_oauth_complete_reauth_404_unknown_credential(client, monkeypatch):
    from server import oauth_login
    from server.oauth_login import LoginState

    async def fake_submit(self, login_id, code):
        return _StubLoginSession(LoginState.success, token="sk-ant-fresh-1234567890")

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
    _login_exists(monkeypatch)

    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={
            "login_id": "x", "code": "y", "label": "P", "credential_id": "nope",
        },
        headers=AUTH,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_patch_new_secret_clears_needs_reconnect(client):
    c, db = client
    await _flagged_credential(
        db, cid="apikeycred01", backend="claude-code", auth_type="api_key",
        secret="sk-ant-old",
    )
    res = await c.patch(
        "/api/credentials/apikeycred01",
        json={"secret": "sk-ant-fresh-key"},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["needs_reconnect"] is False
    assert body["status"] == "active"
    rows = await db.load_credentials(user_id=None)
    assert decrypt(rows[0]["secret_encrypted"], TOKEN) == "sk-ant-fresh-key"


@pytest.mark.asyncio
async def test_codex_status_reauth_clears_flag_in_place(client):
    from server.codex_login import (
        CodexLoginSession,
        CodexLoginState,
        codex_login_manager,
    )

    c, db = client
    await _flagged_credential(
        db, cid="codexcred001", backend="codex", auth_type="oauth",
        secret="/tmp/codexhome",
    )
    # A successful re-auth login whose credential_id is the existing row's id
    # (codex re-ran into the same CODEX_HOME). Inject it into the singleton.
    sess = CodexLoginSession(
        id="login-reauth",
        credential_id="codexcred001",
        codex_home="/tmp/codexhome",
        label="Personal",
        state=CodexLoginState.success,
    )
    codex_login_manager._sessions["login-reauth"] = sess
    try:
        res = await c.get(
            "/api/credentials/codex/login-reauth/status", headers=AUTH
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["state"] == "success"
        assert body["credential"]["id"] == "codexcred001"
        assert body["credential"]["needs_reconnect"] is False

        rows = await db.load_credentials(user_id=None)
        assert len(rows) == 1                     # still one row, updated in place
        row = await db.get_credential("codexcred001", user_id=None)
        assert row["needs_reconnect"] is False
        assert row["status"] == "active"
    finally:
        codex_login_manager._sessions.pop("login-reauth", None)


# ---------------------------------------------------------------------------
# Deleting a credential must not strand the sessions that used it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_unbinds_the_sessions_that_pinned_it(client):
    """`sessions.credential_id` has no FK (it predates one), so deleting a
    credential used to leave live sessions pointing at a row that no longer
    exists: they silently stopped using the auth the user intended and
    couldn't be repointed. Deleting now clears the binding, so those sessions
    fall back to the agent's credential / the CLI's own login."""
    from server.agent_manager import AgentManager
    from server.session_manager import session_manager

    c, db = client
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agent = await AgentManager(db).create_agent(name="Binder", user_id=None)

    made = await c.post(
        "/api/credentials",
        json={
            "backend": "claude-code",
            "label": "Old key",
            "auth_type": "api_key",
            "secret": "sk-ant-old",
        },
        headers=AUTH,
    )
    cred_id = made.json()["id"]

    bound = await session_manager.create_session(
        agent_id=agent["id"], name="pinned", credential_id=cred_id
    )
    free = await session_manager.create_session(agent_id=agent["id"], name="free")
    assert bound.credential_id == cred_id

    res = await c.delete(f"/api/credentials/{cred_id}", headers=AUTH)
    assert res.status_code == 204

    # In memory and on disk, the dead id is gone — not left dangling.
    assert session_manager.get_session(bound.id, user_id=None).credential_id is None
    rows = {r["id"]: r for r in await db.load_sessions(user_id=None)}
    assert rows[bound.id]["credential_id"] is None
    # Sessions that never used it are untouched.
    assert rows[free.id]["credential_id"] is None
    session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_a_session_can_be_repointed_at_another_credential(client):
    """A session's credential was fixed at creation, which made a lapsed or
    deleted sign-in unrecoverable for that conversation."""
    from server.agent_manager import AgentManager
    from server.session_manager import session_manager

    c, db = client
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agent = await AgentManager(db).create_agent(name="Swapper", user_id=None)
    session = await session_manager.create_session(agent_id=agent["id"], name="s")

    new_id = (
        await c.post(
            "/api/credentials",
            json={
                "backend": "claude-code",
                "label": "New key",
                "auth_type": "api_key",
                "secret": "sk-ant-new",
            },
            headers=AUTH,
        )
    ).json()["id"]

    res = await c.patch(
        f"/api/sessions/{session.id}",
        json={"credential_id": new_id},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    assert res.json()["credential_id"] == new_id
    assert session_manager.get_session(session.id, user_id=None).credential_id == new_id
    assert (await _stored(db, session.id))["credential_id"] == new_id

    # Explicit null clears it again (back to the agent's credential) — in the
    # row too, which used to keep the old id and bring it back on restart.
    res = await c.patch(
        f"/api/sessions/{session.id}", json={"credential_id": None}, headers=AUTH
    )
    assert res.status_code == 200
    assert res.json()["credential_id"] is None
    assert (await _stored(db, session.id))["credential_id"] is None

    # A credential that doesn't exist is refused — a dangling id is exactly
    # what this route exists to get out of.
    res = await c.patch(
        f"/api/sessions/{session.id}", json={"credential_id": "ghost"}, headers=AUTH
    )
    assert res.status_code == 404

    # ...and so is one belonging to the other engine.
    codex_id = (
        await c.post(
            "/api/credentials",
            json={"backend": "codex", "label": "Codex", "auth_type": "oauth", "secret": "x"},
            headers=AUTH,
        )
    ).json()["id"]
    res = await c.patch(
        f"/api/sessions/{session.id}", json={"credential_id": codex_id}, headers=AUTH
    )
    assert res.status_code == 400
    assert "does not match" in res.json()["detail"]
    session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_patch_renames_a_session_and_rejects_an_empty_name(client):
    from server.agent_manager import AgentManager
    from server.session_manager import session_manager

    c, db = client
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agent = await AgentManager(db).create_agent(name="Renamer", user_id=None)
    session = await session_manager.create_session(agent_id=agent["id"], name="old")

    res = await c.patch(
        f"/api/sessions/{session.id}", json={"name": "  new name  "}, headers=AUTH
    )
    assert res.status_code == 200
    assert res.json()["name"] == "new name"

    res = await c.patch(
        f"/api/sessions/{session.id}", json={"name": "   "}, headers=AUTH
    )
    assert res.status_code == 400
    assert (await c.patch("/api/sessions/ghost", json={"name": "x"}, headers=AUTH)).status_code == 404
    session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_patch_sets_a_per_session_model_and_clears_it(client):
    """`/model` writes here. Null (or blank) means "back to the agent's".

    Not validated against a list on purpose: both CLIs accept names this build
    cannot know, so an allow-list would make this route the thing that needs
    shipping whenever a model is released.
    """
    from server.agent_manager import AgentManager
    from server.session_manager import session_manager

    c, db = client
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agent = await AgentManager(db).create_agent(name="Modeller", model="sonnet", user_id=None)
    session = await session_manager.create_session(agent_id=agent["id"], name="s")

    # Unset to begin with: the agent's model is what runs.
    assert (
        await c.get(f"/api/sessions/{session.id}", headers=AUTH)
    ).json()["model"] is None

    res = await c.patch(
        f"/api/sessions/{session.id}", json={"model": "  opus  "}, headers=AUTH
    )
    assert res.status_code == 200
    assert res.json()["model"] == "opus"
    assert session_manager.get_session(session.id, user_id=None).model == "opus"
    # Saved, not just held: the row is what a restart reads, and the write used
    # to be dropped on the floor, so the override lasted until the next boot.
    assert (await _stored(db, session.id))["model"] == "opus"

    # A name nothing knows about is still accepted — that is the point.
    res = await c.patch(
        f"/api/sessions/{session.id}", json={"model": "some-model-9"}, headers=AUTH
    )
    assert res.json()["model"] == "some-model-9"

    for blank in (None, "   "):
        res = await c.patch(
            f"/api/sessions/{session.id}", json={"model": blank}, headers=AUTH
        )
        assert res.status_code == 200
        assert res.json()["model"] is None, blank
        assert (await _stored(db, session.id))["model"] is None, blank
    session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_backends_lists_a_model_shortlist_per_backend(client):
    """The picker's options come from the harness profile, not the frontend."""
    c, _db = client
    body = (await c.get("/api/backends", headers=AUTH)).json()
    assert "claude-code" in body["available"]
    assert body["models"]["claude-code"] == ["opus", "sonnet", "haiku"]
    # Every listed backend has an entry, even when its shortlist is empty.
    assert set(body["models"]) == set(body["available"])


@pytest.mark.asyncio
async def test_a_claude_signin_credential_belongs_to_the_account(client, monkeypatch):
    """The bug that made Nancy's Claude sign-in "disappear": oauth/complete
    encrypted the secret with the account's key but saved the row with no
    owner. So it fell out of her scoped credential list, and every turn
    decrypted it with the wrong key (the install token) and ran without it.

    This drives the real route as a real account and checks the row is owned,
    is listed for that account, and decrypts with that account's data key.
    """
    from server import deps, oauth_login
    from server.config import settings
    from server.users import UserManager

    c, db = client
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", "/tmp/octopus-cred-test-users")
    from server import crypto

    crypto._MASTER_CACHE.clear()

    users = UserManager(db)
    deps.set_user_manager(users)
    creds_router.set_db(db)
    try:
        nancy = await users.create_user(username="nancy", password="password1")
        token = await users.issue_token(nancy["id"])
        acct = {"Authorization": f"Bearer {token}"}

        async def fake_submit(self, login_id, code):
            return _StubLoginSession(
                oauth_login.LoginState.success,
                token="sk-ant-nancy-oauth-key-1234567890",
            )

        monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", fake_submit)
        # The login record must resolve to *this* account, since only the
        # account that started a sign-in may finish it.
        monkeypatch.setattr(
            oauth_login.OAuthLoginManager,
            "get",
            lambda self, lid: _make_login_for(nancy["id"]),
        )

        res = await c.post(
            "/api/credentials/oauth/complete",
            json={"login_id": "login-xyz", "code": "the-code", "label": "Claude"},
            headers=acct,
        )
        assert res.status_code == 201, res.text
        cid = res.json()["id"]

        # Owned by Nancy.
        row = await db.get_credential(cid, user_id=None)
        assert row["user_id"] == nancy["id"], "the credential has no owner"

        # Shows up in HER scoped list (the "it disappeared" symptom).
        listed = await c.get("/api/credentials", headers=acct)
        assert cid in {x["id"] for x in listed.json()}

        # And decrypts with her data key — the same key the row's owner selects,
        # so a turn actually gets the credential instead of running without it.
        key = users.data_key(await db.get_user(nancy["id"]))
        assert decrypt(row["secret_encrypted"], key).startswith("sk-ant-nancy")
    finally:
        deps.set_user_manager(None)
        deps.forget_accounts_exist()


def _make_login_for(user_id: str):
    s = _StubLoginSession(None)
    s.user_id = user_id
    return s
