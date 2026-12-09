"""In-app Antigravity sign-in (server/antigravity_login.py + the generic
OAuth-redirect routes), against a fake `agy acp --login`.

The fake prints a Google link as agy does, reads the pasted code, and writes
agy's token file into the credential's home on success — so what these pin
is Octopus's half: the URL scraped, the code handed over, the home kept or
removed, and the credential row that names it.
"""

from __future__ import annotations

import os
import sys

import pytest
from httpx import ASGITransport, AsyncClient

from server import antigravity_login as al
from server.config import settings
from server.database import Database
from server.main import app
from server.routers import credentials as credentials_mod

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
_FAKE = os.path.join(os.path.dirname(__file__), "_fixtures", "fake_agy_login.py")
# The real builder, before the autouse fixture points it at the fake.
_REAL_ARGV = al.build_agy_login_argv


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "antigravity_home_dir", str(tmp_path / "antigravity"))
    seen: list[str] = []

    def argv(gemini_dir: str) -> list[str]:
        seen.append(gemini_dir)
        return [sys.executable, _FAKE, "acp", "--login", "--gemini-dir", gemini_dir]

    monkeypatch.setattr(al, "build_agy_login_argv", argv)
    monkeypatch.delenv("FAKE_AGY_LOGIN_MODE", raising=False)
    al.agy_login_manager._sessions.clear()
    yield seen
    al.agy_login_manager._sessions.clear()


@pytest.fixture
async def client():
    db = Database(":memory:")
    await db.initialize()
    credentials_mod.set_db(db)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, db
    await db.close()


def _token(home: str) -> str:
    return os.path.join(home, al.TOKEN_FILE)


# --- the manager -------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_scrapes_the_google_link_into_a_fresh_home(_isolate):
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    try:
        assert s.state is al.AgyLoginState.pending
        assert s.url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        # The home is the credential's own, under the account's directory.
        assert s.home == os.path.join(settings.antigravity_home_dir, s.credential_id)
        assert _isolate == [os.path.join(s.home, ".gemini")]
        assert os.path.isdir(os.path.join(s.home, ".gemini"))
    finally:
        await mgr.cancel(s.id)


@pytest.mark.asyncio
async def test_the_code_signs_in_and_the_token_lands_in_the_home():
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    done = await mgr.submit_code(s.id, "4/0AbCd")
    assert done.state is al.AgyLoginState.success
    assert done.account == "person@example.com"
    assert os.path.isfile(_token(s.home))


@pytest.mark.asyncio
async def test_a_rejected_code_fails_in_agys_words_and_removes_the_home(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "bad_code")
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    done = await mgr.submit_code(s.id, "nope")
    assert done.state is al.AgyLoginState.error
    assert "invalid_grant" in done.message
    # agy's last words, never its link: the link carries the PKCE challenge.
    assert "SECRETCHALLENGE" not in done.message
    assert not os.path.exists(s.home)


@pytest.mark.asyncio
async def test_a_clean_exit_without_a_token_is_not_a_sign_in(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "no_token")
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    done = await mgr.submit_code(s.id, "4/0AbCd")
    assert done.state is al.AgyLoginState.error
    assert not os.path.exists(s.home)


@pytest.mark.asyncio
async def test_no_link_fails_the_start_and_removes_the_home(monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "no_url")
    monkeypatch.setattr(al, "_SCRAPE_TIMEOUT_SECONDS", 0.5)
    mgr = al.AgyLoginManager()
    with pytest.raises(RuntimeError, match="didn't print a sign-in link"):
        await mgr.start("Mine", user_id=None)
    assert os.listdir(settings.antigravity_home_dir) == []


@pytest.mark.asyncio
async def test_a_code_that_is_not_one_line_is_refused():
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    try:
        with pytest.raises(RuntimeError, match="paste the code"):
            await mgr.submit_code(s.id, "a\nb")
        with pytest.raises(RuntimeError, match="paste the code"):
            await mgr.submit_code(s.id, "   ")
        assert s.state is al.AgyLoginState.pending
    finally:
        await mgr.cancel(s.id)


