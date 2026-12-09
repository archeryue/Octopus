"""Updating a harness CLI is a release, and only the admin's (harness-errors.md §5.1).

What is pinned: who is told an update exists (the admin, or the operator before
accounts — everybody else sees the version alone), who may start one, what the
agent releasing it is asked to move (every pin the profile names, each one an
`ARG` the Dockerfile really has), and that asking twice for the same version
opens the release already under way rather than a second.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server import crypto, deps
from server.agent_manager import AgentManager
from server.cli_updates import UpdateRefused, release_request
from server.config import settings
from server.database import Database
from server.harness import all_backends, get_harness, health
from server.harness.health import CliHealth, CliHealthMonitor
from server.main import app
from server.routers import agents as agents_router
from server.routers import auth as auth_router
from server.session_manager import session_manager
from server.users import UserManager

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"


def _health(backend: str, status: str = "outdated", version: str = "2.1.332",
            latest: str | None = "2.1.337") -> CliHealth:
    return CliHealth(
        backend=backend,
        status=status,  # type: ignore[arg-type]
        version=version,
        latest=latest if status == "outdated" else None,
        path=f"/opt/node/bin/{backend}",
        detail=(
            f"{backend} {version} is installed; {latest} is the current release"
            if status == "outdated"
            else None
        ),
        checked_at="2026-12-09T00:00:00+00:00",
    )


def _monitor(monkeypatch, *healths: CliHealth) -> CliHealthMonitor:
    mon = CliHealthMonitor()
    for h in healths:
        mon._results[h.backend] = h
    monkeypatch.setattr(health, "cli_health", mon)
    return mon


# --------------------------------------------------------------- the pins


@pytest.mark.parametrize("backend", all_backends())
def test_every_pin_is_an_arg_of_the_dockerfile(backend):
    """A pin the Dockerfile lacks would send an agent to move a line that is
    not there — and the image would go on shipping the old CLI."""
    pins = get_harness(backend).profile.image_pins
    assert pins, f"{backend} names no pin: its CLI could never be updated"
    args = set(re.findall(r"^ARG (\w+)=", DOCKERFILE.read_text(), flags=re.M))
    assert set(pins) <= args, set(pins) - args


@pytest.mark.parametrize("backend", all_backends())
def test_the_request_names_the_change_and_how_it_is_released(backend):
    profile = get_harness(backend).profile
    text = release_request(backend, _health(backend))
    assert text.startswith(f"[cli-update:{backend}] Update {profile.display_name}")
    assert "from 2.1.332 to 2.1.337" in text
    for pin in profile.image_pins:
        assert pin in text
    assert "never in place" in text
    assert "staging first" in text and "production" in text
    assert "every suite" in text


def test_a_manifest_cli_is_pinned_from_its_manifest():
    """agy is not on npm: the build and the sha come from the manifest the
    version does, and a manifest that has moved on since the check wins."""
    text = release_request("antigravity", _health("antigravity", version="1.5.27", latest="1.5.30"))
    profile = get_harness("antigravity").profile
    assert profile.release_manifest and profile.release_manifest in text
    assert "AGY_BUILD" in text and "AGY_SHA512" in text and "`sha512`" in text
    assert "moved past 1.5.30" in text


def test_an_npm_cli_names_its_package():
    text = release_request("codex", _health("codex", version="0.164.0", latest="0.174.0"))
    assert "Set CODEX_VERSION to 0.174.0" in text and "@openai/codex" in text


@pytest.mark.parametrize("status", ["ok", "missing", "broken"])
def test_only_an_outdated_cli_can_be_updated(status):
    with pytest.raises(UpdateRefused):
        release_request("claude-code", _health("claude-code", status=status))


# ----------------------------------------------------- what each person sees


def test_version_only_hides_an_update_and_nothing_else():
    seen = _health("claude-code").version_only()
    assert (seen.status, seen.latest, seen.detail) == ("ok", None, None)
    assert seen.version == "2.1.332"
    broken = _health("codex", status="broken")
    broken = CliHealth(**{**broken.to_dict(), "detail": "node: not found"})  # type: ignore[arg-type]
    assert broken.version_only() == broken, "a CLI that is not working is everybody's news"


@pytest.fixture
async def accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    crypto._MASTER_CACHE.clear()
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    auth_router.set_db(db)
    agents_router.set_manager(AgentManager(db))
    users = UserManager(db)
    deps.set_user_manager(users)

    admin = await users.create_user(username="archer", password="password1", is_admin=True)
    member = await users.create_user(username="vera", password="password2")
    mgr = AgentManager(db)
    started: list[tuple[str, str]] = []

    async def start_message(session_id: str, prompt: str, *_a, **_k) -> None:
        started.append((session_id, prompt))

    monkeypatch.setattr(session_manager, "start_message", start_message)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield {
            "client": c,
            "started": started,
            "admin": {
                "headers": {"Authorization": f"Bearer {await users.issue_token(admin['id'])}"},
                "agent": await mgr.create_agent(name="Releaser", user_id=admin["id"]),
            },
            "member": {
                "headers": {"Authorization": f"Bearer {await users.issue_token(member['id'])}"},
                "agent": await mgr.create_agent(name="Vera's", user_id=member["id"]),
            },
        }
    await db.close()
    session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_only_the_admin_is_told_an_update_exists(accounts, monkeypatch):
    _monitor(monkeypatch, _health("claude-code"))
    c = accounts["client"]
    admin = (await c.get("/api/backends", headers=accounts["admin"]["headers"])).json()
    assert admin["health"]["claude-code"]["status"] == "outdated"
    assert admin["health"]["claude-code"]["latest"] == "2.1.337"

    member = (await c.get("/api/backends", headers=accounts["member"]["headers"])).json()
    seen = member["health"]["claude-code"]
    assert (seen["status"], seen["version"], seen["latest"], seen["detail"]) == (
        "ok", "2.1.332", None, None,
    )


@pytest.mark.asyncio
async def test_the_operator_before_accounts_is_told(monkeypatch):
    _monitor(monkeypatch, _health("codex", version="0.164.0", latest="0.174.0"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        body = (await c.get("/api/backends", headers={"Authorization": "Bearer changeme"})).json()
    assert body["health"]["codex"]["latest"] == "0.174.0"


@pytest.mark.asyncio
async def test_the_admin_starts_a_release_in_their_agents_session(accounts, monkeypatch):
    _monitor(monkeypatch, _health("claude-code"))
    c, admin = accounts["client"], accounts["admin"]
    res = await c.post(
        "/api/backends/claude-code/update",
        json={"agent_id": admin["agent"]["id"]},
        headers=admin["headers"],
    )
    assert res.status_code == 201, res.text
    sid = res.json()["session"]["id"]
    assert res.json()["session"]["agent_id"] == admin["agent"]["id"]
    assert res.json()["created"] is True
    session = session_manager.sessions[sid]
    assert session.agent_id == admin["agent"]["id"]
    assert session.name == "Update Claude Code to 2.1.337"
    [(started_sid, prompt)] = accounts["started"]
    assert started_sid == sid and prompt.startswith("[cli-update:claude-code]")

    again = await c.post(
        "/api/backends/claude-code/update",
        json={"agent_id": admin["agent"]["id"]},
        headers=admin["headers"],
    )
    assert again.status_code == 200
    assert again.json()["session"]["id"] == sid and again.json()["created"] is False
    assert len(accounts["started"]) == 1, "one release of one change"


@pytest.mark.asyncio
async def test_nobody_else_can_start_one(accounts, monkeypatch):
    _monitor(monkeypatch, _health("claude-code"))
    c, member = accounts["client"], accounts["member"]
    res = await c.post(
        "/api/backends/claude-code/update",
        json={"agent_id": member["agent"]["id"]},
        headers=member["headers"],
    )
    assert res.status_code == 403
    unauthenticated = await c.post(
        "/api/backends/claude-code/update", json={"agent_id": member["agent"]["id"]}
    )
    assert unauthenticated.status_code == 401
    assert accounts["started"] == []


@pytest.mark.asyncio
async def test_the_admin_cannot_hand_it_to_someone_elses_agent(accounts, monkeypatch):
    _monitor(monkeypatch, _health("claude-code"))
    res = await accounts["client"].post(
        "/api/backends/claude-code/update",
        json={"agent_id": accounts["member"]["agent"]["id"]},
        headers=accounts["admin"]["headers"],
    )
    assert res.status_code == 404
    assert accounts["started"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "healths, backend, code",
    [
        ((), "claude-code", 409),  # not checked yet
        ((_health("claude-code", status="ok"),), "claude-code", 409),
        ((_health("claude-code"),), "no-such-cli", 404),
    ],
)
async def test_nothing_to_update_is_refused(accounts, monkeypatch, healths, backend, code):
    _monitor(monkeypatch, *healths)
    res = await accounts["client"].post(
        f"/api/backends/{backend}/update",
        json={"agent_id": accounts["admin"]["agent"]["id"]},
        headers=accounts["admin"]["headers"],
    )
    assert res.status_code == code, res.text
    assert accounts["started"] == []
