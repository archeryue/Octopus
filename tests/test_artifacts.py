"""Artifacts (docs/plans/apps-in-the-conversation.md §6).

A named reference to a file a conversation produced or received. What is
pinned here is what the decisions in §11 promise:

  * it is a reference, not a copy — what it shows is the file as it is now,
    and one whose file is gone says so;
  * every upload is one, made with the upload, and the uploads an install
    already had are made once at startup;
  * publishing is explicit (the agent's `octox artifacts publish`, the user's
    button), one per file per session, confined exactly as the file viewer
    confines a path — and confined again on every read;
  * the bytes are served by the viewer's rules, so nothing an agent wrote
    runs as Octopus;
  * one account's artifacts are not another's;
  * an agent reaches them through `/api/v1/artifacts` (octo-cli.md §8) with
    its session's bearer: it publishes into its own live session only, and only
    when its agent has the `artifacts` capability, while reading is open to
    every session — and `octox artifacts` prints what the conversation's card
    reads back.
"""

from __future__ import annotations

import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from server import bundled_apps
from server.agent_manager import AgentManager
from server.applications import application_manager
from server.artifacts import artifact_kind, backfill_uploads
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.octo import cli
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_octo_cli import octo
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00"
    b"\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    """A pre-accounts install that has just started — so it has its bundled
    Artifacts app — with one conversation working in `work/`."""
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path / "attachments"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(application_manager)
    await bundled_apps.sync(db)

    work = tmp_path / "work"
    (work / "out").mkdir(parents=True)
    (work / "out" / "report.md").write_text("# Q3\n\nRevenue is up.")
    (work / "page.html").write_text("<script>alert(1)</script><h1>hi</h1>")
    (work / "chart.png").write_bytes(PNG)
    (work / "data.csv").write_text("region,revenue\nnorth,10\n")
    (tmp_path / "secret.txt").write_text("not the session's")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post(
            "/api/sessions", json={"name": "Q3 review", "working_dir": str(work)}, headers=HEADERS
        )
        assert r.status_code in (200, 201), r.text
        c.sid = r.json()["id"]  # type: ignore[attr-defined]
        c.agent_id = r.json()["agent_id"]  # type: ignore[attr-defined]
        # What the session's agent presents: the bearer every turn carries
        # for `octox` (octo_env.py).
        c.bearer = mint(c.sid, None, None)  # type: ignore[attr-defined]
        c.work = work  # type: ignore[attr-defined]
        c.root = tmp_path  # type: ignore[attr-defined]
        c.db = db  # type: ignore[attr-defined]
        yield c
    application_manager.shutdown()
    await db.close()
    session_manager.sessions.clear()


async def _publish(client, path: str, title: str | None = None, bearer: str | None = None):
    """What `octox artifacts publish` sends, as the session's agent."""
    body: dict = {"path": path}
    if title is not None:
        body["title"] = title
    return await client.post("/api/v1/artifacts", json=body, headers=_as(bearer or client.bearer))


async def _session_of(client, capabilities: list[str] | None = None, name: str = "Elsewhere"):
    """Another live conversation in the same working dir, under an agent with
    these capabilities (all of them by default), and its bearer."""
    agent = await AgentManager(client.db).create_agent(
        name=f"{name} agent", user_id=None, capabilities=capabilities
    )
    session = await session_manager.create_session(agent["id"], name, str(client.work))
    return session, mint(session.id, None, None)


async def _upload(client, name: str, data: bytes, mime: str):
    r = await client.post(
        f"/api/sessions/{client.sid}/attachments",
        files={"file": (name, data, mime)},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    return r.json()


# ------------------------------------------------------------------- kinds


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("report.md", "markdown"),
        ("page.html", "html"),
        ("page.HTM", "html"),
        ("data.csv", "table"),
        ("data.tsv", "table"),
        ("chart.png", "image"),
        ("deck.pdf", "pdf"),
        ("main.py", "code"),
        ("notes.txt", "text"),
        ("archive.zip", "file"),
    ],
)
def test_kind_is_decided_from_the_name(name: str, kind: str):
    assert artifact_kind(name) == kind


# ----------------------------------------------------------------- publish


