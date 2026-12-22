"""Skills (docs/plans/skills.md): each skill an Agent's own, managed from that
Agent's config; an Agent's skills on every engine, an Agent writing and
proposing its own, the person's say over all of it, and the move from the
build where skills were an account library."""
# ruff: noqa: F811  (`client` and `two_accounts` are fixtures, used by name)

from __future__ import annotations

import io
import json
import posixpath
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.agent_memory import agent_state_dir
from server.database import Database
from server.harness import RunConfig, get_harness
from server.main import app
from server.mcp_identity import mint
from server.routers import agents as agents_mod
from server.session_manager import session_manager
from server.skills import (
    MAX_FILE_BYTES,
    PLUGIN_NAME,
    SkillError,
    check,
    files_from_zip,
    review,
)
from tests.test_app_links import _octo_capture, run_octo  # noqa: F401  (fixture)
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def md(name: str, description: str = "When asked for the word.", body: str = "The word is TANGERINE-42.") -> bytes:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n".encode()


@pytest.fixture
async def client(tmp_path):
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.db = db  # type: ignore[attr-defined]
        writer = await AgentManager(db).create_agent(
            name="Writer", capabilities=["bg", "skills"], user_id=None
        )
        reader = await AgentManager(db).create_agent(name="Reader", user_id=None)
        c.writer, c.reader = writer, reader  # type: ignore[attr-defined]
        s1 = await session_manager.create_session(agent_id=writer["id"], name="w", working_dir="/tmp")
        s2 = await session_manager.create_session(agent_id=reader["id"], name="r", working_dir="/tmp")
        c.writer_bearer = mint(s1.id, None, None)  # type: ignore[attr-defined]
        c.reader_bearer = mint(s2.id, None, None)  # type: ignore[attr-defined]
        c.writer_session = s1.id  # type: ignore[attr-defined]
        yield c
    await db.close()
    session_manager.sessions.clear()


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- the files


def test_a_skill_is_a_skill_md_with_front_matter_and_files_inside_it():
    parsed, files = check({"scripts/run.sh": b"echo hi", "SKILL.md": md("octopus-word")})
    assert (parsed.name, parsed.description) == ("octopus-word", "When asked for the word.")
    assert list(files) == ["SKILL.md", "scripts/run.sh"]


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({"README.md": b"x"}, "SKILL.md"),
        ({"SKILL.md": b"no front matter"}, "front matter"),
        ({"SKILL.md": b"---\nname: x\n"}, "not closed"),
        ({"SKILL.md": md("Bad Name")}, "lowercase"),
        ({"SKILL.md": md("ok", description="")}, "description"),
        ({"SKILL.md": md("ok"), "../escape.sh": b"x"}, "leaves"),
        ({"SKILL.md": md("ok"), "/etc/passwd": b"x"}, "not a path"),
        ({"SKILL.md": md("ok"), "big.bin": b"x" * (MAX_FILE_BYTES + 1)}, "KB"),
        ({"SKILL.md": b"\xff\xfe---"}, "UTF-8"),
    ],
)
def test_a_skill_that_is_not_one_is_refused_saying_why(files, why):
    with pytest.raises(SkillError) as e:
        check(files)
    assert why in str(e.value)


def test_a_zip_is_the_directory_that_holds_its_skill_md():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word-skill/SKILL.md", md("octopus-word"))
        z.writestr("word-skill/scripts/say.sh", "echo TANGERINE-42")
        z.writestr("__MACOSX/word-skill/._SKILL.md", "junk")
    files = files_from_zip(buf.getvalue())
    assert set(files) == {"SKILL.md", "scripts/say.sh"}
    shown = review(files)
    # What its person reads before it is added: every file, scripts in full.
    script = next(f for f in shown["files"] if f["path"] == "scripts/say.sh")
    assert script["script"] is True and script["text"] == "echo TANGERINE-42"


# ---------------------------------------------------------------- an Agent's skills


def skills_of(agent: dict) -> str:
    return f"/api/agents/{agent['id']}/skills"


