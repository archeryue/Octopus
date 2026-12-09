"""Turning this install into its first account (multi-tenancy.md §9).

The one irreversible step in the plan, so what is tested is what a failure
would leave behind — not just the happy path. A half-upgraded install, with an
account whose credentials do not decrypt or with rows nobody owns, is worse
than either the before or the after.
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from server import crypto, deps
from server.bootstrap import BootstrapError, bootstrap_first_account
from server.config import settings
from server.crypto import decrypt, encrypt
from server.database import Database
from server.main import app
from server.routers import auth as auth_router
from server.session_manager import session_manager
from server.users import UserManager
from server.workspace import paths_for


async def _stored_secret(db, credential_id: str) -> str:
    """The ciphertext as it sits in the split-out secrets table."""
    cursor = await db.conn.execute(
        "SELECT secret_encrypted FROM credential_secrets WHERE credential_id = ?",
        (credential_id,),
    )
    row = await cursor.fetchone()
    return row[0]


@pytest.fixture
async def legacy(tmp_path, monkeypatch):
    """An install as it was before accounts: rows with no owner, secrets keyed
    to `OCTOPUS_AUTH_TOKEN`, sessions working outside any workspace."""
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "auth_token", "the-old-token")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "legacy-agents"))
    crypto._MASTER_CACHE.clear()

    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    agent = await db.get_system_agent(user_id=None)
    await db.save_session(
        session_id="s-old",
        name="work in progress",
        working_dir="/home/somebody/a-repo",
        created_at="2026-01-01T00:00:00Z",
        agent_id=agent["id"], user_id=None,
    )
    await db.save_credential(
        credential_id="cred-1",
        backend="claude-code",
        label="Claude",
        auth_type="api_key",
        secret_encrypted=encrypt("sk-ant-the-real-key", "the-old-token"),
        created_at="2026-01-01T00:00:00Z", user_id=None,
    )
    # Agent memory where a pre-accounts install keeps it.
    legacy_memory = tmp_path / "legacy-agents" / agent["id"] / "memory"
    legacy_memory.mkdir(parents=True)
    (legacy_memory / "MEMORY.md").write_text("- [Magic word](magic.md)\n")

    try:
        yield db, agent
    finally:
        await db.close()
        session_manager.sessions.clear()


@pytest.mark.asyncio
async def test_the_upgrade_hands_over_everything_that_was_here(legacy):
    db, agent = legacy

    summary = await bootstrap_first_account(
        db, username="archer", password="password1"
    )

    user = await db.get_user(summary["user_id"])
    assert user["is_admin"] is True, "the first account has to be able to invite"

    # The credential still opens — with the account's key, not the old token.
    row = await _stored_secret(db, "cred-1")
    users = UserManager(db)
    assert decrypt(row, users.data_key(user)) == "sk-ant-the-real-key"
    with pytest.raises(ValueError):
        decrypt(row, "the-old-token")

    # Every row belongs to them, and nothing is left unowned.
    assert summary["adopted"].get("sessions") == 1
    assert await db.count_orphan_rows() == {}

    # Their existing working directory keeps working, which is the difference
    # between an upgrade and a breakage.
    assert "/home/somebody/a-repo" in json.loads(user["extra_roots"])

    # Agent memory moved under them rather than being left behind.
    moved = paths_for(user["id"]).agents / agent["id"] / "memory" / "MEMORY.md"
    assert moved.exists() and "Magic word" in moved.read_text()


@pytest.mark.asyncio
async def test_a_secret_that_will_not_decrypt_changes_nothing(legacy):
    """The failure that matters. Re-keying reads everything before it writes
    anything, so a row that cannot be decrypted costs nothing rather than
    leaving half the secrets keyed to something nobody has."""
    db, _agent = legacy
    await db.save_credential(
        credential_id="cred-broken",
        backend="claude-code",
        label="Corrupt",
        auth_type="api_key",
        secret_encrypted="not-a-ciphertext",
        created_at="2026-01-01T00:00:00Z", user_id=None,
    )

    with pytest.raises(BootstrapError):
        await bootstrap_first_account(db, username="archer", password="password1")

    # The good secret is untouched and still opens with the old token.
    assert decrypt(await _stored_secret(db, "cred-1"), "the-old-token")


@pytest.mark.asyncio
async def test_it_can_only_happen_once(legacy):
    db, _agent = legacy
    await bootstrap_first_account(db, username="archer", password="password1")
    with pytest.raises(BootstrapError) as e:
        await bootstrap_first_account(db, username="vera", password="password2")
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_the_route_is_the_only_way_in_and_closes_behind_itself(legacy):
    """The install token authenticates the upgrade and stops working the
    instant it succeeds — the same fact stated twice."""
    db, _agent = legacy
    auth_router.set_db(db)
    deps.set_user_manager(UserManager(db))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        state = await c.get("/api/auth/state")
        assert state.status_code == 200 and state.json()["accounts_exist"] is False

        res = await c.post(
            "/api/auth/bootstrap",
            json={"username": "archer", "password": "password1"},
            headers={"Authorization": "Bearer the-old-token"},
        )
        assert res.status_code == 200
        token = res.json()["token"]

        # The install token is now dead, the session bearer works, and the
        # screen knows which question to ask.
        assert (
            await c.get(
                "/api/auth/identity", headers={"Authorization": "Bearer the-old-token"}
            )
        ).status_code == 401
        assert (
            await c.get(
                "/api/auth/identity", headers={"Authorization": f"Bearer {token}"}
            )
        ).json()["label"] == "archer"
        assert (await c.get("/api/auth/state")).json()["accounts_exist"] is True

        # And it cannot be used a second time, even with the old token.
        again = await c.post(
            "/api/auth/bootstrap",
            json={"username": "vera", "password": "password2"},
            headers={"Authorization": "Bearer the-old-token"},
        )
        assert again.status_code == 401


@pytest.mark.asyncio
async def test_the_live_sessions_are_adopted_too(legacy):
    """The rows are only half of it.

    `adopt_orphan_rows` updates the database; the `Session` objects already in
    memory keep `user_id = None`. A server that is not restarted therefore goes
    on filtering the new owner's own sessions out of their own list, and fans
    their frames out to everyone — `_audience` reads the same field. Found in
    the e2e run: after claiming the install, the session made a moment earlier
    vanished from the sidebar.
    """
    db, _agent = legacy
    # The manager as a running server has it: loaded before the account existed.
    await session_manager.initialize(db)
    assert session_manager.sessions["s-old"].user_id is None

    summary = await bootstrap_first_account(
        db,
        username="archer",
        password="password1",
        session_manager=session_manager,
    )

    assert summary["live_sessions_adopted"] == 1
    assert session_manager.sessions["s-old"].user_id == summary["user_id"]
    # And the owner can now see it without the server being restarted.
    assert [s.id for s in session_manager.list_sessions(summary["user_id"])] == [
        "s-old"
    ]


@pytest.mark.asyncio
async def test_every_secret_still_opens_through_the_paths_that_read_it(legacy):
    """Re-keying is only half of it: the readers have to find the same key.

    Both of them derive it from the *row's* owner — `data_key_for(row["user_id"])`
    — and neither `_CREDENTIAL_COLS` nor `_CONNECTOR_COLS` selected `user_id`,
    so `row.get("user_id")` was None and the key fell back to the install
    token. The connector path answered 500; the credential path is worse,
    because `resolve_credential_by_id` catches the failure and runs the turn
    *without* the user's credential — silently, on every turn, forever.

    Found by deploying a copy of a real install and asking it for a connector
    token. So this asserts through the readers rather than by re-deriving the
    key, which is exactly what the earlier tests did and why they passed.
    """
    from server import deps
    from server.connector_manager import ConnectorManager
    from server.crypto import encrypt
    from server.users import UserManager

    db, _agent = legacy
    users = UserManager(db)
    deps.set_user_manager(users)

    # A connector installation, keyed to the install token, as one written
    # before accounts would be.
    await db.save_connector_installation(
        installation_id="inst-1",
        kind="github",
        label="archeryue",
        auth_type="oauth",
        secret_encrypted=encrypt(
            json.dumps({"access_token": "gho_real", "expires_at_epoch": None}),
            "the-old-token",
        ),
        created_at="2026-01-01T00:00:00Z", user_id=None,
    )

    summary = await bootstrap_first_account(
        db, username="archer", password="password1"
    )
    uid = summary["user_id"]

    # The rows can say who owns them...
    cred = (await db.load_credentials(uid))[0]
    assert cred["user_id"] == uid, "a credential row cannot name its owner"
    inst = await db.get_connector_installation("inst-1", uid)
    assert inst["user_id"] == uid, "an installation row cannot name its owner"

    # ...so the readers find the right key. Through the real call, not a
    # key this test derived for itself.
    mgr = ConnectorManager(db)
    token = await mgr.get_access_token("inst-1", user_id=None)
    assert token["access_token"] == "gho_real"

    session_manager.sessions.clear()
    await session_manager.initialize(db)
    resolved = await session_manager.resolve_credential_by_id(
        cred["id"], owner=uid, style="env", context="test"
    )
    assert resolved is not None, (
        "the credential resolved to nothing — the turn would have run without it"
    )


@pytest.mark.asyncio
async def test_the_first_account_keeps_the_installs_default_agent(legacy):
    """Its Default Agent is the one the install already had — the one every
    old session belongs to — not a second one made at account creation."""
    db, agent = legacy
    summary = await bootstrap_first_account(db, username="archer", password="password1")
    assert summary["default_agent"] == agent["id"]
    assert (await db.get_system_agent(summary["user_id"]))["id"] == agent["id"]
    cursor = await db.conn.execute(
        "SELECT COUNT(*) FROM agents WHERE is_system = 1 AND user_id = ?",
        (summary["user_id"],),
    )
    assert (await cursor.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_without_adoption_the_first_account_gets_a_fresh_default_agent(legacy):
    db, agent = legacy
    summary = await bootstrap_first_account(
        db, username="archer", password="password1", adopt=False
    )
    made = await db.get_system_agent(summary["user_id"])
    assert made is not None and made["id"] != agent["id"]
    assert summary["default_agent"] == made["id"]


@pytest.mark.asyncio
async def test_bootstrap_moves_an_adopted_sessions_files_to_its_owner(legacy, tmp_path, monkeypatch):
    """Uploads and prompt spills were once in the install's shared
    directories (runtime-providers.md §12); an adopted session's move with it,
    so its account finds them — and nobody else's can."""
    from server.attachments import get_path, save_upload
    from server.bootstrap import move_files_to_owners
    from server.large_prompts import LARGE_PROMPT_THRESHOLD_BYTES, spill_if_large

    db, _agent = legacy
    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path / "shared-att"))
    monkeypatch.setattr(settings, "large_prompts_dir", str(tmp_path / "shared-lp"))
    rec = await save_upload(None, "s-old", "notes.txt", b"from before")
    await spill_if_large(None, "s-old", "x" * (LARGE_PROMPT_THRESHOLD_BYTES + 1))

    summary = await bootstrap_first_account(db, username="archer", password="password1")
    uid = summary["user_id"]
    assert summary["files_moved"] == {
        "attachments": 1, "large_prompts": 1, "codex_home": 0, "antigravity_home": 0,
    }

    moved = await get_path(uid, "s-old", rec.id)
    assert moved is not None and open(moved, "rb").read() == b"from before"
    assert await get_path(None, "s-old", rec.id) is None
    assert len(list((paths_for(uid).large_prompts / "s-old").glob("*.txt"))) == 1
    assert not (tmp_path / "shared-lp" / "s-old").exists()
    # Idempotent: a second pass (every start runs one) finds nothing to move.
    assert await move_files_to_owners(db) == {
        "attachments": 0, "large_prompts": 0, "codex_home": 0, "antigravity_home": 0,
    }