@pytest.mark.asyncio
async def test_unknown_and_finished_logins_are_refused():
    mgr = al.AgyLoginManager()
    with pytest.raises(KeyError):
        await mgr.submit_code("nope", "x")
    s = await mgr.start("Mine", user_id=None)
    await mgr.submit_code(s.id, "4/0AbCd")
    with pytest.raises(RuntimeError, match="not waiting for a code"):
        await mgr.submit_code(s.id, "again")


@pytest.mark.asyncio
async def test_cancel_kills_the_login_and_removes_the_home(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "hang")
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    proc = s._proc
    await mgr.cancel(s.id)
    assert s.state is al.AgyLoginState.cancelled
    assert proc.returncode is not None
    assert not os.path.exists(s.home)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["bad_code", "cancel"])
async def test_a_failed_renewal_keeps_the_credentials_home(monkeypatch, how):
    home = al.antigravity_home_for(None, "cred1")
    os.makedirs(os.path.dirname(_token(home)))
    open(_token(home), "w").close()
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "bad_code" if how == "bad_code" else "hang")
    mgr = al.AgyLoginManager()
    s = await mgr.start(reauth_credential_id="cred1", user_id=None)
    assert s.home == home and s.reauth
    if how == "bad_code":
        await mgr.submit_code(s.id, "nope")
    else:
        await mgr.cancel(s.id)
    # Removing it would revoke the very sign-in being renewed.
    assert os.path.isfile(_token(home))


@pytest.mark.asyncio
async def test_an_abandoned_login_is_collected(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "hang")
    mgr = al.AgyLoginManager()
    s = await mgr.start("Mine", user_id=None)
    proc = s._proc
    s._created_at -= al._LOGIN_TTL_SECONDS + 1
    mgr._gc()
    assert mgr.get(s.id) is None
    await proc.wait()
    for task in list(mgr._cleanups):
        await task
    assert not os.path.exists(s.home)


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b"])
def test_a_credential_id_cannot_name_another_directory(bad):
    with pytest.raises(ValueError):
        al.antigravity_home_for(None, bad)


def test_the_real_argv_runs_agy_acp_login_against_the_gemini_dir(monkeypatch):
    monkeypatch.setattr(al, "_which_with_fallback", lambda b: f"/opt/{b}")
    assert _REAL_ARGV("/h/.gemini") == [
        "/opt/agy", "acp", "--login", "--gemini-dir", "/h/.gemini", "--disable-telemetry",
    ]
    monkeypatch.setattr(al, "_which_with_fallback", lambda b: None)
    assert _REAL_ARGV("/h/.gemini") is None


# --- the routes --------------------------------------------------------------


@pytest.mark.asyncio
async def test_sign_in_end_to_end_makes_a_directory_credential(client):
    c, db = client
    start = await c.post(
        "/api/credentials/oauth/start", json={"backend": "antigravity"}, headers=HEADERS
    )
    assert start.status_code == 201, start.text
    login_id = start.json()["login_id"]
    assert start.json()["device_url"].startswith("https://accounts.google.com/")

    done = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": login_id, "code": "4/0AbCd", "label": "Google"},
        headers=HEADERS,
    )
    assert done.status_code == 201, done.text
    body = done.json()
    assert body["backend"] == "antigravity" and body["label"] == "Google"
    assert body["auth_type"] == "oauth"
    home = al.antigravity_home_for(None, body["id"])
    assert os.path.isfile(_token(home))

    # It resolves, for an Antigravity turn, to that home.
    from server.harness import get_harness
    from server.session_manager import SessionManager

    mgr = SessionManager()
    mgr.db = db
    cred = await mgr.resolve_credential_by_id(
        body["id"], style="home_dir", owner=None, backend="antigravity"
    )
    assert cred is not None and cred.home_dir == home and cred.backend == "antigravity"
    # And for nothing else: a Google sign-in is not a Codex home.
    assert await mgr.resolve_credential_by_id(
        body["id"], style="home_dir", owner=None, backend="codex"
    ) is None
    assert get_harness("antigravity").profile.credential_home(None, body["id"]) == home

    # Deleting the credential revokes the sign-in on disk.
    gone = await c.delete(f"/api/credentials/{body['id']}", headers=HEADERS)
    assert gone.status_code == 204
    assert not os.path.exists(home)


