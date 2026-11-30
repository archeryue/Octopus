"""Ownership on write *and* on use (multi-tenancy-gaps.md §9 step 4: X2, H2/S5,
H3, C4; design §7.1).

Every refusal is checked twice — the answer, and that the other account's row
is exactly as it was. X2 shipped behind a test that checked only the status
code: the route archived another account's agent and *then* answered 404.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server import deps
from server.agent_manager import AgentManager
from server.crypto import encrypt
from server.harness import get_harness
from server.session_manager import session_manager
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)


async def _credential(db, *, user_id: str, backend: str = "claude-code",
                      secret: str = "sk-ant-secret", cid: str | None = None) -> str:
    """A credential row owned by `user_id`, its secret under that owner's key."""
    import uuid

    cid = cid or uuid.uuid4().hex[:12]
    await db.save_credential(
        credential_id=cid, backend=backend, label=f"{backend} key",
        auth_type="api_key",
        secret_encrypted=encrypt(secret, await deps.data_key_for(user_id)),
        created_at="t", user_id=user_id,
    )
    return cid


async def _row(db, credential_id: str) -> dict[str, Any] | None:
    """A credential as stored, read without a scope — what the owner has."""
    return await db.get_credential(credential_id, None)


# ------------------------------------------------- X2: agents, look up first


@pytest.mark.asyncio
async def test_archiving_another_accounts_agent_is_refused_and_changes_nothing(two_accounts):  # noqa: F811
    ctx = two_accounts
    vera_agent = ctx["vera"]["agent"]["id"]
    vera_session = ctx["vera"]["session"].id

    resp = await ctx["client"].post(
        f"/api/agents/{vera_agent}/archive", headers=_as(ctx["archer"]["token"])
    )

    assert resp.status_code == 404
    row = await ctx["db"].get_agent(vera_agent, user_id=None)
    assert row is not None and not row["archived"], "Vera's agent was archived"
    assert vera_session in session_manager.sessions, "Vera's sessions were evicted"


@pytest.mark.asyncio
async def test_deleting_another_accounts_agent_is_refused_and_changes_nothing(two_accounts):  # noqa: F811
    ctx = two_accounts
    spare = await AgentManager(ctx["db"]).create_agent(
        name="Vera's spare", user_id=ctx["vera"]["user"]["id"]
    )

    resp = await ctx["client"].delete(
        f"/api/agents/{spare['id']}", headers=_as(ctx["archer"]["token"])
    )

    assert resp.status_code == 404
    assert await ctx["db"].get_agent(spare["id"], user_id=None) is not None, "Vera's agent was deleted"


@pytest.mark.asyncio
async def test_an_account_still_archives_and_deletes_its_own_agents(two_accounts):  # noqa: F811
    ctx = two_accounts
    archer = ctx["archer"]
    headers = _as(archer["token"])
    spare = await AgentManager(ctx["db"]).create_agent(
        name="Archer's spare", user_id=archer["user"]["id"]
    )

    assert (await ctx["client"].delete(f"/api/agents/{spare['id']}", headers=headers)).status_code == 204
    resp = await ctx["client"].post(f"/api/agents/{archer['agent']['id']}/archive", headers=headers)
    assert resp.status_code == 200 and resp.json()["archived"]
    assert archer["session"].id not in session_manager.sessions


# ------------------------------------- H2/S5: credentials, on write and on use


def _write_paths(ctx, foreign: str) -> list[tuple[str, str, dict]]:
    archer = ctx["archer"]
    return [
        ("post", "/api/sessions", {"agent_id": archer["agent"]["id"], "credential_id": foreign}),
        ("post", f"/api/agents/{archer['agent']['id']}/sessions", {"credential_id": foreign}),
        ("post", "/api/sessions/import",
         {"name": "imported", "agent_id": archer["agent"]["id"], "credential_id": foreign,
          "messages": []}),
        ("patch", f"/api/sessions/{archer['session'].id}", {"credential_id": foreign}),
        ("post", "/api/agents", {"name": "Borrower", "credential_id": foreign}),
        ("patch", f"/api/agents/{archer['agent']['id']}", {"credential_id": foreign}),
    ]