def skill_md(name: str, **kw: str) -> dict:
    return {"files": {"SKILL.md": md(name, **kw).decode()}}


@pytest.mark.asyncio
async def test_writing_keeps_versions_and_restoring_is_a_version_too(client):
    c = client
    base = skills_of(c.reader)
    r = await c.post(base, json=skill_md("octopus-word"), headers=HEADERS)
    assert r.status_code == 201, r.text
    skill = r.json()
    assert skill["version"] == 1 and skill["origin"] == "person" and skill["agent_id"] == c.reader["id"]
    r = await c.put(f"{base}/{skill['id']}", json=skill_md("octopus-word", body="The word is PLUM-7."), headers=HEADERS)
    assert r.json()["version"] == 2 and "PLUM-7" in r.json()["skill_md"]
    # Saving the same files again is no new version.
    same = await c.put(f"{base}/{skill['id']}", json=skill_md("octopus-word", body="The word is PLUM-7."), headers=HEADERS)
    assert same.json()["version"] == 2
    old = await c.get(f"{base}/{skill['id']}?version=1", headers=HEADERS)
    assert "TANGERINE-42" in old.json()["skill_md"]
    back = await c.post(f"{base}/{skill['id']}/versions/1/restore", headers=HEADERS)
    body = back.json()
    assert body["version"] == 3 and "TANGERINE-42" in body["skill_md"]
    assert [v["note"] for v in body["versions"]] == ["restored from v1", "written", "written"]


@pytest.mark.asyncio
async def test_a_name_is_one_live_skill_per_agent_and_archiving_frees_it(client):
    c = client
    base = skills_of(c.reader)
    first = (await c.post(base, json=skill_md("dup"), headers=HEADERS)).json()
    again = await c.post(base, json=skill_md("dup"), headers=HEADERS)
    assert again.status_code == 409
    # Another Agent's skill of the same name is its own (Archer, 2026-12-13).
    elsewhere = await c.post(skills_of(c.writer), json=skill_md("dup"), headers=HEADERS)
    assert elsewhere.status_code == 201
    await c.post(f"{base}/{first['id']}/archive", headers=HEADERS)
    listed = (await c.get(base, headers=HEADERS)).json()
    assert listed["skills"] == [] and [s["name"] for s in listed["archived"]] == ["dup"]
    second = await c.post(base, json=skill_md("dup"), headers=HEADERS)
    assert second.status_code == 201
    # Restoring the first while the second is live would make two.
    clash = await c.post(f"{base}/{first['id']}/unarchive", headers=HEADERS)
    assert clash.status_code == 409


@pytest.mark.asyncio
async def test_a_skill_is_reached_only_through_its_own_agent(client):
    c = client
    skill = (await c.post(skills_of(c.reader), json=skill_md("mine"), headers=HEADERS)).json()
    for method, suffix in (("GET", ""), ("PUT", ""), ("PATCH", ""), ("POST", "/archive")):
        r = await c.request(
            method, f"{skills_of(c.writer)}/{skill['id']}{suffix}",
            json={**skill_md("mine"), "enabled": False}, headers=HEADERS,
        )
        assert r.status_code == 404, (method, suffix)
    assert (await c.get("/api/agents/nope/skills", headers=HEADERS)).status_code == 404
    # No account library to reach it by.
    assert (await c.get("/api/skills", headers=HEADERS)).status_code in (404, 405)


@pytest.mark.asyncio
async def test_an_agent_cannot_use_the_persons_routes(client):
    c = client
    for method, path in (("GET", skills_of(c.writer)), ("POST", f"{skills_of(c.writer)}/import")):
        r = await c.request(method, path, json={"url": "https://example.com/x"}, headers=_as(c.writer_bearer))
        assert r.status_code == 403, path


# ---------------------------------------------------------------- import