@pytest.mark.asyncio
async def test_a_failed_sign_in_writes_no_row(client, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "bad_code")
    c, db = client
    start = await c.post(
        "/api/credentials/oauth/start", json={"backend": "antigravity"}, headers=HEADERS
    )
    done = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": start.json()["login_id"], "code": "x", "label": "G"},
        headers=HEADERS,
    )
    assert done.status_code == 500
    assert "invalid_grant" in done.json()["detail"]
    assert await db.load_credentials(None) == []


@pytest.mark.asyncio
async def test_renewal_signs_in_again_in_the_credentials_own_home(client):
    c, db = client
    await db.save_credential(
        credential_id="cred1", backend="antigravity", label="old", auth_type="oauth",
        secret_encrypted="", created_at="t", user_id=None,
    )
    await db.update_credential("cred1", needs_reconnect=True)
    start = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "antigravity", "reauth_credential_id": "cred1"},
        headers=HEADERS,
    )
    assert start.status_code == 201, start.text
    login_id = start.json()["login_id"]
    assert al.agy_login_manager.get(login_id).home == al.antigravity_home_for(None, "cred1")

    # Naming a different credential at the end is refused: the sign-in was
    # started in cred1's home.
    wrong = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": login_id, "code": "4/0", "label": "new", "credential_id": "other"},
        headers=HEADERS,
    )
    assert wrong.status_code == 400

    done = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": login_id, "code": "4/0", "label": "new", "credential_id": "cred1"},
        headers=HEADERS,
    )
    assert done.status_code == 201, done.text
    assert done.json()["id"] == "cred1"
    row = await db.get_credential("cred1", None)
    assert row["label"] == "new" and not row["needs_reconnect"]
    assert len(await db.load_credentials(None)) == 1


@pytest.mark.asyncio
async def test_renewal_of_another_backends_credential_is_refused(client):
    c, db = client
    await db.save_credential(
        credential_id="codex1", backend="codex", label="c", auth_type="oauth",
        secret_encrypted="", created_at="t", user_id=None,
    )
    res = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "antigravity", "reauth_credential_id": "codex1"},
        headers=HEADERS,
    )
    assert res.status_code == 400
    missing = await c.post(
        "/api/credentials/oauth/start",
        json={"backend": "antigravity", "reauth_credential_id": "nope"},
        headers=HEADERS,
    )
    assert missing.status_code == 404
    assert al.agy_login_manager._sessions == {}


@pytest.mark.asyncio
async def test_the_cancel_route_finds_an_antigravity_login(client, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOGIN_MODE", "hang")
    c, _ = client
    start = await c.post(
        "/api/credentials/oauth/start", json={"backend": "antigravity"}, headers=HEADERS
    )
    login_id = start.json()["login_id"]
    home = al.agy_login_manager.get(login_id).home
    res = await c.post("/api/credentials/oauth/cancel", json={"login_id": login_id}, headers=HEADERS)
    assert res.status_code == 204
    assert al.agy_login_manager.get(login_id).state is al.AgyLoginState.cancelled
    assert not os.path.exists(home)


@pytest.mark.asyncio
async def test_a_login_id_from_no_driver_is_unknown(client):
    c, _ = client
    res = await c.post(
        "/api/credentials/oauth/complete",
        json={"login_id": "nobody", "code": "x", "label": "y"},
        headers=HEADERS,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_backends_describes_how_each_signs_in(client):
    c, _ = client
    res = await c.get("/api/backends", headers=HEADERS)
    body = res.json()
    assert body["registered"][:3] == ["claude-code", "codex", "antigravity"]
    assert body["display"]["antigravity"] == "Antigravity"
    assert body["login"]["antigravity"] == {
        "method": "oauth_redirect", "with": "Google", "keeps": "directory",
    }
    assert body["login"]["codex"] == {
        "method": "device_code", "with": "ChatGPT", "keeps": "directory",
    }
    assert body["login"]["claude-code"] == {
        "method": "oauth_redirect", "with": "Anthropic", "keeps": "secret",
    }
