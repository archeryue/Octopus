"""Bundled Applications (docs/plans/apps-in-the-conversation.md §7).

An application that ships with Octopus: one row per account, served from the
install, never built, never deleted while it ships, and changed only by
forking it into an app of the account's own.

Each test ships its own pair of apps from a temporary `apps/` directory, so
what is pinned is the machinery, not whichever apps this version happens to
bundle.
"""

from __future__ import annotations

import os
import stat

import pytest
from httpx import ASGITransport, AsyncClient

from server import bundled_apps, crypto
from server.agent_manager import AgentManager
from server.applications import app_data_dir, application_manager
from server.bootstrap import bootstrap_first_account
from server.bundled_apps import BundledApp
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from server.users import UserManager
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

GALLERY = BundledApp(slug="gallery", name="Gallery", description="Every picture", pinned=True)
LEDGER = BundledApp(slug="ledger", name="Ledger", description="Every number")


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    """Two bundled apps in an install directory of this test's own: Gallery
    (pinned, with a manifest, an icon and an executable script) and Ledger."""
    root = tmp_path / "install-apps"
    gallery = root / "gallery"
    (gallery / "assets").mkdir(parents=True)
    (gallery / "index.html").write_text("<!doctype html><title>Gallery</title>")
    (gallery / "assets" / "app.js").write_text("console.log('gallery')")
    (gallery / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (gallery / "octopus.json").write_text(
        '{"links": [{"target": "#/p/{id}", "describe": "one picture"}], "navigate": "hash"}'
    )
    tool = gallery / "tool.sh"
    tool.write_text("#!/bin/sh\necho hi\n")
    tool.chmod(0o755)
    (root / "ledger").mkdir()
    (root / "ledger" / "index.html").write_text("<!doctype html><title>Ledger</title>")
    (tmp_path / "secret.txt").write_text("not the app's")
    os.symlink(tmp_path / "secret.txt", gallery / "escape.txt")

    monkeypatch.setattr(bundled_apps, "INSTALL_APPS_DIR", str(root))
    monkeypatch.setattr(bundled_apps, "BUNDLED_APPS", (GALLERY, LEDGER))
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    return root


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


@pytest.fixture
async def client(shipped, monkeypatch):
    """The real app on a pre-accounts install that has just started: `sync`
    has run, as the lifespan runs it."""
    d = Database(":memory:")
    await d.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(d)
    agents_mod.set_manager(AgentManager(d))
    application_manager.bind(session_mgr=session_manager, db=d)
    applications_mod.set_manager(application_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    await bundled_apps.sync(d)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        c.db = d  # type: ignore[attr-defined]
        yield c
    application_manager.shutdown()
    await d.close()


async def _bundled(client, slug: str = "gallery") -> dict:
    rows = (await client.get("/api/applications", headers=HEADERS)).json()
    return next(r for r in rows if r["bundled"] == slug)


# ------------------------------------------------------------ install + sync


@pytest.mark.asyncio
async def test_the_install_gets_one_row_per_bundled_app(shipped, db):
    made = await bundled_apps.install_for(db, None)
    assert [r["bundled"] for r in made] == ["gallery", "ledger"]
    gallery, ledger = made
    assert gallery["name"] == "Gallery"
    assert gallery["description"] == "Every picture"
    assert gallery["status"] == "ready"
    assert gallery["app_dir"] == str(shipped / "gallery")
    assert gallery["session_id"] is None and gallery["agent_id"] is None
    assert gallery["last_built_at"], "an upgrade has to be able to reload an open frame"
    assert gallery["pinned"] is True
    assert ledger["pinned"] is False, "only what is meant to be there starts in the sidebar"

    assert await bundled_apps.install_for(db, None) == []
    rows = await db.load_applications(include_archived=True, user_id=None)
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_an_app_the_user_archived_stays_archived(shipped, db):
    gallery, _ = await bundled_apps.install_for(db, None)
    await db.update_application(gallery["id"], archived=1)
    assert await bundled_apps.install_for(db, None) == []
    await bundled_apps.sync(db)
    row = await db.get_application(gallery["id"], user_id=None)
    assert row is not None and row["archived"] is True


@pytest.mark.asyncio
async def test_a_users_own_app_keeps_its_name(shipped, db):
    """Somebody who built an app called Gallery keeps it as it is; the bundled
    one takes a name nobody is using."""
    await db.save_application(
        app_id="mine", name="Gallery", app_dir="/x", created_at="t", updated_at="t",
        user_id=None,
    )
    made = await bundled_apps.install_for(db, None)
    assert made[0]["name"] == "Gallery (Octopus)"
    mine = await db.get_application("mine", user_id=None)
    assert mine is not None and mine["name"] == "Gallery"


@pytest.mark.asyncio
async def test_sync_follows_what_the_install_ships(shipped, db, monkeypatch):
    gallery, ledger = await bundled_apps.install_for(db, None)
    await db.update_application(gallery["id"], name="My pictures", icon="🖼")

    # The next release changes Gallery's description, loses Ledger's entry
    # page and stops shipping something an older one did.
    await db.save_application(
        app_id="old", name="Old", app_dir="/gone", created_at="t", updated_at="t",
        user_id=None, bundled="retired",
    )
    (shipped / "ledger" / "index.html").unlink()
    monkeypatch.setattr(
        bundled_apps,
        "BUNDLED_APPS",
        (BundledApp("gallery", "Gallery", "Every picture, sorted", pinned=True), LEDGER),
    )
    summary = await bundled_apps.sync(db)
    assert summary == {"installed": 0, "refreshed": 2, "archived": 1}

    g = await db.get_application(gallery["id"], user_id=None)
    assert g is not None
    assert g["description"] == "Every picture, sorted"
    assert (g["name"], g["icon"]) == ("My pictures", "🖼"), "the user's own choices stay"
    led = await db.get_application(ledger["id"], user_id=None)
    assert led is not None and led["status"] == "failed"
    assert "apps/ledger/index.html" in led["error"]
    old = await db.get_application("old", user_id=None)
    assert old is not None and old["archived"] is True

    assert await bundled_apps.sync(db) == {"installed": 0, "refreshed": 0, "archived": 0}


@pytest.mark.asyncio
async def test_every_account_gets_its_own(shipped, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    crypto._MASTER_CACHE.clear()
    users = UserManager(db)
    archer = await users.create_user(username="archer", password="password1")
    vera = await users.create_user(username="vera", password="password2")
    for who in (archer, vera):
        rows = await db.load_applications(user_id=who["id"])
        assert sorted(r["bundled"] for r in rows) == ["gallery", "ledger"]
    # A later start installs nothing twice, and nothing for "nobody".
    assert (await bundled_apps.sync(db))["installed"] == 0
    assert "applications" not in await db.count_orphan_rows()


@pytest.mark.asyncio
async def test_an_operators_app_is_the_operators_alone(shipped, db, tmp_path, monkeypatch):
    """Monitor ships for whoever operates the install (an admin, or the operator
    before accounts) and no one else: its data answers an admin only."""
    (shipped / "board").mkdir()
    (shipped / "board" / "index.html").write_text("<!doctype html><title>Board</title>")
    board = bundled_apps.BundledApp(slug="board", name="Board", description="Ops", admin_only=True)
    monkeypatch.setattr(bundled_apps, "BUNDLED_APPS", (GALLERY, board))
    # Before accounts, the install is the operator.
    await bundled_apps.sync(db)
    assert sorted(r["bundled"] for r in await db.load_applications(user_id=None)) == ["board", "gallery"]

    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    crypto._MASTER_CACHE.clear()
    users = UserManager(db)
    admin = await users.create_user(username="archer", password="password1", is_admin=True)
    vera = await users.create_user(username="vera", password="password2")
    assert sorted(r["bundled"] for r in await db.load_applications(user_id=admin["id"])) == ["board", "gallery"]
    assert [r["bundled"] for r in await db.load_applications(user_id=vera["id"])] == ["gallery"]
    # One that reached an account that does not operate the install is put away.
    await db.save_application(
        app_id="stray1", name="Board", description="", app_dir=bundled_apps.bundled_dir("board"),
        entrypoint="index.html", status="ready", created_at="t", updated_at="t",
        user_id=vera["id"], bundled="board", pinned=True, last_built_at=None,
    )
    assert (await bundled_apps.sync(db))["archived"] == 1
    assert (await db.get_application("stray1", user_id=vera["id"]))["archived"]
    # The admin's stays.
    assert not any(r["archived"] for r in await db.load_applications(user_id=admin["id"]))


def test_monitor_ships_for_the_operator_pinned():
    """Monitor moved from Manage to an application (Archer, 2026-12-13)."""
    monitor = bundled_apps.shipped("monitor")
    assert monitor is not None and monitor.admin_only and monitor.pinned
    assert os.path.isfile(os.path.join(bundled_apps.INSTALL_APPS_DIR, "monitor", "index.html"))


@pytest.mark.asyncio
async def test_the_first_account_takes_over_the_installs_rows(shipped, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    crypto._MASTER_CACHE.clear()
    d = Database(":memory:")
    await d.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(d)
    try:
        await bundled_apps.sync(d)
        before = await d.load_applications(include_archived=True, user_id=None)
        await d.update_application(before[0]["id"], name="Pictures")

        summary = await bootstrap_first_account(d, username="archer", password="password1")
        rows = await d.load_applications(include_archived=True, user_id=summary["user_id"])
        assert sorted(r["id"] for r in rows) == sorted(r["id"] for r in before)
        assert "Pictures" in {r["name"] for r in rows}
        assert summary["bundled_apps_installed"] == 0
    finally:
        await d.close()
        session_manager.sessions.clear()


# ------------------------------------------------------------------- serving


@pytest.mark.asyncio
async def test_it_is_served_from_the_install(client, shipped):
    gallery = await _bundled(client)
    assert gallery["backend"]["state"] == "absent"
    assert gallery["icon_src"] is None  # nothing discovered until a start looks

    page = await client.get(f"/apps/{gallery['id']}/", headers=HEADERS)
    assert page.status_code == 200
    assert "<title>Gallery</title>" in page.text
    assert page.headers["cache-control"] == "no-store"
    js = await client.get(f"/apps/{gallery['id']}/assets/app.js", headers=HEADERS)
    assert js.text == "console.log('gallery')"

    for probe in ("../ledger/index.html", "escape.txt", "%2e%2e/ledger/index.html"):
        r = await client.get(f"/apps/{gallery['id']}/{probe}", headers=HEADERS)
        assert r.status_code == 404, probe

    api = await client.get(f"/apps/{gallery['id']}/api/anything", headers=HEADERS)
    assert api.status_code == 404
    assert "ships with Octopus" in api.json()["detail"]


@pytest.mark.asyncio
async def test_its_manifest_and_icon_are_read_from_the_install(client):
    gallery = await _bundled(client)
    manifest = await client.get(f"/api/applications/{gallery['id']}/manifest", headers=HEADERS)
    assert manifest.json()["navigate"] == "hash"
    assert manifest.json()["links"][0]["target"] == "#/p/{id}"

    assert await application_manager.refresh_icons() == 1
    assert (await _bundled(client))["icon_src"] == "icon.svg"


@pytest.mark.asyncio
async def test_an_agent_sees_its_pages(client, shipped):
    agent = (await client.get("/api/agents", headers=HEADERS)).json()[0]
    session = await session_manager.create_session(agent["id"], "chat", str(shipped.parent))
    # What `octox apps list` shows from inside that session's turn.
    bearer = _as(mint(session.id, None, None))
    listed = (await client.get("/api/v1/apps", headers=bearer)).json()
    gallery = next(a for a in listed if a["name"] == "Gallery")
    assert gallery["links"] == [{"target": "#/p/{id}", "describe": "one picture"}]
    # And links to one of them, which is read from the install, like the rest.
    opened = await client.post(
        "/api/v1/apps/Gallery/open", json={"target": "#/p/7"}, headers=bearer
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["link"]["app"] == gallery["id"]


def test_its_conversations_have_a_directory_of_the_accounts(shipped):
    row = {"bundled": "gallery", "user_id": None, "app_dir": "/opt/octopus/apps/gallery"}
    assert app_data_dir(row).startswith(str(settings.applications_dir))
    assert app_data_dir(row).endswith("/.bundled/gallery.data")
    assert app_data_dir({"bundled": None, "user_id": None, "app_dir": "/a/b"}) == "/a/b.data"


# -------------------------------------------------------- what it refuses


@pytest.mark.asyncio
async def test_it_is_not_built_and_not_deleted(client, shipped):
    gallery = await _bundled(client)
    gid = gallery["id"]

    build = await client.post(f"/api/applications/{gid}/build", json={"prompt": "x"}, headers=HEADERS)
    assert build.status_code == 409
    assert "fork it" in build.json()["detail"]

    shipped_field = await client.patch(
        f"/api/applications/{gid}", json={"description": "mine now"}, headers=HEADERS
    )
    assert shipped_field.status_code == 409
    renamed = await client.patch(
        f"/api/applications/{gid}", json={"name": "Pictures", "icon": "🖼"}, headers=HEADERS
    )
    assert renamed.status_code == 200
    assert (renamed.json()["name"], renamed.json()["icon"]) == ("Pictures", "🖼")

    delete = await client.delete(f"/api/applications/{gid}", headers=HEADERS)
    assert delete.status_code == 409
    assert "archive it" in delete.json()["detail"]

    assert (await client.post(f"/api/applications/{gid}/archive", headers=HEADERS)).status_code == 200
    assert (await client.post(f"/api/applications/{gid}/unarchive", headers=HEADERS)).status_code == 200
    assert (shipped / "gallery" / "index.html").exists()


@pytest.mark.asyncio
async def test_one_that_no_longer_ships_can_go_but_not_come_back(client, shipped, monkeypatch):
    gallery = await _bundled(client)
    monkeypatch.setattr(bundled_apps, "BUNDLED_APPS", (LEDGER,))
    await bundled_apps.sync(client.db)  # type: ignore[attr-defined]

    back = await client.post(f"/api/applications/{gallery['id']}/unarchive", headers=HEADERS)
    assert back.status_code == 409
    assert "no longer ships" in back.json()["detail"]
    gone = await client.delete(f"/api/applications/{gallery['id']}", headers=HEADERS)
    assert gone.status_code == 204
    assert (shipped / "gallery" / "index.html").exists(), "the install's files are not the account's"


# ---------------------------------------------------------------------- fork


@pytest.mark.asyncio
async def test_fork_copies_it_into_an_app_of_your_own(client, shipped):
    gallery = await _bundled(client)
    agent = (await client.get("/api/agents", headers=HEADERS)).json()[0]

    r = await client.post(
        f"/api/applications/{gallery['id']}/fork",
        json={"name": "My Gallery", "agent_id": agent["id"]},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    fork = r.json()
    assert fork["bundled"] is None
    assert fork["status"] == "ready"
    assert fork["agent_id"] == agent["id"]
    assert fork["description"] == "Every picture"
    assert fork["icon_src"] == "icon.svg"
    assert fork["app_dir"].startswith(str(settings.applications_dir))

    copied = fork["app_dir"]
    assert open(os.path.join(copied, "assets", "app.js")).read() == "console.log('gallery')"
    assert os.stat(os.path.join(copied, "tool.sh")).st_mode & stat.S_IXUSR
    assert not os.path.exists(os.path.join(copied, "escape.txt")), "a link out of the app is not the app"

    # Its own from here: served from its own files, changed by asking.
    (shipped / "gallery" / "index.html").write_text("<title>upgraded</title>")
    page = await client.get(f"/apps/{fork['id']}/", headers=HEADERS)
    assert "<title>Gallery</title>" in page.text
    build = await client.post(
        f"/api/applications/{fork['id']}/build", json={"prompt": "dark mode"}, headers=HEADERS
    )
    assert build.status_code == 200
    assert build.json()["session_id"], "the first change opens a build session"


@pytest.mark.asyncio
async def test_fork_refuses_what_it_should(client):
    gallery = await _bundled(client)
    agent = (await client.get("/api/agents", headers=HEADERS)).json()[0]
    url = f"/api/applications/{gallery['id']}/fork"

    taken = await client.post(url, json={"name": "Ledger", "agent_id": agent["id"]}, headers=HEADERS)
    assert taken.status_code == 409
    nobody = await client.post(url, json={"name": "Mine", "agent_id": "nope"}, headers=HEADERS)
    assert nobody.status_code == 404

    mine = (
        await client.post(url, json={"name": "Mine", "agent_id": agent["id"]}, headers=HEADERS)
    ).json()
    again = await client.post(
        f"/api/applications/{mine['id']}/fork",
        json={"name": "Mine 2", "agent_id": agent["id"]},
        headers=HEADERS,
    )
    assert again.status_code == 400
    assert "ships with Octopus" in again.json()["detail"]


# ----------------------------------------------------------------- accounts


@pytest.mark.asyncio
async def test_one_accounts_row_is_not_anothers(shipped, two_accounts):  # noqa: F811
    ctx = two_accounts
    c, db = ctx["client"], ctx["db"]
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(application_manager)
    try:
        archer, vera = _as(ctx["archer"]["token"]), _as(ctx["vera"]["token"])
        archers = next(
            r for r in (await c.get("/api/applications", headers=archer)).json()
            if r["bundled"] == "gallery"
        )
        veras = next(
            r for r in (await c.get("/api/applications", headers=vera)).json()
            if r["bundled"] == "gallery"
        )
        assert archers["id"] != veras["id"]

        assert (await c.get(f"/apps/{archers['id']}/", headers=vera)).status_code == 404
        assert (
            await c.post(
                f"/api/applications/{archers['id']}/fork",
                json={"name": "Stolen", "agent_id": ctx["vera"]["agent"]["id"]},
                headers=vera,
            )
        ).status_code == 404
        # Nor with Archer's app and Vera's own agent the other way round.
        assert (
            await c.post(
                f"/api/applications/{veras['id']}/fork",
                json={"name": "Mixed", "agent_id": ctx["archer"]["agent"]["id"]},
                headers=vera,
            )
        ).status_code == 404

        archived = await c.post(f"/api/applications/{veras['id']}/archive", headers=vera)
        assert archived.status_code == 200
        still = await c.get(f"/apps/{archers['id']}/", headers=archer)
        assert still.status_code == 200
    finally:
        application_manager.shutdown()
