"""Tests for the file/image attachment feature.

Covers the on-disk storage module, the upload/download HTTP endpoints,
and the session_manager glue that resolves attachment ids → absolute
file paths and prepends an `<attachments>` header to the prompt.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server.attachments import (
    MAX_FILE_BYTES,
    AttachmentError,
    blit_attachment,
    delete_session_attachments,
    get_path,
    get_path_with_fork_fallback,
    save_upload,
)
from server.database import Database
from server.main import app
from server.session_manager import session_manager

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def attachments_root(tmp_path, monkeypatch):
    """Redirect attachments storage to a per-test tmpdir.

    The module reads `settings.attachments_dir` at call time, so a plain
    monkeypatch.setattr on the setting is enough — no module re-import.
    """
    from server.config import settings

    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
async def client(attachments_root):
    """In-memory DB + ASGI client, same shape as test_api.client."""
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    await db.close()


# ---------------------------------------------------------------------------
# Storage module — unit-level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_upload_writes_file_and_returns_metadata(attachments_root):
    rec = await save_upload(None, "sess-abc", "hello.txt", b"hi there", declared_mime="text/plain")
    assert rec.size == 8
    assert rec.filename == "hello.txt"
    assert rec.mime_type == "text/plain"
    path = Path(rec.path)
    assert path.is_file()
    assert path.read_bytes() == b"hi there"
    # Layout is `<id>__<filename>` inside the session subdir
    assert path.parent == attachments_root / "sess-abc"
    assert path.name.endswith("__hello.txt")
    assert path.name.startswith(rec.id + "__")


@pytest.mark.asyncio
async def test_save_upload_rejects_oversize(attachments_root):
    big = b"x" * (MAX_FILE_BYTES + 1)
    with pytest.raises(AttachmentError):
        await save_upload(None, "s", "big.bin", big)


@pytest.mark.asyncio
async def test_save_upload_rejects_empty(attachments_root):
    with pytest.raises(AttachmentError):
        await save_upload(None, "s", "empty.txt", b"")


@pytest.mark.asyncio
async def test_save_upload_rejects_a_bad_session_id(attachments_root):
    for bad in ("", "..", "a/b", "a\\b"):
        with pytest.raises(AttachmentError):
            await save_upload(None, bad, "x.txt", b"data")


@pytest.mark.asyncio
async def test_save_upload_sanitizes_filename(attachments_root):
    rec = await save_upload(None, "s", "../../../etc/passwd", b"data")
    # Path separators stripped; .. runs collapsed; file lands inside session dir
    path = Path(rec.path)
    assert "/" not in path.name
    assert "\\" not in path.name
    assert path.parent == attachments_root / "s"
    assert ".." not in rec.filename


@pytest.mark.asyncio
async def test_save_upload_handles_blank_filename(attachments_root):
    rec = await save_upload(None, "s", "", b"data")
    assert rec.filename  # always non-empty fallback
    assert Path(rec.path).is_file()


@pytest.mark.asyncio
async def test_get_path_roundtrip(attachments_root):
    rec = await save_upload(None, "s", "hello.txt", b"data")
    assert await get_path(None, "s", rec.id) == rec.path


@pytest.mark.asyncio
async def test_get_path_missing_returns_none(attachments_root):
    assert await get_path(None, "nonexistent", "abcdef123456") is None
    rec = await save_upload(None, "s", "hello.txt", b"data")
    assert await get_path(None, "s", "wrongid000000") is None
    # Real id still resolves
    assert await get_path(None, "s", rec.id) == rec.path


@pytest.mark.asyncio
async def test_get_path_rejects_traversal_and_patterns(attachments_root):
    await save_upload(None, "s", "ok.txt", b"data")
    # Path separators in the id can't escape the session dir
    assert await get_path(None, "s", "../other") is None
    assert await get_path(None, "s", "..\\other") is None
    # Nor can a glob pattern stand in for an id it doesn't know
    assert await get_path(None, "s", "*") is None
    assert await get_path(None, "s", "[a-f]*") is None


@pytest.mark.asyncio
async def test_delete_session_attachments_wipes_dir(attachments_root):
    await save_upload(None, "s", "a.txt", b"1")
    await save_upload(None, "s", "b.txt", b"2")
    session_dir = attachments_root / "s"
    assert session_dir.is_dir()
    await delete_session_attachments(None, "s")
    assert not session_dir.exists()
    # Idempotent
    await delete_session_attachments(None, "s")


@pytest.mark.asyncio
async def test_fork_fallback_and_blit(attachments_root):
    """A fork references its parent's files by metadata; the fallback finds
    them in an ancestor's dir, and the blit gives the fork its own copy."""
    rec = await save_upload(None, "parent", "p.txt", b"parent data")
    assert await get_path(None, "fork", rec.id) is None
    src = await get_path_with_fork_fallback(None, ["fork", "parent"], rec.id)
    assert src == rec.path
    await blit_attachment(None, "fork", src)
    own = await get_path(None, "fork", rec.id)
    assert own is not None and Path(own).read_bytes() == b"parent data"
    await blit_attachment(None, "fork", src)  # already there: a no-op