@pytest.mark.asyncio
async def test_an_agent_publishes_a_file_and_gets_a_card(client):
    r = await _publish(client, "out/report.md", "Q3 revenue")
    assert r.status_code == 201, r.text
    body = r.json()
    a = body["artifact"]
    assert a["title"] == "Q3 revenue"
    assert a["name"] == "report.md"
    assert a["path"] == "out/report.md"
    assert (a["kind"], a["origin"]) == ("markdown", "agent")
    assert a["session_name"] == "Q3 review"
    assert a["agent_id"] == client.agent_id
    assert a["agent_name"]
    assert a["exists"] is True and a["renderable"] is True
    assert a["size"] == len("# Q3\n\nRevenue is up.")

    apps = (await client.get("/api/applications", headers=HEADERS)).json()
    artifacts_app = next(x for x in apps if x["bundled"] == "artifacts")
    assert body["link"] == {
        "app": artifacts_app["id"],
        "target": f"#/a/{a['id']}",
        "title": "Q3 revenue",
        "subtitle": "Artifacts",
    }


@pytest.mark.asyncio
async def test_publishing_again_is_the_same_artifact(client):
    first = (await _publish(client, "out/report.md")).json()["artifact"]
    assert first["title"] == "report.md", "the file's name when no title is given"
    again = (await _publish(client, str(client.work / "out" / "report.md"), "Final")).json()["artifact"]
    assert again["id"] == first["id"]
    assert again["title"] == "Final"
    listed = (await client.get("/api/artifacts", headers=HEADERS)).json()
    assert [x["id"] for x in listed] == [first["id"]]


@pytest.mark.asyncio
async def test_publish_refuses_what_the_viewer_would(client):
    os.symlink(client.root / "secret.txt", client.work / "link.txt")
    cases = {
        "../secret.txt": 422,
        str(client.root / "secret.txt"): 422,
        "link.txt": 422,
        "missing.md": 404,
        "out": 404,
        "~/x": 422,
    }
    for path, code in cases.items():
        r = await _publish(client, path)
        assert r.status_code == code, (path, r.text)
    assert (await client.get("/api/artifacts", headers=HEADERS)).json() == []


@pytest.mark.asyncio
async def test_the_card_has_no_link_once_artifacts_is_archived(client):
    apps = (await client.get("/api/applications", headers=HEADERS)).json()
    artifacts_app = next(x for x in apps if x["bundled"] == "artifacts")
    await client.post(f"/api/applications/{artifacts_app['id']}/archive", headers=HEADERS)
    r = await _publish(client, "out/report.md")
    assert r.status_code == 201
    assert r.json()["link"] is None


@pytest.mark.asyncio
async def test_publishing_needs_a_live_session_of_your_own(client):
    other, other_bearer = await _session_of(client)
    # A session publishes from itself alone: another is simply not there.
    r = await client.post(
        "/api/v1/artifacts", json={"path": "data.csv", "session": other.id}, headers=_as(client.bearer)
    )
    assert r.status_code == 404
    # The operator names the session, and one that does not exist is a 404.
    r = await client.post(
        "/api/v1/artifacts", json={"path": "data.csv", "session": "nope"}, headers=HEADERS
    )
    assert r.status_code == 404
    r = await client.post("/api/v1/artifacts", json={"path": "data.csv"}, headers=HEADERS)
    assert r.status_code == 422, "the operator has no session of its own"
    # Once its session is archived, the bearer is spent.
    await session_manager.archive_session(other.id, replace=False)
    r = await _publish(client, "data.csv", bearer=other_bearer)
    assert r.status_code == 401 and "no longer live" in r.json()["detail"]
    assert (await client.get("/api/artifacts", headers=HEADERS)).json() == []


@pytest.mark.asyncio
async def test_publishing_needs_the_artifacts_capability(client):
    _, bearer = await _session_of(client, capabilities=["bg"], name="Reader")
    r = await _publish(client, "data.csv", bearer=bearer)
    assert r.status_code == 403 and "artifacts:write" in r.json()["detail"]
    # Reading is not a capability: every session reads.
    listed = await client.get("/api/v1/artifacts", headers=_as(bearer))
    assert listed.status_code == 200 and listed.json()["items"] == []