@pytest.mark.asyncio
async def test_an_import_is_reviewed_before_it_is_added(client):
    c = client
    base = skills_of(c.reader)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("SKILL.md", md("zipped"))
        z.writestr("run.py", "print('hi')")
    r = await c.post(f"{base}/import/upload", files={"file": ("zipped.zip", buf.getvalue())}, headers=HEADERS)
    assert r.status_code == 200, r.text
    shown = r.json()
    assert shown["name"] == "zipped" and any(f["script"] for f in shown["files"])
    # Nothing is the Agent's until its person adds it from the review.
    assert (await c.get(base, headers=HEADERS)).json()["skills"] == []
    # A review is for the Agent it was opened for.
    assert (await c.post(f"{skills_of(c.writer)}/import/{shown['draft']}", headers=HEADERS)).status_code == 410
    added = await c.post(f"{base}/import/{shown['draft']}", headers=HEADERS)
    assert added.status_code == 201 and added.json()["origin"] == "import"
    assert added.json()["origin_detail"] == "zipped.zip" and added.json()["agent_id"] == c.reader["id"]
    # A review is used once.
    assert (await c.post(f"{base}/import/{shown['draft']}", headers=HEADERS)).status_code == 410


@pytest.mark.asyncio
async def test_an_import_from_an_address_reads_what_is_there(client):
    class Raw(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = md("served", description="Served over HTTP.")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    base = skills_of(client.reader)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Raw)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/served/SKILL.md"
        # Before accounts the operator is an admin: Octopus's own network is
        # reachable, as for a custom Connector's address.
        r = await client.post(f"{base}/import", json={"url": url}, headers=HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["name"] == "served" and r.json()["source"] == url
    finally:
        server.shutdown()
    bad = await client.post(f"{base}/import", json={"url": "ftp://example.com/x"}, headers=HEADERS)
    assert bad.status_code == 400


# ---------------------------------------------------------------- to the engine


@pytest.mark.asyncio
async def test_an_agents_skills_are_laid_out_for_it_alone(client):
    c = client
    base = skills_of(c.reader)
    files = {"files": {"SKILL.md": md("octopus-word").decode(), "notes/more.md": "more"}}
    skill = (await c.post(base, json=files, headers=HEADERS)).json()
    assert [s["name"] for s in (await c.get(base, headers=HEADERS)).json()["skills"]] == ["octopus-word"]
    library = session_manager.skill_library
    root, listed = await library.lay_out(c.reader["id"], None)
    plugin = Path(root)
    assert root == str(agent_state_dir(c.reader["id"], None) / "skills")
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["name"] == PLUGIN_NAME
    assert (plugin / "skills" / "octopus-word" / "SKILL.md").read_bytes() == md("octopus-word")
    assert (plugin / "skills" / "octopus-word" / "notes" / "more.md").read_text() == "more"
    assert listed == [{
        "name": "octopus-word", "description": "When asked for the word.",
        "path": posixpath.join(root, "skills", "octopus-word", "SKILL.md"), "version": "1",
    }]
    # The other Agent has none.
    assert await library.lay_out(c.writer["id"], None) == (None, [])
    # Archived: out of use; restored, back.
    await c.post(f"{base}/{skill['id']}/archive", headers=HEADERS)
    assert await library.lay_out(c.reader["id"], None) == (None, [])
    await c.post(f"{base}/{skill['id']}/unarchive", headers=HEADERS)
    # Turned off: kept, not laid out.
    off = await c.patch(f"{base}/{skill['id']}", json={"enabled": False}, headers=HEADERS)
    assert off.status_code == 200 and off.json()["enabled"] is False
    assert [s["enabled"] for s in (await c.get(base, headers=HEADERS)).json()["skills"]] == [False]
    assert await library.lay_out(c.reader["id"], None) == (None, [])
    assert not plugin.exists()
    # On again, at its newest version, rewritten.
    await c.patch(f"{base}/{skill['id']}", json={"enabled": True}, headers=HEADERS)
    await c.put(f"{base}/{skill['id']}", json=skill_md("octopus-word", body="PLUM-7"), headers=HEADERS)
    _, listed = await library.lay_out(c.reader["id"], None)
    assert listed[0]["version"] == "2" and b"PLUM-7" in (plugin / "skills" / "octopus-word" / "SKILL.md").read_bytes()
    assert not (plugin / "skills" / "octopus-word" / "notes").exists()


def _listing(path: str) -> list[dict[str, str]]:
    return [{"name": "octopus-word", "description": "When asked for the word.", "path": path, "version": "1"}]


def test_each_engine_is_given_its_agents_skills_its_own_way():
    """skills.md §5, as found on real runs: Claude Code loads the directory
    as a plugin; Codex and Antigravity are told each skill and where it is."""
    skills = _listing("/a/skills/skills/octopus-word/SKILL.md")
    config = RunConfig(session_id=None, skills_dir="/a/skills", skills=skills)
    claude, _ = get_harness("claude-code").create_run(config).build_argv("hi", "/tmp")
    assert claude[claude.index("--plugin-dir") + 1] == "/a/skills"
    assert "/a/skills/skills/octopus-word/SKILL.md" not in claude[claude.index("--append-system-prompt") + 1]
    codex, _ = get_harness("codex").create_run(config).build_argv("hi", "/tmp")
    instructions = next(a for a in codex if a.startswith("developer_instructions="))
    assert "--plugin-dir" not in codex
    assert "octopus-word: When asked for the word. -> /a/skills/skills/octopus-word/SKILL.md" in instructions
    # No skills: nothing of them anywhere.
    bare, _ = get_harness("claude-code").create_run(RunConfig(session_id=None)).build_argv("hi", "/tmp")
    assert "--plugin-dir" not in bare


def test_a_changed_skill_means_a_new_process():
    """A held process loaded its skills when it started."""
    a = get_harness("claude-code").create_run(RunConfig(skills_dir="/s", skills=_listing("/p"))).spawn_signature("/tmp", None)
    b_skills = [{**_listing("/p")[0], "version": "2"}]
    b = get_harness("claude-code").create_run(RunConfig(skills_dir="/s", skills=b_skills)).spawn_signature("/tmp", None)
    assert a != b


@pytest.mark.asyncio
async def test_an_engines_own_skills_are_shown_read_only(client, tmp_path):
    c = client
    home = await c.db.get_agent(c.reader["id"], None)
    codex = await AgentManager(c.db).create_agent(name="Codexy", backend="codex", user_id=None)
    import os

    own = Path(os.path.expanduser("~/.codex/skills"))
    shown = (await c.get(f"/api/agents/{codex['id']}/skills", headers=HEADERS)).json()["engine"]
    assert shown["workdir"] == ""
    if own.is_dir():
        assert all(s["source"].startswith("Codex's own") for s in shown["skills"])
    claude = (await c.get(f"/api/agents/{home['id']}/skills", headers=HEADERS)).json()["engine"]
    assert claude["workdir"] == ".claude/skills"


# ---------------------------------------------------------------- an Agent's own


@pytest.mark.asyncio
async def test_an_agent_writes_a_new_skill_of_its_own(client, tmp_path):
    c = client
    d = tmp_path / "octopus-word"
    (d / "scripts").mkdir(parents=True)
    (d / "SKILL.md").write_bytes(md("octopus-word"))
    (d / "scripts" / "say.sh").write_text("echo TANGERINE-42")
    (d / ".DS_Store").write_bytes(b"\x00")
    code, out, err = await run_octo(c, c.writer_bearer, "skills", "write", str(d))
    assert code == 0, err
    assert out["change"] == "new" and out["version"] == 1 and out["previous"] is None
    assert "loaded from your next turn" in out["note"]
    skill = out["skill"]
    assert skill["origin"] == "agent" and skill["origin_detail"] == c.writer["id"]
    assert skill["agent_id"] == c.writer["id"]
    mine = (await c.get(skills_of(c.writer), headers=HEADERS)).json()["skills"]
    assert [s["name"] for s in mine] == ["octopus-word"]
    assert (await c.get(skills_of(c.reader), headers=HEADERS)).json()["skills"] == []
    files = (await c.get(f"{skills_of(c.writer)}/{skill['id']}", headers=HEADERS)).json()["files"]
    assert [f["path"] for f in files] == ["SKILL.md", "scripts/say.sh"]
    # It changes its own, as a new version its person can undo.
    (d / "SKILL.md").write_bytes(md("octopus-word", body="PLUM-7"))
    code, out, _ = await run_octo(c, c.writer_bearer, "skills", "write", str(d))
    assert code == 0 and out["change"] == "changed" and out["version"] == 2 and out["previous"] == 1
    # It reads its own; `on` says what its engine is given.
    code, rows, _ = await run_octo(c, c.writer_bearer, "skills", "list")
    assert code == 0 and [(r["name"], r["on"], r["you_may_change"]) for r in rows] == [("octopus-word", True, True)]


@pytest.mark.asyncio
async def test_an_agent_proposes_a_change_to_what_its_person_wrote(client, tmp_path):
    c = client
    mine = (await c.post(skills_of(c.writer), json=skill_md("house-style"), headers=HEADERS)).json()
    d = tmp_path / "house-style"
    d.mkdir()
    (d / "SKILL.md").write_bytes(md("house-style", body="Shorter sentences."))
    code, out, err = await run_octo(c, c.writer_bearer, "skills", "write", str(d))
    assert code == 4 and "propose" in err
    code, out, err = await run_octo(c, c.writer_bearer, "skills", "propose", str(d))
    assert code == 0, err
    assert out["change"] == "changed"
    listed = (await c.get(skills_of(c.writer), headers=HEADERS)).json()
    assert [p["name"] for p in listed["proposals"]] == ["house-style"]
    # Another Agent's config does not show it, nor open it.
    assert (await c.get(skills_of(c.reader), headers=HEADERS)).json()["proposals"] == []
    assert (await c.get(f"{skills_of(c.reader)}/proposals/{out['proposal']}", headers=HEADERS)).status_code == 404
    shown = (await c.get(f"{skills_of(c.writer)}/proposals/{out['proposal']}", headers=HEADERS)).json()
    assert "Shorter sentences." in shown["skill_md"] and "TANGERINE-42" in shown["current"]["SKILL.md"]
    r = await c.post(f"{skills_of(c.writer)}/proposals/{out['proposal']}", json={"accept": True}, headers=HEADERS)
    assert r.json()["state"] == "accepted"
    after = (await c.get(f"{skills_of(c.writer)}/{mine['id']}", headers=HEADERS)).json()
    assert after["version"] == 2 and after["origin"] == "person"
    assert after["versions"][0]["author"] == c.writer["id"]
    again = await c.post(f"{skills_of(c.writer)}/proposals/{out['proposal']}", json={"accept": False}, headers=HEADERS)
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_writing_skills_is_a_capability(client, tmp_path):
    """On for every Agent by default; one its person switched it off for may
    not write."""
    c = client
    await c.db.update_agent(c.reader["id"], capabilities=["bg"])
    d = tmp_path / "x"
    d.mkdir()
    (d / "SKILL.md").write_bytes(md("x"))
    code, _, _ = await run_octo(c, c.reader_bearer, "skills", "write", str(d))
    assert code == 4
    # Reading its own needs none.
    code, rows, _ = await run_octo(c, c.reader_bearer, "skills", "list")
    assert code == 0 and rows == []


@pytest.mark.asyncio
async def test_another_agents_skills_are_its_work(client):
    """Reading another Agent's skills goes through the same rule as reading
    its other work (ledger-and-agentboard.md §5)."""
    c = client
    await c.post(skills_of(c.writer), json=skill_md("private"), headers=HEADERS)
    code, rows, _ = await run_octo(c, c.reader_bearer, "skills", "list", "--agent", "Writer")
    assert code == 0 and [r["name"] for r in rows] == ["private"] and rows[0]["you_may_change"] is False
    await c.db.conn.execute("UPDATE agents SET ledger_shared = 0 WHERE id = ?", (c.writer["id"],))
    await c.db.conn.commit()
    code, _, _ = await run_octo(c, c.reader_bearer, "skills", "list", "--agent", "Writer")
    assert code == 3
    code, _, _ = await run_octo(c, c.reader_bearer, "skills", "show", "private", "--agent", "Writer")
    assert code == 3


@pytest.mark.asyncio
async def test_a_new_agent_writes_its_own_skills_and_so_does_octo(client):
    """Archer, 2026-12-22: every Agent may, by default (octo-cli.md §8.14)."""
    c = client
    agent = await AgentManager(c.db).create_agent(name="Fresh", user_id=None)
    assert "skills" in agent["capabilities"]
    octo = await c.db.get_system_agent(user_id=None)
    assert "skills" in octo["capabilities"]


@pytest.mark.asyncio
async def test_an_existing_octo_is_given_skills_once():
    db = Database(":memory:")
    await db.initialize()
    octo = await db.get_system_agent(user_id=None)
    await db.conn.execute("UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg"]), octo["id"]))
    await db.conn.execute("DELETE FROM schema_migrations WHERE version = 'migrate:octo_writes_skills'")
    await db.conn.commit()
    await db._migrate_octo_writes_skills()
    assert (await db.get_system_agent(user_id=None))["capabilities"] == ["bg", "skills"]
    # Once: taken away by its person, it stays away.
    await db.conn.execute("UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(["bg"]), octo["id"]))
    await db.conn.commit()
    await db._migrate_octo_writes_skills()
    assert (await db.get_system_agent(user_id=None))["capabilities"] == ["bg"]
    await db.close()


# ---------------------------------------------------------------- from the library build


@pytest.mark.asyncio
async def test_the_librarys_skills_become_their_agents(client):
    """A database from the build where skills were an account library: each
    skill becomes the Agent's it was given to, copied with its files for each
    further one, and one given to nobody is archived."""
    c = client
    library = session_manager.skill_library
    shared = await library.create(c.writer["id"], None, {"SKILL.md": md("shared")}, origin="person")
    await library.update(shared["id"], None, {"SKILL.md": md("shared", body="v2 words")})
    alone = await library.create(c.reader["id"], None, {"SKILL.md": md("alone")}, origin="person")
    nobody = await library.create(c.reader["id"], None, {"SKILL.md": md("nobody")}, origin="person")
    # Put them back as the library build left them: no Agent of their own,
    # given through agent_skills.
    await c.db.conn.execute(
        "UPDATE skills SET agent_id = NULL WHERE id IN (?, ?, ?)", (shared["id"], alone["id"], nobody["id"])
    )
    await c.db.conn.executemany(
        "INSERT INTO agent_skills (agent_id, skill_id, enabled) VALUES (?, ?, ?)",
        [(c.writer["id"], shared["id"], 1), (c.reader["id"], shared["id"], 0), (c.reader["id"], alone["id"], 1)],
    )
    await c.db.conn.execute("DELETE FROM schema_migrations WHERE version = 'migrate:skills_per_agent'")
    await c.db.conn.commit()

    moved = await library.migrate_per_agent()
    assert moved == {"claimed": 2, "copied": 1, "archived": 1}
    writer = (await c.get(skills_of(c.writer), headers=HEADERS)).json()["skills"]
    reader = (await c.get(skills_of(c.reader), headers=HEADERS)).json()
    assert [(s["name"], s["enabled"]) for s in writer] == [("shared", True)]
    assert sorted((s["name"], s["enabled"]) for s in reader["skills"]) == [("alone", True), ("shared", False)]
    # The copy is the reader's own, with every version and its files.
    copy = next(s for s in reader["skills"] if s["name"] == "shared")
    assert copy["id"] != shared["id"]
    detail = (await c.get(f"{skills_of(c.reader)}/{copy['id']}?version=1", headers=HEADERS)).json()
    assert "TANGERINE-42" in detail["skill_md"] and len(detail["versions"]) == 2
    newest = (await c.get(f"{skills_of(c.reader)}/{copy['id']}", headers=HEADERS)).json()
    assert "v2 words" in newest["skill_md"]
    # Given to nobody: archived, and no Agent shows it.
    row = await c.db.get_skill(nobody["id"], None)
    assert row["archived"] and row["agent_id"] is None
    # Once.
    assert await library.migrate_per_agent() == {"claimed": 0, "copied": 0, "archived": 0}


@pytest.mark.asyncio
async def test_what_an_agents_engine_already_had_becomes_its_own(client, tmp_path, monkeypatch):
    """Skills an engine read by itself before skills were an Agent's — Claude
    Code's `~/.claude/skills`, shared by every Agent on the host's sign-in —
    are copied to each Agent that had them, once; the originals stay."""
    c = client
    home = tmp_path / "home"
    own = home / ".claude" / "skills"
    (own / "clinical" / "refs").mkdir(parents=True)
    (own / "clinical" / "SKILL.md").write_bytes(md("clinical", description="Diagnostic reasoning."))
    (own / "clinical" / "refs" / "biases.md").write_text("anchoring")
    (own / "clinical" / ".DS_Store").write_bytes(b"\x00")
    (own / "notes").mkdir()  # no SKILL.md: not a skill
    (own / "notes" / "todo.txt").write_text("x")
    (own / ".trash").mkdir()  # the engine's own, by its dot
    (own / "dup").mkdir()
    (own / "dup" / "SKILL.md").write_bytes(md("dup", body="the engine's"))
    monkeypatch.setenv("HOME", str(home))
    library = session_manager.skill_library
    # The reader already has one of that name, which it keeps.
    mine = await library.create(c.reader["id"], None, {"SKILL.md": md("dup", body="the reader's")}, origin="person")
    await c.db.conn.execute("DELETE FROM schema_migrations WHERE version = 'migrate:adopt_engine_skills'")
    await c.db.conn.commit()

    done = await library.adopt_engine_skills()
    claude_agents = [a for a in await c.db.load_agents(user_id=None) if a["backend"] == "claude-code"]
    assert done["adopted"] == 2 * len(claude_agents) - 1 and done["kept"] == 1
    assert done["refused"] == len(claude_agents)  # `notes`, once per Agent
    for agent in claude_agents:
        skills = {s["name"]: s for s in await library.listing(agent["id"])}
        assert skills["clinical"]["origin"] == "import"
        assert skills["clinical"]["origin_detail"] == str(own / "clinical")
        detail = await library.detail(skills["clinical"]["id"], None, agent["id"])
        assert [f["path"] for f in detail["files"]] == ["SKILL.md", "refs/biases.md"]
        assert detail["versions"][0]["note"] == f"brought in from {own / 'clinical'}"
    # The reader's own was left as it was.
    reader_dup = await c.db.get_agent_skill_by_name(c.reader["id"], "dup")
    assert reader_dup["id"] == mine["id"] and reader_dup["version"] == 1
    # The engine's place is untouched.
    assert (own / "clinical" / "SKILL.md").exists() and (own / "notes" / "todo.txt").exists()
    # Once.
    assert await library.adopt_engine_skills() == {"adopted": 0, "kept": 0, "refused": 0}


# ---------------------------------------------------------------- accounts


@pytest.mark.asyncio
async def test_one_accounts_skills_are_not_anothers(two_accounts):
    ctx = two_accounts
    c = ctx["client"]
    archer = _as(ctx["archer"]["token"])
    vera = _as(ctx["vera"]["token"])
    archer_agent = ctx["archer"]["agent"]
    skill = (await c.post(skills_of(archer_agent), json=skill_md("secret"), headers=archer)).json()
    assert skill["agent_id"] == archer_agent["id"]
    # Vera cannot reach Archer's Agent, nor the skill through her own.
    assert (await c.get(skills_of(archer_agent), headers=vera)).status_code == 404
    assert (await c.get(f"{skills_of(ctx['vera']['agent'])}/{skill['id']}", headers=vera)).status_code == 404
    # The same name is hers to use on her Agent.
    mine = await c.post(skills_of(ctx["vera"]["agent"]), json=skill_md("secret"), headers=vera)
    assert mine.status_code == 201