_PATH_IDS = ["create-session", "agent-session", "import", "patch-session",
             "create-agent", "patch-agent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(6), ids=_PATH_IDS)
async def test_another_accounts_credential_cannot_be_attached(two_accounts, which):  # noqa: F811
    """Attached, it used to run: the turn decrypted Vera's secret with Vera's
    key and put it in Archer's CLI environment, where his agent could print it."""
    ctx = two_accounts
    vera_cred = await _credential(ctx["db"], user_id=ctx["vera"]["user"]["id"])
    before_sessions = set(session_manager.sessions)
    before_agents = {a["id"]: a for a in await ctx["db"].load_agents(include_archived=True, user_id=None)}
    method, path, body = _write_paths(ctx, vera_cred)[which]

    resp = await getattr(ctx["client"], method)(path, json=body, headers=_as(ctx["archer"]["token"]))

    assert resp.status_code == 404, resp.text
    assert set(session_manager.sessions) == before_sessions, "a session was created"
    assert ctx["archer"]["session"].credential_id is None, "the session was repointed"
    after_agents = {a["id"]: a for a in await ctx["db"].load_agents(include_archived=True, user_id=None)}
    assert after_agents == before_agents, "an agent was created or changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(6), ids=_PATH_IDS)
async def test_a_credential_that_does_not_exist_cannot_be_attached(two_accounts, which):  # noqa: F811
    """A dangling id is a session that silently runs on whatever login the CLI
    finds; it is refused at write, not stored (§7.1)."""
    ctx = two_accounts
    method, path, body = _write_paths(ctx, "no-such-cred")[which]
    resp = await getattr(ctx["client"], method)(path, json=body, headers=_as(ctx["archer"]["token"]))
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_an_accounts_own_credential_attaches(two_accounts):  # noqa: F811
    ctx = two_accounts
    archer = ctx["archer"]
    own = await _credential(ctx["db"], user_id=archer["user"]["id"])
    headers = _as(archer["token"])

    created = await ctx["client"].post(
        "/api/sessions", json={"agent_id": archer["agent"]["id"], "credential_id": own}, headers=headers
    )
    assert created.status_code == 201, created.text
    assert created.json()["credential_id"] == own
    agent = await ctx["client"].patch(
        f"/api/agents/{archer['agent']['id']}", json={"credential_id": own}, headers=headers
    )
    assert agent.status_code == 200 and agent.json()["credential_id"] == own


@pytest.mark.asyncio
async def test_an_agent_cannot_take_a_credential_of_another_backend(two_accounts):  # noqa: F811
    ctx = two_accounts
    archer = ctx["archer"]
    codex = await _credential(ctx["db"], user_id=archer["user"]["id"], backend="codex")
    resp = await ctx["client"].patch(
        f"/api/agents/{archer['agent']['id']}", json={"credential_id": codex},
        headers=_as(archer["token"]),
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["claude-code", "codex"])
async def test_a_stored_foreign_credential_is_not_used(two_accounts, tmp_path, backend):  # noqa: F811
    """At use as well as at write: a row that already points at another
    account's credential resolves to nothing. Codex used to resolve the home
    directory from the id alone, with no row read at all."""
    import os

    from server.codex_login import codex_home_for

    ctx = two_accounts
    vera_cred = await _credential(ctx["db"], user_id=ctx["vera"]["user"]["id"], backend=backend)
    if backend == "codex":
        home = codex_home_for(ctx["vera"]["user"]["id"], vera_cred)
        os.makedirs(home, exist_ok=True)
        open(os.path.join(home, "auth.json"), "w").close()
    session = ctx["archer"]["session"]
    session.credential_id = vera_cred
    harness = get_harness(backend)

    assert await session_manager.resolve_session_credential(session, None, harness) is None

    # Vera's own session resolves it.
    vera_session = SimpleNamespace(
        id="v", credential_id=vera_cred, user_id=ctx["vera"]["user"]["id"]
    )
    assert await session_manager.resolve_session_credential(vera_session, None, harness) is not None


# ------------------------------------------------ H3: re-authorising in place


@pytest.mark.asyncio
async def test_reauthorising_cannot_overwrite_another_accounts_credential(two_accounts, monkeypatch):  # noqa: F811
    """Unscoped, this wrote Archer's fresh token — under Archer's key — into
    Vera's row, which Vera then could not decrypt."""
    from server import oauth_login
    from server.oauth_login import LoginState
    from server.routers import credentials as credentials_router

    ctx = two_accounts
    monkeypatch.setattr(credentials_router, "_db", ctx["db"])
    archer_id = ctx["archer"]["user"]["id"]
    vera_cred = await _credential(ctx["db"], user_id=ctx["vera"]["user"]["id"], secret="vera-secret")
    before = await _row(ctx["db"], vera_cred)

    started = SimpleNamespace(state=LoginState.awaiting_code, user_id=archer_id)
    monkeypatch.setattr(oauth_login.OAuthLoginManager, "get",
                        lambda self, lid: started if lid == "login-a" else None)

    async def submit(self, login_id, code):
        return SimpleNamespace(state=LoginState.success, token="sk-ant-archers-new",
                               oauth_tokens=None, message=None)

    monkeypatch.setattr(oauth_login.OAuthLoginManager, "submit_code", submit)

    resp = await ctx["client"].post(
        "/api/credentials/oauth/complete",
        json={"login_id": "login-a", "code": "c", "label": "mine", "credential_id": vera_cred},
        headers=_as(ctx["archer"]["token"]),
    )

    assert resp.status_code == 404, resp.text
    assert await _row(ctx["db"], vera_cred) == before, "Vera's credential was overwritten"


# ------------------------------------- C4: an agent's connectors, at use too


@pytest.mark.asyncio
async def test_an_agent_loads_only_its_owners_connectors(two_accounts):  # noqa: F811
    """Enabling checks ownership; loading did not. A link that crosses accounts
    would have put the other account's installation into the agent's prompt."""
    ctx = two_accounts
    db = ctx["db"]
    archer_agent = ctx["archer"]["agent"]["id"]
    for iid, owner in (("inst-archer", "archer"), ("inst-vera", "vera")):
        await db.save_connector_installation(
            installation_id=iid, kind="gmail", label=iid, auth_type="oauth",
            secret_encrypted="x", created_at="t", user_id=ctx[owner]["user"]["id"],
        )
    # Written directly: the routes refuse this link, so it can only be a row
    # that predates the check or a bug elsewhere — exactly what use-time
    # checking is for.
    await db.conn.execute(
        "INSERT INTO agent_connectors (agent_id, installation_id) VALUES (?, ?), (?, ?)",
        (archer_agent, "inst-archer", archer_agent, "inst-vera"),
    )
    await db.conn.commit()

    rows = await db.get_enabled_connectors_for_agent(archer_agent)

    assert [r["id"] for r in rows] == ["inst-archer"]


# ------------------------------- the connector routes the audit had to retype


@pytest.mark.asyncio
async def test_marking_an_installation_for_reconnect_is_the_owners_alone(two_accounts, monkeypatch):  # noqa: F811
    """`POST …/mark-needs-reconnect` had no test, and the audit found it passing
    the account positionally to a parameter made keyword-only — every call a
    500. A connector tool calls it on a provider 401, so in production it is
    how a revoked Gmail sign-in gets flagged at all."""
    from server.connector_manager import ConnectorManager
    from server.routers import connectors as connectors_router

    ctx = two_accounts
    db = ctx["db"]
    monkeypatch.setattr(connectors_router, "_manager", ConnectorManager(db))
    for iid, owner in (("inst-archer", "archer"), ("inst-vera", "vera")):
        await db.save_connector_installation(
            installation_id=iid, kind="gmail", label=iid, auth_type="oauth",
            secret_encrypted="x", created_at="t", user_id=ctx[owner]["user"]["id"],
        )
    headers = _as(ctx["archer"]["token"])

    own = await ctx["client"].post("/api/connectors/inst-archer/mark-needs-reconnect", headers=headers)
    foreign = await ctx["client"].post("/api/connectors/inst-vera/mark-needs-reconnect", headers=headers)

    assert own.status_code == 204, own.text
    assert foreign.status_code == 404, foreign.text
    archer_row = await db.get_connector_installation("inst-archer", None)
    vera_row = await db.get_connector_installation("inst-vera", None)
    assert archer_row["needs_reconnect"]
    assert not vera_row["needs_reconnect"], "Vera's installation was flagged"