@pytest.mark.asyncio
async def test_the_operator_publishes_into_a_named_session(client):
    r = await client.post(
        "/api/v1/artifacts", json={"path": "data.csv", "session": client.sid}, headers=HEADERS
    )
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["origin"] == "agent"


# ---------------------------------------------------- a reference, not a copy


@pytest.mark.asyncio
async def test_it_shows_the_file_as_it_is_now(client):
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    (client.work / "out" / "report.md").write_text("# Q3, revised\n")
    body = await client.get(f"/api/artifacts/{a['id']}/content", headers=HEADERS)
    assert body.text == "# Q3, revised\n"
    assert (await client.get(f"/api/artifacts/{a['id']}", headers=HEADERS)).json()["size"] == 14

    (client.work / "out" / "report.md").unlink()
    gone = (await client.get(f"/api/artifacts/{a['id']}", headers=HEADERS)).json()
    assert (gone["exists"], gone["size"], gone["renderable"]) == (False, None, False)
    missing = await client.get(f"/api/artifacts/{a['id']}/content", headers=HEADERS)
    assert missing.status_code == 404
    assert "no longer exists" in missing.json()["detail"]


@pytest.mark.asyncio
async def test_a_symlink_swapped_in_later_reads_nothing(client):
    """Confined again on every read (§6.4): publishing a file and then
    replacing it with a link out of the workspace must not open the target."""
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    target = client.work / "out" / "report.md"
    target.unlink()
    os.symlink(client.root / "secret.txt", target)
    r = await client.get(f"/api/artifacts/{a['id']}/content", headers=HEADERS)
    assert r.status_code == 404
    assert "not the session" not in r.text
    assert (await client.get(f"/api/artifacts/{a['id']}", headers=HEADERS)).json()["exists"] is False


@pytest.mark.asyncio
async def test_bytes_are_served_by_the_viewers_rules(client):
    page = (await _publish(client, "page.html")).json()["artifact"]
    assert page["kind"] == "html"
    r = await client.get(f"/api/artifacts/{page['id']}/content", headers=HEADERS)
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"

    chart = (await _publish(client, "chart.png")).json()["artifact"]
    shown = await client.get(f"/api/artifacts/{chart['id']}/content", headers=HEADERS)
    assert shown.headers["content-type"] == "image/png"
    assert shown.headers["content-disposition"].startswith("inline")
    assert shown.content == PNG
    saved = await client.get(f"/api/artifacts/{chart['id']}/content?download=1", headers=HEADERS)
    assert saved.headers["content-disposition"].startswith("attachment")

    # An <img src> carries no header: the query token is admitted, as for an
    # attachment.
    by_query = await client.get(f"/api/artifacts/{chart['id']}/content?token={TOKEN}")
    assert by_query.status_code == 200
    assert (await client.get(f"/api/artifacts/{chart['id']}/content")).status_code == 401


