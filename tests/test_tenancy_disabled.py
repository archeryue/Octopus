"""Disabled means off, everywhere (multi-tenancy-gaps.md §9 step 5: H5, S3,
C5; design §7.3).

Disabling used to revoke login tokens and nothing else: running turns and held
processes went on, the scheduler fired, connector tokens refreshed, and MCP
scope bearers — which never expired and sat in every CLI's argv — kept
opening every route as the account. One predicate now answers "may this
account act", and every path that acts without signing in asks it.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from server import deps, mcp_identity
from server.config import settings
from server.connector_manager import ConnectorError, ConnectorManager
from server.crypto import encrypt
from server.mcp_identity import mint
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from server.sessions.turns import AccountDisabled
from tests.test_tenant_isolation import (  # noqa: F401  (fixture)
    _as,
    acting_for_person,
    two_accounts,
)


async def _disable(ctx, who: str, disabled: bool = True) -> None:
    """Through the admin route, as an operator would."""
    users = deps._user_manager
    assert users is not None
    admin = await users.create_user(
        username=f"root{int(disabled)}{who}", password="password9", is_admin=True
    )
    token = await users.issue_token(admin["id"])
    resp = await ctx["client"].post(
        f"/api/auth/users/{ctx[who]['user']['id']}/disabled",
        json={"disabled": disabled}, headers=_as(token),
    )
    assert resp.status_code == 200, resp.text


# ------------------------------------------------ scope bearers expire (H5)


def test_a_scope_bearer_expires():
    bearer = mint("s1", None, "u1")
    assert mcp_identity.verify(bearer) is not None
    later = time.time() + settings.mcp_scope_ttl_seconds + 1
    real_time = time.time
    try:
        mcp_identity.time.time = lambda: later  # type: ignore[assignment]
        assert mcp_identity.verify(bearer) is None
    finally:
        mcp_identity.time.time = real_time  # type: ignore[assignment]


def test_a_scope_bearers_expiry_cannot_be_pushed_back():
    session_id, inst, user, expires, sig = mint("s1", None, "u1").split(".")
    edited = ".".join([session_id, inst, user, str(int(expires) + 86400), sig])
    assert mcp_identity.verify(edited) is None


def test_a_bearer_minted_before_expiry_existed_is_refused():
    """The old four-part form carried no expiry at all."""
    session_id, inst, user, _expires, sig = mint("s1", None, "u1").split(".")
    assert mcp_identity.verify(".".join([session_id, inst, user, sig])) is None


# ---------------------------- a disabled account's bearers stop working (H5)


@pytest.mark.asyncio
async def test_a_disabled_accounts_scope_bearer_opens_nothing(two_accounts):  # noqa: F811
    ctx = two_accounts
    vera = ctx["vera"]
    await acting_for_person(ctx, "vera")
    await acting_for_person(ctx, "archer")
    bearer = mint(vera["session"].id, None, vera["user"]["id"])
    assert (await ctx["client"].get("/api/sessions", headers=_as(bearer))).status_code == 200

    await _disable(ctx, "vera")

    assert await deps.verified_scope(bearer) is None
    assert (await ctx["client"].get("/api/sessions", headers=_as(bearer))).status_code == 401
    # Archer's are untouched.
    archer = mint(ctx["archer"]["session"].id, None, ctx["archer"]["user"]["id"])
    assert (await ctx["client"].get("/api/sessions", headers=_as(archer))).status_code == 200


# --------------------------------- disabling stops what is running, now (H5)


class _HeldProcess:
    def __init__(self) -> None:
        self.stopped = False
        self.reusable = True

    def is_alive(self) -> bool:
        return not self.stopped

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_disabling_stops_the_accounts_processes_and_queue_only(two_accounts):  # noqa: F811
    from server.sessions.base import QueuedPrompt

    ctx = two_accounts
    vera, archer = ctx["vera"]["session"], ctx["archer"]["session"]
    vera_proc, archer_proc = _HeldProcess(), _HeldProcess()
    vera._backend, archer._backend = vera_proc, archer_proc  # type: ignore[assignment]
    vera._pending_queue.append(QueuedPrompt(prompt="later", attachment_ids=[]))

    await _disable(ctx, "vera")

    assert vera_proc.stopped and vera._backend is None
    assert list(vera._pending_queue) == []
    assert not archer_proc.stopped and archer._backend is archer_proc
    archer._backend = None


@pytest.mark.asyncio
async def test_no_turn_starts_for_a_disabled_account(two_accounts):  # noqa: F811
    """Every turn passes `start_message` / `send_message`: a delegation reply,
    or a bg result cannot start one either."""
    ctx = two_accounts
    await _disable(ctx, "vera")
    vera = ctx["vera"]["session"]

    with pytest.raises(AccountDisabled):
        await session_manager.start_message(vera.id, "hello")
    with pytest.raises(AccountDisabled):
        async for _ in session_manager.send_message(vera.id, "hello"):
            pass
    await session_manager._require_active_owner(ctx["archer"]["session"])  # no raise


# ------------------------------------------- schedules do not fire (S3)


@pytest.mark.asyncio
async def test_a_disabled_accounts_schedule_does_not_fire_and_resumes_when_enabled(
    two_accounts, monkeypatch  # noqa: F811
):
    ctx = two_accounts
    runner = ScheduleRunner(session_manager, ctx["db"])
    vera_agent = ctx["vera"]["agent"]["id"]
    await ctx["db"].save_schedule(
        schedule_id="vera-daily", agent_id=vera_agent, name="daily", prompt="go",
        interval_seconds=3600, created_at="t",
    )
    created: list[str] = []

    async def create_session(agent_id, *a, **k):
        created.append(agent_id)
        raise ValueError("stop here")  # the fire got as far as starting a run

    monkeypatch.setattr(session_manager, "create_session", create_session)

    await _disable(ctx, "vera")
    await runner._fire("vera-daily", vera_agent, "go")
    assert created == [], "a disabled account's schedule fired"
    assert (await ctx["db"].load_schedules(None))[0]["id"] == "vera-daily", "the schedule was removed"

    await _disable(ctx, "vera", disabled=False)
    await runner._fire("vera-daily", vera_agent, "go")
    assert created == [vera_agent], "re-enabling did not bring the schedule back"


# ---------------------------------------- connectors and credentials (C5)


async def _installation(db, owner: str) -> str:
    from server.connector_manager import serialize_secret
    from server.oauth_providers import OAuthTokenSet

    ts = OAuthTokenSet(access_token="tok", refresh_token=None,
                       expires_at_epoch=time.time() + 3600)
    await db.save_connector_installation(
        installation_id="inst-v", kind="gmail", label="v", auth_type="oauth",
        secret_encrypted=encrypt(serialize_secret(ts), await deps.data_key_for(owner)),
        created_at="t", user_id=owner,
    )
    return "inst-v"


@pytest.mark.asyncio
async def test_a_disabled_accounts_connector_hands_out_nothing(two_accounts):  # noqa: F811
    ctx = two_accounts
    vera_id = ctx["vera"]["user"]["id"]
    iid = await _installation(ctx["db"], vera_id)
    mgr = ConnectorManager(ctx["db"])
    assert (await mgr.get_access_token(iid, vera_id))["access_token"] == "tok"

    await _disable(ctx, "vera")
    with pytest.raises(ConnectorError):
        await mgr.get_access_token(iid, vera_id)

    await _disable(ctx, "vera", disabled=False)
    assert (await mgr.get_access_token(iid, vera_id))["access_token"] == "tok"


@pytest.mark.asyncio
async def test_a_disabled_accounts_credential_does_not_resolve(two_accounts):  # noqa: F811
    from server.harness import get_harness

    ctx = two_accounts
    vera_id = ctx["vera"]["user"]["id"]
    await ctx["db"].save_credential(
        credential_id="cred-v", backend="claude-code", label="v", auth_type="api_key",
        secret_encrypted=encrypt("sk-ant-v", await deps.data_key_for(vera_id)),
        created_at="t", user_id=vera_id,
    )
    session: Any = SimpleNamespace(id="s", credential_id="cred-v", user_id=vera_id)
    harness = get_harness("claude-code")
    assert await session_manager.resolve_session_credential(session, None, harness) is not None

    await _disable(ctx, "vera")
    assert await session_manager.resolve_session_credential(session, None, harness) is None


# ------------------------- a held process is not reused past its bearers


@pytest.mark.asyncio
async def test_a_held_process_near_its_scope_expiry_is_not_reused(two_accounts):  # noqa: F811
    session = two_accounts["archer"]["session"]
    proc = _HeldProcess()
    session._backend = proc  # type: ignore[assignment]
    session._backend_spawned_at = time.time() - settings.mcp_scope_ttl_seconds + 60

    assert session_manager._reusable_run(session, session.working_dir, None, None, None) is None
    session._backend = None


# ------------------------------------------- the install token (H8)


@pytest.mark.asyncio
async def test_rotating_the_install_token_is_refused_once_accounts_exist(two_accounts, monkeypatch):  # noqa: F811
    """Any signed-in account could call it; it rewrote the operator's env
    files and then failed."""
    called: list[str] = []

    async def must_not_run(*a, **k):
        called.append("rotated")

    monkeypatch.setattr("server.routers.auth.rotate_auth_token", must_not_run)
    resp = await two_accounts["client"].post(
        "/api/auth/rotate", json={"new_token": "a-brand-new-token-1234567890"},
        headers=_as(two_accounts["vera"]["token"]),
    )
    assert resp.status_code == 409, resp.text
    assert called == []