@pytest.mark.asyncio
async def test_a_half_finished_move_is_merged(legacy, tmp_path, monkeypatch):
    """A crash between two renames leaves the session's files on both sides;
    the next pass merges them and drops the emptied source."""
    from server.bootstrap import move_files_to_owners

    db, _agent = legacy
    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path / "shared-att"))
    summary = await bootstrap_first_account(db, username="archer", password="password1")
    uid = summary["user_id"]
    shared = tmp_path / "shared-att" / "s-old"
    shared.mkdir(parents=True)
    (shared / "a__left.txt").write_bytes(b"left")
    own = paths_for(uid).attachments / "s-old"
    own.mkdir(parents=True)
    (own / "b__there.txt").write_bytes(b"there")

    assert (await move_files_to_owners(db))["attachments"] == 1
    assert sorted(p.name for p in own.iterdir()) == ["a__left.txt", "b__there.txt"]
    assert not shared.exists()


@pytest.mark.asyncio
async def test_an_accounts_codex_home_moves_to_its_own_directory(legacy, tmp_path, monkeypatch):
    """A Codex credential is its CODEX_HOME; an account's once lived in the
    install's shared `codex` directory. It moves under the account, the row
    is re-pointed, and the credential still resolves."""
    from server.bootstrap import move_files_to_owners
    from server.codex_login import codex_home_for

    db, _agent = legacy
    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path / "shared-codex"))
    await db.save_credential(
        credential_id="cx-1", backend="codex", label="Codex", auth_type="oauth",
        secret_encrypted=encrypt(str(tmp_path / "shared-codex" / "cx-1"), "the-old-token"),
        created_at="2026-01-01T00:00:00Z", user_id=None,
    )
    shared = tmp_path / "shared-codex" / "cx-1"
    shared.mkdir(parents=True)
    (shared / "auth.json").write_text("{}")

    summary = await bootstrap_first_account(db, username="archer", password="password1")
    uid = summary["user_id"]
    assert summary["files_moved"]["codex_home"] == 1
    home = codex_home_for(uid, "cx-1")
    assert (paths_for(uid).codex_home / "cx-1" / "auth.json").is_file()
    assert home == str(paths_for(uid).codex_home / "cx-1")
    assert not shared.exists()
    row = await db.get_credential("cx-1", uid)
    assert decrypt(row["secret_encrypted"], await UserManager(db).data_key_for(uid)) == home
    cred = await session_manager.resolve_credential_by_id("cx-1", owner=uid, style="home_dir")
    assert cred is not None and cred.home_dir == home
    assert (await move_files_to_owners(db))["codex_home"] == 0


