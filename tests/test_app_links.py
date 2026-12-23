"""Links into Applications (docs/plans/apps-in-the-conversation.md §4, §9).

  * `normalize_target` — what a link may point at: a page inside the app,
    never another site, an absolute path, a climb out of the directory, or the
    app's own server prefixes.
  * `octopus.json` — read leniently, live, through the runtime.
  * The routes: the manifest the panel asks for, and `/api/v1/apps` behind
    `octox apps list` / `open` (octo-cli.md §8), including that one account's
    agent can neither see nor link another account's apps, and that linking is
    the `apps` capability while listing is a read every session has.
  * `octox apps list` / `open` themselves, run against the app: the JSON a
    card is drawn from, the pages in words, and a refusal in the route's words.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.app_manifest import (
    MAX_MANIFEST_BYTES,
    InvalidTarget,
    normalize_target,
    parse_manifest,
    read_manifest,
)
from server.applications import application_manager as singleton_application_manager
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.octo import cli
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def run_octo(client: AsyncClient, token: str, *argv: str) -> tuple[int, object, str]:
    """`octox` as an agent runs it, with each request carried through `client`
    into the app on this test's loop: (exit code, stdout parsed as JSON when it
    is, stderr)."""
    loop = asyncio.get_running_loop()

    def transport(method, url, headers, body, timeout=None):
        fut = asyncio.run_coroutine_threadsafe(
            client.request(method, url.removeprefix("http://test"), headers=headers, content=body),
            loop,
        )
        resp = fut.result(timeout=30)
        return resp.status_code, resp.content

    saved = {k: os.environ.get(k) for k in ("OCTO_API_BASE", "OCTO_TOKEN")}
    os.environ.update({"OCTO_API_BASE": "http://test", "OCTO_TOKEN": token})
    try:
        code = await asyncio.to_thread(cli.main, list(argv), transport)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return code, *_captured()


_CAPTURE: list = []


def _captured() -> tuple[object, str]:
    out, err = _CAPTURE[-1].readouterr()
    out = out.strip()
    try:
        return (json.loads(out) if out else None), err
    except ValueError:
        return out, err


@pytest.fixture(autouse=True)
def _octo_capture(capsys, monkeypatch, tmp_path):
    """`run_octo` reads what `octox` printed through this test's capsys; and
    no ambient OCTO_* or `octox login` config decides what a run sees."""
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "octo-config"))
    _CAPTURE.append(capsys)
    yield
    _CAPTURE.pop()


# --------------------------------------------------------------- targets


@pytest.mark.parametrize(
    "target",
    ["", "#/note/inbox%2Ftoday.md", "?q=octopus", "notes/a.html#top", "page.html?x=http://y"],
)
def test_a_page_inside_the_app_is_a_target(target):
    assert normalize_target(target) == target


def test_surrounding_space_is_not_part_of_a_target():
    assert normalize_target("  #/a  ") == "#/a"


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/",
        "//evil.example/x",
        "/api/sessions",
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<b>x</b>",
        "mailto:a@b.c",
        "http:relative-looking",
        "../other-app/index.html",
        "a/../../x",
        "%2e%2e/other-app/",
        "api/state",
        "agent/chat",
        "api",
        "a\\b",
        "a\nb",
    ],
)
def test_anything_else_is_refused_saying_why(target):
    with pytest.raises(InvalidTarget) as e:
        normalize_target(target)
    assert str(e.value)


# -------------------------------------------------------------- manifest


def test_a_manifest_keeps_its_good_links_and_drops_the_bad():
    m = parse_manifest(
        {
            "links": [
                {"target": "#/note/{path}", "describe": "A note"},
                {"target": "https://elsewhere/"},
                {"nope": 1},
                "#/bare-string",
                {"target": "#/search/{query}", "describe": 7},
            ],
            "navigate": "hash",
        }
    )
    assert [(link.target, link.describe) for link in m.links] == [
        ("#/note/{path}", "A note"),
        ("#/search/{query}", ""),
    ]
    assert m.navigate == "hash"


@pytest.mark.parametrize("raw", [[], "x", None, {"navigate": "teleport"}])
def test_a_manifest_that_is_not_one_is_the_empty_one(raw):
    m = parse_manifest(raw)
    assert (m.links, m.navigate) == ([], None)


@pytest.mark.asyncio
async def test_read_manifest_from_the_app_dir(tmp_path):
    (tmp_path / "octopus.json").write_text(
        json.dumps({"links": [{"target": "#/a/{id}"}], "navigate": "message"})
    )
    m = await read_manifest(None, str(tmp_path))
    assert [link.target for link in m.links] == ["#/a/{id}"]
    assert m.navigate == "message"


@pytest.mark.asyncio
async def test_a_missing_broken_or_oversized_manifest_is_empty(tmp_path):
    assert (await read_manifest(None, str(tmp_path))).links == []
    (tmp_path / "octopus.json").write_text("{not json")
    assert (await read_manifest(None, str(tmp_path))).links == []
    (tmp_path / "octopus.json").write_text(
        json.dumps({"links": [{"target": "#/x"}], "pad": "x" * MAX_MANIFEST_BYTES})
    )
    assert (await read_manifest(None, str(tmp_path))).links == []


@pytest.mark.asyncio
async def test_a_manifest_symlinked_out_of_the_app_is_not_read(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"links": [{"target": "#/leak"}]}))
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    os.symlink(outside, app_dir / "octopus.json")
    assert (await read_manifest(None, str(app_dir))).links == []


# ---------------------------------------------------------------- routes


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        agents = (await c.get("/api/agents", headers=HEADERS)).json()
        c.agent_id = agents[0]["id"]  # type: ignore[attr-defined]
        r = await c.post(
            "/api/sessions", json={"name": "talk", "working_dir": "/tmp"}, headers=HEADERS
        )
        assert r.status_code in (200, 201), r.text
        c.sid = r.json()["id"]  # type: ignore[attr-defined]
        # The session's own bearer, as `octox` inside its turns carries it.
        c.bearer = mint(c.sid, None, None)  # type: ignore[attr-defined]
        c.session = _as(c.bearer)  # type: ignore[attr-defined]
        yield c
    singleton_application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


async def _create(c, name: str, manifest: dict | None = None) -> dict:
    r = await c.post(
        "/api/applications",
        json={"name": name, "description": f"{name}, for notes", "agent_id": c.agent_id},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    row = r.json()
    if manifest is not None:
        with open(os.path.join(row["app_dir"], "octopus.json"), "w") as f:
            json.dump(manifest, f)
    return row


SAPPHIRE = {"links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}], "navigate": "hash"}


@pytest.mark.asyncio
async def test_the_panel_reads_an_apps_manifest(client):
    row = await _create(client, "Sapphire", SAPPHIRE)
    r = await client.get(f"/api/applications/{row['id']}/manifest", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {
        "links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}],
        "navigate": "hash",
        "tools": [],
    }
    plain = await _create(client, "Plain")
    assert (await client.get(f"/api/applications/{plain['id']}/manifest", headers=HEADERS)).json() == {
        "links": [],
        "navigate": None,
        "tools": [],
    }
    assert (await client.get("/api/applications/nope/manifest", headers=HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_an_agent_lists_the_live_apps_with_their_pages(client):
    sapphire = await _create(client, "Sapphire", SAPPHIRE)
    plain = await _create(client, "Plain")
    gone = await _create(client, "Gone")
    await client.post(f"/api/applications/{gone['id']}/archive", headers=HEADERS)

    r = await client.get("/api/v1/apps", headers=client.session)
    assert r.status_code == 200
    by_name = {a["name"]: a for a in r.json()}
    assert set(by_name) == {"Sapphire", "Plain"}
    assert by_name["Sapphire"]["id"] == sapphire["id"]
    assert by_name["Sapphire"]["links"] == SAPPHIRE["links"]
    assert by_name["Sapphire"]["description"] == "Sapphire, for notes"
    assert by_name["Plain"]["links"] == []
    assert by_name["Plain"]["status"] == plain["status"]


@pytest.mark.asyncio
async def test_open_answers_a_validated_link(client):
    row = await _create(client, "Sapphire", SAPPHIRE)

    by_id = await client.post(f"/api/v1/apps/{row['id']}/open", headers=client.session)
    assert by_id.status_code == 200, by_id.text
    assert by_id.json()["link"] == {"app": row["id"], "target": "", "title": "Sapphire", "subtitle": None}
    assert "card" in by_id.json()["note"]

    by_name = await client.post(
        "/api/v1/apps/%20sapphire%20/open",
        json={"target": " #/note/inbox%2Ftoday.md ", "title": "Today"},
        headers=client.session,
    )
    assert by_name.json()["link"] == {
        "app": row["id"],
        "target": "#/note/inbox%2Ftoday.md",
        "title": "Today",
        "subtitle": "Sapphire",
    }


@pytest.mark.asyncio
async def test_open_refuses_what_it_cannot_link_and_says_what_exists(client):
    await _create(client, "Sapphire")
    gone = await _create(client, "Gone")
    await client.post(f"/api/applications/{gone['id']}/archive", headers=HEADERS)

    missing = await client.post("/api/v1/apps/Notion/open", headers=client.session)
    assert missing.status_code == 404
    assert "'Sapphire'" in missing.json()["detail"]
    assert "Gone" not in missing.json()["detail"]
    archived = await client.post(f"/api/v1/apps/{gone['id']}/open", headers=client.session)
    assert archived.status_code == 404

    bad = await client.post(
        "/api/v1/apps/Sapphire/open", json={"target": "https://x/"}, headers=client.session
    )
    assert bad.status_code == 422
    assert "relative to the app" in bad.json()["detail"]


@pytest.mark.asyncio
async def test_listing_is_a_read_and_linking_is_the_apps_capability(client):
    """Every session may see the apps; only an agent with `apps` may put a
    link card in front of the person (octo-cli.md §8.2). An ended session's
    bearer opens nothing."""
    await _create(client, "Sapphire", SAPPHIRE)
    await client.patch(f"/api/agents/{client.agent_id}", json={"capabilities": ["bg"]}, headers=HEADERS)
    assert (await client.get("/api/v1/apps", headers=client.session)).status_code == 200
    assert (await client.get("/api/v1/apps/Sapphire/tools", headers=client.session)).status_code == 200
    refused = await client.post("/api/v1/apps/Sapphire/open", headers=client.session)
    assert refused.status_code == 403 and "apps:write" in refused.json()["detail"]

    await client.patch(f"/api/agents/{client.agent_id}", json={"capabilities": ["apps"]}, headers=HEADERS)
    assert (await client.post("/api/v1/apps/Sapphire/open", headers=client.session)).status_code == 200

    await client.post(f"/api/sessions/{client.sid}/archive", headers=HEADERS)
    assert (await client.get("/api/v1/apps", headers=client.session)).status_code == 401


@pytest.mark.asyncio
async def test_an_agent_cannot_see_or_link_another_accounts_apps(two_accounts, tmp_path, monkeypatch):  # noqa: F811
    ctx = two_accounts
    c, db = ctx["client"], ctx["db"]
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)

    async def fake_start_message(session_id, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)
    archers = await singleton_application_manager.create_application(
        name="Archer's notes",
        description="private",
        agent_id=ctx["archer"]["agent"]["id"],
        user_id=ctx["archer"]["user"]["id"],
    )
    vera_session = _as(mint(ctx["vera"]["session"].id, None, ctx["vera"]["user"]["id"]))
    vera_person = _as(ctx["vera"]["token"])
    try:
        for who in (vera_session, vera_person):
            listed = await c.get("/api/v1/apps", headers=who)
            assert listed.status_code == 200
            # Only her own: the apps that ship with Octopus, none of Archer's.
            assert sorted(a["name"] for a in listed.json()) == ["AgentBoard", "Artifacts", "Usage"]
            opened = await c.post(f"/api/v1/apps/{archers['id']}/open", headers=who)
            assert opened.status_code == 404
            assert "Archer" not in opened.json()["detail"]
            by_name = await c.post("/api/v1/apps/Archer's notes/open", headers=who)
            assert by_name.status_code == 404
            tools = await c.get(f"/api/v1/apps/{archers['id']}/tools", headers=who)
            assert tools.status_code == 404
        # Nor through the panel's manifest route.
        assert (
            await c.get(f"/api/applications/{archers['id']}/manifest", headers=vera_person)
        ).status_code == 404
    finally:
        singleton_application_manager.shutdown()


# ------------------------------------------------------------ `octox apps`


@pytest.mark.asyncio
async def test_octo_apps_list_describes_each_app_and_its_pages(client):
    sapphire = await _create(client, "Sapphire", SAPPHIRE)
    await _create(client, "Plain")

    code, apps, _ = await run_octo(client, client.bearer, "apps", "list")
    assert code == cli.EXIT_OK
    assert {a["name"] for a in apps} >= {"Sapphire", "Plain"}

    code, text, _ = await run_octo(client, client.bearer, "--human", "apps", "list")
    assert code == cli.EXIT_OK
    assert (
        f"Sapphire [{sapphire['id']}] — {sapphire['status']}\n"
        "  Sapphire, for notes\n"
        "  page: #/note/{path} — A note, by vault path"
    ) in text


@pytest.mark.asyncio
async def test_octo_apps_list_with_no_apps_says_so(client):
    code, text, _ = await run_octo(client, client.bearer, "--human", "apps", "list")
    assert code == cli.EXIT_OK
    assert text == "(no apps)"


@pytest.mark.asyncio
async def test_octo_apps_open_prints_the_link_the_card_reads(client):
    row = await _create(client, "Sapphire", SAPPHIRE)
    code, out, _ = await run_octo(
        client, client.bearer, "apps", "open", "Sapphire", "#/note/x", "--title", "X"
    )
    assert code == cli.EXIT_OK
    assert out["link"] == {"app": row["id"], "target": "#/note/x", "title": "X", "subtitle": "Sapphire"}
    assert out["note"]


@pytest.mark.asyncio
async def test_octo_apps_open_relays_a_refusal_in_the_routes_words(client):
    await _create(client, "Sapphire")
    code, out, err = await run_octo(client, client.bearer, "apps", "open", "Sapphire", "https://x")
    assert code == cli.EXIT_USAGE and out is None
    error = json.loads(err)["error"]
    assert error["status"] == 422 and "relative to the app" in error["message"]

    code, _, err = await run_octo(client, client.bearer, "apps", "open", "Notion")
    assert code == cli.EXIT_NOT_FOUND
    assert "'Sapphire'" in json.loads(err)["error"]["message"]


def test_octo_apps_open_needs_an_app(capsys):
    with pytest.raises(SystemExit) as usage:
        cli.main(["apps", "open"])
    assert usage.value.code == cli.EXIT_USAGE


@pytest.mark.asyncio
async def test_without_a_bearer_nothing_is_called(client):
    code, _, err = await run_octo(client, "", "apps", "list")
    assert code in (cli.EXIT_USAGE, cli.EXIT_FORBIDDEN)
    assert err