@pytest.mark.asyncio
async def test_an_accounts_attachments_are_in_its_own_directory(tmp_path, monkeypatch):
    """Every account once uploaded into the install's one directory
    (runtime-providers.md §12): each account's are under its own root, and
    one account cannot resolve another's by id."""
    from server.config import settings

    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path / "shared"))
    rec = await save_upload("u1", "s", "mine.txt", b"u1's")
    assert Path(rec.path).parent == tmp_path / "users" / "u1" / "attachments" / "s"
    assert not (tmp_path / "shared").exists()
    assert await get_path("u1", "s", rec.id) == rec.path
    assert await get_path("u2", "s", rec.id) is None
    assert await get_path(None, "s", rec.id) is None


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_and_download_roundtrip(client):
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "U"}
    )
    sid = create.json()["id"]

    files = {"file": ("hello.txt", b"world", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files=files
    )
    assert up.status_code == 201
    meta = up.json()
    assert meta["filename"] == "hello.txt"
    assert meta["size"] == 5
    assert meta["mime_type"] == "text/plain"
    aid = meta["id"]

    # Bearer-header download
    dn = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}", headers=HEADERS
    )
    assert dn.status_code == 200
    assert dn.content == b"world"

    # Query-token download (the path <img src> takes)
    dn_q = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}?token={TOKEN}"
    )
    assert dn_q.status_code == 200
    assert dn_q.content == b"world"


@pytest.mark.asyncio
async def test_upload_requires_auth(client):
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Auth"}
    )
    sid = create.json()["id"]
    files = {"file": ("x.txt", b"x", "text/plain")}
    resp = await client.post(f"/api/sessions/{sid}/attachments", files=files)
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_upload_unknown_session_404(client):
    files = {"file": ("x.txt", b"x", "text/plain")}
    resp = await client.post(
        "/api/sessions/nope/attachments", headers=HEADERS, files=files
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_download_missing_404(client):
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "M"}
    )
    sid = create.json()["id"]
    resp = await client.get(
        f"/api/sessions/{sid}/attachments/doesnotexist", headers=HEADERS
    )
    assert resp.status_code == 404


async def _upload(client, name: str, content: bytes, mime: str) -> tuple[str, str]:
    sid = (await client.post("/api/sessions", headers=HEADERS, json={"name": name})).json()["id"]
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files={"file": (name, content, mime)}
    )
    assert up.status_code == 201, up.text
    return sid, up.json()["id"]


@pytest.mark.asyncio
async def test_an_upload_has_viewer_meta_by_its_own_name(client):
    """The viewer opens an upload the way it opens a working-dir file
    (apps-in-the-conversation.md §3.2) — named as the user named it, not as
    it is stored on disk."""
    sid, aid = await _upload(client, "notes.md", b"# hi", "text/markdown")
    meta = await client.get(f"/api/sessions/{sid}/attachments/{aid}/meta", headers=HEADERS)
    assert meta.status_code == 200
    assert meta.json() == {
        "path": "notes.md",
        "name": "notes.md",
        "kind": "markdown",
        "mime_type": "text/markdown; charset=utf-8",
        "size": 4,
        "renderable": True,
        "inline": False,
    }


@pytest.mark.asyncio
async def test_an_unrenderable_upload_is_a_file_card(client):
    sid, aid = await _upload(client, "data.zip", b"PK\x03\x04", "application/zip")
    meta = (await client.get(f"/api/sessions/{sid}/attachments/{aid}/meta", headers=HEADERS)).json()
    assert (meta["kind"], meta["renderable"]) == ("file", False)