@pytest.mark.asyncio
async def test_an_accounts_antigravity_home_moves_to_its_own_directory(legacy, tmp_path, monkeypatch):
    """An Antigravity credential is a home holding agy's `.gemini/`, kept
    like a Codex home: it moves under the account that owns the row, the row
    is re-pointed, and the sign-in still resolves for an Antigravity turn."""
    from server.antigravity_login import TOKEN_FILE, antigravity_home_for
    from server.bootstrap import move_files_to_owners

    db, _agent = legacy
    monkeypatch.setattr(settings, "antigravity_home_dir", str(tmp_path / "shared-agy"))
    await db.save_credential(
        credential_id="ag-1", backend="antigravity", label="Google", auth_type="oauth",
        secret_encrypted=encrypt(str(tmp_path / "shared-agy" / "ag-1"), "the-old-token"),
        created_at="2026-01-01T00:00:00Z", user_id=None,
    )
    shared = tmp_path / "shared-agy" / "ag-1"
    (shared / TOKEN_FILE).parent.mkdir(parents=True)
    (shared / TOKEN_FILE).write_text("{}")

    summary = await bootstrap_first_account(db, username="archer", password="password1")
    uid = summary["user_id"]
    assert summary["files_moved"]["antigravity_home"] == 1
    home = antigravity_home_for(uid, "ag-1")
    assert home == str(paths_for(uid).antigravity_home / "ag-1")
    assert (paths_for(uid).antigravity_home / "ag-1" / TOKEN_FILE).is_file()
    assert not shared.exists()
    row = await db.get_credential("ag-1", uid)
    assert decrypt(row["secret_encrypted"], await UserManager(db).data_key_for(uid)) == home
    cred = await session_manager.resolve_credential_by_id(
        "ag-1", owner=uid, style="home_dir", backend="antigravity"
    )
    assert cred is not None and cred.home_dir == home and cred.backend == "antigravity"
    assert (await move_files_to_owners(db))["antigravity_home"] == 0