@pytest.mark.asyncio
async def test_removing_it_leaves_the_file(client):
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    r = await client.delete(f"/api/artifacts/{a['id']}", headers=HEADERS)
    assert r.status_code == 204
    assert (client.work / "out" / "report.md").exists()
    assert (await client.get(f"/api/artifacts/{a['id']}", headers=HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_a_deleted_session_takes_its_artifacts(client):
    await _publish(client, "out/report.md")
    await client.db.delete_session(client.sid)
    assert await client.db.list_artifacts(user_id=None) == []


# ------------------------------------------------------------------ uploads


@pytest.mark.asyncio
async def test_every_upload_is_an_artifact(client):
    meta = await _upload(client, "Board deck.pdf", b"%PDF-1.4 x", "application/pdf")
    listed = (await client.get("/api/artifacts", headers=HEADERS)).json()
    assert len(listed) == 1
    a = listed[0]
    assert (a["origin"], a["kind"], a["title"], a["name"], a["path"]) == (
        "upload", "pdf", "Board deck.pdf", "Board deck.pdf", "Board deck.pdf",
    )
    assert a["exists"] and a["size"] == len(b"%PDF-1.4 x")
    body = await client.get(f"/api/artifacts/{a['id']}/content", headers=HEADERS)
    assert body.content == b"%PDF-1.4 x"
    assert meta["id"]


@pytest.mark.asyncio
async def test_uploads_an_install_already_had_are_made_once(client):
    meta = await _upload(client, "photo.png", PNG, "image/png")
    # As an install before this change: the upload is there, its artifact not.
    await client.db.conn.execute("DELETE FROM artifacts")
    await client.db.conn.commit()
    await client.db.append_message(
        client.sid, 1, "user", "text", content="look",
        attachments=[{"id": meta["id"], "filename": "photo.png",
                      "mime_type": "image/png", "size": len(PNG)}],
    )
    await client.db.flush()
    assert await backfill_uploads(client.db) == 1
    assert await backfill_uploads(client.db) == 0
    (a,) = await client.db.list_artifacts(user_id=None)
    assert (a["origin"], a["attachment_id"], a["title"]) == ("upload", meta["id"], "photo.png")
    assert a["agent_id"] == client.agent_id


# ------------------------------------------------------------- save, list


@pytest.mark.asyncio
async def test_the_user_saves_a_file_from_the_viewer(client):
    r = await client.post(
        "/api/artifacts", json={"session_id": client.sid, "path": "data.csv"}, headers=HEADERS
    )
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["origin"] == "user"
    assert r.json()["artifact"]["kind"] == "table"
    assert r.json()["link"]["target"].startswith("#/a/")
    nope = await client.post(
        "/api/artifacts", json={"session_id": "nope", "path": "data.csv"}, headers=HEADERS
    )
    assert nope.status_code == 404


@pytest.mark.asyncio
async def test_the_list_narrows_by_every_filter(client):
    report = (await _publish(client, "out/report.md", "Revenue memo")).json()["artifact"]
    chart = (await _publish(client, "chart.png")).json()["artifact"]
    await _upload(client, "notes_100%.txt", b"x", "text/plain")

    async def ids(**params):
        r = await client.get("/api/artifacts", params=params, headers=HEADERS)
        return [x["id"] for x in r.json()]

    everything = await ids()
    assert len(everything) == 3
    assert everything[1:] == [chart["id"], report["id"]], "newest first"
    assert await ids(kind="image") == [chart["id"]]
    assert len(await ids(origin="upload")) == 1
    assert await ids(q="revenue") == [report["id"]]
    assert await ids(q="REPORT.md") == [report["id"]], "a path matches too"
    assert len(await ids(q="100%")) == 1, "a % in a search is a character, not a wildcard"
    assert len(await ids(q="_")) == 1, "and so is an _"
    assert await ids(q="work") == [], "the directories above the working dir are not searched"
    assert await ids(q="out/") == [report["id"]], "but the path below it is"
    assert len(await ids(session_id=client.sid)) == 3
    assert await ids(session_id="other") == []
    assert len(await ids(agent_id=client.agent_id)) == 3


@pytest.mark.asyncio
async def test_the_agent_lists_this_conversations_or_all(client):
    mine = (await _publish(client, "out/report.md")).json()["artifact"]
    other, other_bearer = await _session_of(client)
    theirs = (await _publish(client, "data.csv", bearer=other_bearer)).json()["artifact"]

    async def ids(bearer, **params):
        r = await client.get("/api/v1/artifacts", params=params, headers=_as(bearer))
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["items"]]

    assert await ids(client.bearer) == [mine["id"]], "its own conversation's, by default"
    assert await ids(other_bearer) == [theirs["id"]]
    assert await ids(client.bearer, everywhere="true") == [theirs["id"], mine["id"]]
    assert await ids(client.bearer, session=other.id) == [theirs["id"]]
    assert await ids(client.bearer, everywhere="true", kind="table") == [theirs["id"]]
    assert await ids(client.bearer, everywhere="true", q="report") == [mine["id"]]
    shown = await client.get(f"/api/v1/artifacts/{theirs['id']}", headers=_as(client.bearer))
    assert shown.status_code == 200 and shown.json()["name"] == "data.csv"
    missing = await client.get("/api/v1/artifacts/nope", headers=_as(client.bearer))
    assert missing.status_code == 404
    # The operator has no conversation of its own, so it lists the account's.
    r = await client.get("/api/v1/artifacts", headers=HEADERS)
    assert len(r.json()["items"]) == 2


@pytest.mark.asyncio
async def test_a_private_agents_artifacts_are_not_listed_to_others(client):
    other, other_bearer = await _session_of(client, name="Private")
    secret = (await _publish(client, "data.csv", bearer=other_bearer)).json()["artifact"]
    await client.db.update_agent(other.agent_id, ledger_shared=False)
    r = await client.get(
        "/api/v1/artifacts", params={"everywhere": "true"}, headers=_as(client.bearer)
    )
    assert r.json()["items"] == []
    r = await client.get(f"/api/v1/artifacts/{secret['id']}", headers=_as(client.bearer))
    assert r.status_code == 404
    r = await client.get(
        "/api/v1/artifacts", params={"session": other.id}, headers=_as(client.bearer)
    )
    assert r.status_code == 404


# ----------------------------------------------------------------- accounts


@pytest.mark.asyncio
async def test_one_accounts_artifacts_are_not_anothers(two_accounts, tmp_path, monkeypatch):  # noqa: F811
    ctx = two_accounts
    c = ctx["client"]
    application_manager.bind(session_mgr=session_manager, db=ctx["db"])
    applications_mod.set_manager(application_manager)
    archer, vera = _as(ctx["archer"]["token"]), _as(ctx["vera"]["token"])
    work = ctx["archer"]["session"].working_dir
    with open(os.path.join(work, "plan.md"), "w") as f:
        f.write("# private")

    archer_sid = ctx["archer"]["session"].id
    archer_bearer = mint(archer_sid, None, ctx["archer"]["user"]["id"])
    vera_bearer = mint(ctx["vera"]["session"].id, None, ctx["vera"]["user"]["id"])
    r = await c.post("/api/v1/artifacts", json={"path": "plan.md"}, headers=_as(archer_bearer))
    assert r.status_code == 201, r.text
    aid = r.json()["artifact"]["id"]
    # Archer's link is to Archer's own Artifacts app.
    archer_apps = (await c.get("/api/applications", headers=archer)).json()
    assert r.json()["link"]["app"] in {a["id"] for a in archer_apps}

    assert (await c.get("/api/artifacts", headers=vera)).json() == []
    for method, url in (
        ("GET", f"/api/artifacts/{aid}"),
        ("GET", f"/api/artifacts/{aid}/content"),
        ("DELETE", f"/api/artifacts/{aid}"),
    ):
        assert (await c.request(method, url, headers=vera)).status_code == 404, url
    # Nor through /api/v1, as Vera or as Vera's agent.
    for bearer in (vera, _as(vera_bearer)):
        assert (await c.get(f"/api/v1/artifacts/{aid}", headers=bearer)).status_code == 404
        listed = await c.get("/api/v1/artifacts", params={"everywhere": "true"}, headers=bearer)
        assert listed.json()["items"] == []
        assert (
            await c.get("/api/v1/artifacts", params={"session": archer_sid}, headers=bearer)
        ).status_code == 404
        # Not by publishing into Archer's session…
        assert (
            await c.post(
                "/api/v1/artifacts", json={"path": "plan.md", "session": archer_sid}, headers=bearer
            )
        ).status_code == 404
    # …nor by saving from it.
    assert (
        await c.post(
            "/api/artifacts",
            json={"session_id": archer_sid, "path": "plan.md"},
            headers=vera,
        )
    ).status_code == 404
    assert len((await c.get("/api/artifacts", headers=archer)).json()) == 1
    application_manager.shutdown()


# ------------------------------------------------------------- `octox artifacts`


async def _octo(client, capsys, *argv: str, bearer: str | None = None):
    return await octo({"c": client}, capsys, *argv, token=bearer or client.bearer)


@pytest.mark.asyncio
async def test_octo_publish_prints_what_the_card_reads(client, capsys, monkeypatch):
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    code, out, _ = await _octo(client, capsys, "artifacts", "publish", "out/report.md", "--title", "Q3")
    assert code == cli.EXIT_OK
    assert isinstance(out, dict)
    a = out["artifact"]
    assert (a["title"], a["path"], a["origin"], a["version"]) == ("Q3", "out/report.md", "agent", 1)
    assert out["link"]["target"] == f"#/a/{a['id']}"
    assert "card" in out["note"] and "version 1" in out["note"]
    (client.work / "out" / "report.md").write_text("# Q3\n\nRevised.")
    code, again, _ = await _octo(client, capsys, "artifacts", "publish", "out/report.md")
    assert code == cli.EXIT_OK and again["artifact"]["id"] == a["id"]
    assert "version 2" in again["note"]


@pytest.mark.asyncio
async def test_octo_publish_without_a_card_says_why(client, capsys):
    apps = (await client.get("/api/applications", headers=HEADERS)).json()
    artifacts_app = next(x for x in apps if x["bundled"] == "artifacts")
    await client.post(f"/api/applications/{artifacts_app['id']}/archive", headers=HEADERS)
    code, out, _ = await _octo(client, capsys, "artifacts", "publish", "data.csv")
    assert code == cli.EXIT_OK
    assert out["link"] is None and "archived" in out["note"]


@pytest.mark.asyncio
async def test_octo_publish_relays_a_refusal_in_the_routes_words(client, capsys):
    code, _, err = await _octo(client, capsys, "artifacts", "publish", "../secret.txt")
    assert code == cli.EXIT_USAGE
    error = json.loads(err)["error"]
    assert error["status"] == 422 and "working directory" in error["message"]
    code, _, err = await _octo(client, capsys, "artifacts", "publish", "missing.md")
    assert code == cli.EXIT_NOT_FOUND
    _, bearer = await _session_of(client, capabilities=[], name="Reader")
    code, _, err = await _octo(client, capsys, "artifacts", "publish", "data.csv", bearer=bearer)
    assert code == cli.EXIT_FORBIDDEN and "artifacts:write" in err


@pytest.mark.asyncio
async def test_octo_lists_and_shows(client, capsys):
    mine = (await _publish(client, "out/report.md", "Memo")).json()["artifact"]
    _, other_bearer = await _session_of(client)
    theirs = (await _publish(client, "chart.png", bearer=other_bearer)).json()["artifact"]

    code, out, _ = await _octo(client, capsys, "artifacts", "list")
    assert code == cli.EXIT_OK and [x["id"] for x in out["items"]] == [mine["id"]]
    code, out, _ = await _octo(client, capsys, "artifacts", "list", "--everywhere")
    assert [x["id"] for x in out["items"]] == [theirs["id"], mine["id"]]
    code, out, _ = await _octo(client, capsys, "artifacts", "list", "--everywhere", "--kind", "image")
    assert [x["id"] for x in out["items"]] == [theirs["id"]]
    code, out, _ = await _octo(client, capsys, "artifacts", "show", mine["id"])
    assert code == cli.EXIT_OK and out["title"] == "Memo" and out["exists"] is True
    code, _, _ = await _octo(client, capsys, "artifacts", "show", "nope")
    assert code == cli.EXIT_NOT_FOUND


@pytest.mark.asyncio
async def test_octo_from_a_session_that_has_ended(client, capsys):
    other, bearer = await _session_of(client)
    await session_manager.archive_session(other.id, replace=False)
    code, _, err = await _octo(client, capsys, "artifacts", "list", bearer=bearer)
    assert code == cli.EXIT_FORBIDDEN and "no longer live" in err


# ------------------------------------------------------------- the bundle


def test_the_artifacts_app_ships_and_declares_its_pages():
    shipped = bundled_apps.shipped("artifacts")
    assert shipped is not None and shipped.pinned
    root = bundled_apps.bundled_dir("artifacts")
    for name in ("index.html", "app.js", "app.css", "markdown.js", "csv.js", "diff.js", "pdfview.js", "icon.svg"):
        assert os.path.isfile(os.path.join(root, name)), name
    manifest = json.loads(open(os.path.join(root, "octopus.json")).read())
    assert manifest["navigate"] == "hash"
    assert [x["target"] for x in manifest["links"]] == [
        "#/a/{id}",
        "#/a/{id}/v/{n}",
        "#/session/{session_id}",
    ]