@pytest.mark.asyncio
async def test_an_uploaded_image_is_shown_and_its_download_button_downloads(client):
    sid, aid = await _upload(client, "shot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")
    meta = (await client.get(f"/api/sessions/{sid}/attachments/{aid}/meta", headers=HEADERS)).json()
    assert (meta["kind"], meta["inline"]) == ("image", True)
    shown = await client.get(f"/api/sessions/{sid}/attachments/{aid}", headers=HEADERS)
    assert shown.headers["content-type"] == "image/png"
    assert shown.headers["content-disposition"] == 'inline; filename="shot.png"'
    saved = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}", params={"download": 1}, headers=HEADERS
    )
    assert saved.headers["content-disposition"] == 'attachment; filename="shot.png"'


@pytest.mark.asyncio
async def test_an_uploaded_page_can_never_run_on_the_origin(client):
    """Served as what its name says, never as the uploader declared: an
    `.html` is inert text, an `.svg` is never inline."""
    sid, aid = await _upload(client, "evil.html", b"<script>1</script>", "text/html")
    r = await client.get(f"/api/sessions/{sid}/attachments/{aid}", headers=HEADERS)
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"
    sid, aid = await _upload(client, "evil.svg", b"<svg><script>1</script></svg>", "image/svg+xml")
    r = await client.get(f"/api/sessions/{sid}/attachments/{aid}", headers=HEADERS)
    assert r.headers["content-disposition"].startswith("attachment")


@pytest.mark.asyncio
async def test_attachment_meta_is_the_owners_only(client):
    sid, aid = await _upload(client, "a.txt", b"x", "text/plain")
    r = await client.get(f"/api/sessions/{sid}/attachments/nope/meta", headers=HEADERS)
    assert r.status_code == 404
    r = await client.get(f"/api/sessions/other/attachments/{aid}/meta", headers=HEADERS)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_download_wrong_token_401(client):
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "WT"}
    )
    sid = create.json()["id"]
    files = {"file": ("x.txt", b"x", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files=files
    )
    aid = up.json()["id"]
    # Wrong query token
    resp = await client.get(
        f"/api/sessions/{sid}/attachments/{aid}?token=wrong"
    )
    assert resp.status_code == 401
    # No token at all
    resp = await client.get(f"/api/sessions/{sid}/attachments/{aid}")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_delete_session_cleans_up_attachments(client, attachments_root):
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Cleanup"}
    )
    sid = create.json()["id"]
    files = {"file": ("a.txt", b"hi", "text/plain")}
    await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files=files
    )
    session_dir = Path(attachments_root) / sid
    assert session_dir.is_dir()

    await client.delete(f"/api/sessions/{sid}", headers=HEADERS)
    assert not session_dir.exists()


# ---------------------------------------------------------------------------
# session_manager glue — attachment_ids prepend a header to the prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_message_prepends_attachment_header(
    client, attachments_root, monkeypatch
):
    """An uploaded attachment's absolute path is injected into the prompt
    that hits the backend, so the agent can `Read` it.

    We stub `_run_backend` to capture the prompt rather than spawning a
    real CLI — that's a separate integration concern.
    """
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "P"}
    )
    sid = create.json()["id"]
    files = {"file": ("notes.txt", b"hello", "text/plain")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files=files
    )
    aid = up.json()["id"]

    captured: dict = {}

    async def fake_run(session, prompt):
        captured["prompt"] = prompt
        captured["session_id"] = session.id
        if False:
            yield {}  # turn into async generator

    monkeypatch.setattr(session_manager, "_run_backend", fake_run)

    # Drive a single turn through send_message (the WS path does the same).
    async for _evt in session_manager.send_message(
        sid, "what's in this file?", attachment_ids=[aid]
    ):
        pass

    prompt = captured["prompt"]
    assert "<attachments>" in prompt
    assert "</attachments>" in prompt
    # Absolute path to the file we uploaded should be in the header
    expected_path = await get_path(None, sid, aid)
    assert expected_path is not None
    assert expected_path in prompt
    # Original user text still present, after the header
    assert "what's in this file?" in prompt
    assert prompt.index("</attachments>") < prompt.index("what's in this file?")


@pytest.mark.asyncio
async def test_send_message_no_attachments_unchanged(client, monkeypatch):
    """No attachments → no `<attachments>` block, prompt is verbatim."""
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Plain"}
    )
    sid = create.json()["id"]

    captured: dict = {}

    async def fake_run(session, prompt):
        captured["prompt"] = prompt
        if False:
            yield {}

    monkeypatch.setattr(session_manager, "_run_backend", fake_run)

    async for _evt in session_manager.send_message(sid, "hello there"):
        pass

    assert captured["prompt"] == "hello there"


@pytest.mark.asyncio
async def test_send_message_missing_attachment_id_is_dropped(
    client, attachments_root, monkeypatch
):
    """An orphaned id (deleted file, wrong id) is silently skipped so the
    user's text still goes through."""
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Drop"}
    )
    sid = create.json()["id"]

    captured: dict = {}

    async def fake_run(session, prompt):
        captured["prompt"] = prompt
        if False:
            yield {}

    monkeypatch.setattr(session_manager, "_run_backend", fake_run)

    async for _evt in session_manager.send_message(
        sid, "still send", attachment_ids=["nonexistent"]
    ):
        pass

    # No header (no real attachments resolved), prompt unchanged
    assert captured["prompt"] == "still send"


@pytest.mark.asyncio
async def test_user_message_persists_attachments_metadata(
    client, attachments_root, monkeypatch
):
    """After a turn with attachments, the DB row for the user message
    carries the metadata so the chat history can re-render the chips on
    reload."""
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Persist"}
    )
    sid = create.json()["id"]
    files = {"file": ("doc.md", b"x", "text/markdown")}
    up = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS, files=files
    )
    aid = up.json()["id"]

    async def fake_run(session, prompt):
        if False:
            yield {}

    monkeypatch.setattr(session_manager, "_run_backend", fake_run)
    async for _evt in session_manager.send_message(
        sid, "look", attachment_ids=[aid]
    ):
        pass

    msgs = await session_manager.db.load_messages(sid)
    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert user_msgs, "user message wasn't persisted"
    assert user_msgs[0]["attachments"]
    persisted = user_msgs[0]["attachments"][0]
    assert persisted["id"] == aid
    assert persisted["filename"] == "doc.md"


@pytest.mark.asyncio
async def test_start_message_caps_attachment_count(client):
    """Too many attachments → ValueError surfacing as a WS error."""
    create = await client.post(
        "/api/sessions", headers=HEADERS, json={"name": "Cap"}
    )
    sid = create.json()["id"]
    too_many = [f"id{i}" for i in range(50)]
    with pytest.raises(ValueError, match="too many"):
        await session_manager.start_message(sid, "x", attachment_ids=too_many)


# ---------------------------------------------------------------------------
# DB migration — pre-existing DB without `attachments` column still works
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attachments_column_migration(tmp_path):
    """An old DB created before the attachments column existed gets the
    column added on next initialize and reads back []."""
    db_path = tmp_path / "legacy.db"
    import aiosqlite

    # Create the legacy messages table (no `attachments` column).
    conn = await aiosqlite.connect(str(db_path))
    await conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, name TEXT, "
        "working_dir TEXT, created_at TEXT, claude_session_id TEXT)"
    )
    await conn.execute(
        "CREATE TABLE messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT NOT NULL, "
        "seq INTEGER NOT NULL, "
        "role TEXT NOT NULL, "
        "type TEXT NOT NULL, "
        "content TEXT, "
        "tool_name TEXT, "
        "tool_input TEXT, "
        "tool_use_id TEXT, "
        "is_error INTEGER, "
        "session_id_ref TEXT, "
        "cost REAL"
        ")"
    )
    await conn.execute(
        "INSERT INTO sessions (id, name, working_dir, created_at) "
        "VALUES ('legacy', 'L', '/tmp', '2024-01-01T00:00:00Z')"
    )
    await conn.execute(
        "INSERT INTO messages (session_id, seq, role, type, content) "
        "VALUES ('legacy', 0, 'user', 'text', '\"hi\"')"
    )
    await conn.commit()
    await conn.close()

    # Open via the real Database — migration should add the column.
    db = Database(str(db_path))
    await db.initialize()
    msgs = await db.load_messages("legacy")
    assert len(msgs) == 1
    assert msgs[0]["attachments"] == []  # default for legacy rows
    await db.close()


@pytest.mark.asyncio
async def test_an_uploaded_image_reports_its_dimensions(client):
    """So the chat reserves the thumbnail's box before it loads
    (chat-scroll.md §5.1); a non-image reports none."""
    from tests.test_image_size import png

    sid = (await client.post("/api/sessions", headers=HEADERS, json={"name": "D"})).json()["id"]
    img = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS,
        files={"file": ("shot.png", png(1280, 720), "image/png")},
    )
    assert img.status_code == 201
    assert (img.json()["width"], img.json()["height"]) == (1280, 720)
    txt = await client.post(
        f"/api/sessions/{sid}/attachments", headers=HEADERS,
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert txt.json()["width"] is None and txt.json()["height"] is None
