"""Artifact versions, thumbnails and dates (docs/plans/artifacts-gallery-and-versions.md).

What is pinned here is what the plan promises:

  * a publish that changes the file's bytes keeps them as the next version;
    the same bytes keep none; an upload's one version is the upload itself;
  * "edited" is the working file differing from its newest version, exactly;
  * a version's bytes are re-confined on every read, a large file's are not
    kept, and only the newest twenty keep theirs;
  * restore writes a version back — only inside the session's working
    directory — and keeps that as a new version;
  * a raster image's thumbnail is small, turned the way its EXIF says, keyed
    to the file so a stale URL is refused, made once and kept;
  * an upload is dated by its file when its message has no time;
  * removing an artifact or its session removes what was kept of it;
  * none of it reaches another account's artifacts.
"""

from __future__ import annotations

import asyncio
import io
import os
import posixpath

import pytest
from PIL import Image

from server import artifacts as art
from server.attachments import attachments_root
from server.mcp_identity import mint
from server.session_manager import session_manager
from tests.test_artifacts import (  # noqa: F401  (fixture)
    HEADERS,
    _publish,
    _upload,
    client,
)
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)


def _png(w: int, h: int, colour=(200, 30, 30), mode: str = "RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (w, h), colour).save(out, "PNG")
    return out.getvalue()


async def _versions(c, aid: str) -> list[dict]:
    r = await c.get(f"/api/artifacts/{aid}/versions", headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


async def _get(c, aid: str) -> dict:
    r = await c.get(f"/api/artifacts/{aid}", headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def _store(aid: str) -> str:
    return posixpath.join(attachments_root(None), ".artifacts", aid)


# ------------------------------------------------------------------ versions


@pytest.mark.asyncio
async def test_each_publish_that_changes_the_file_keeps_a_version(client):  # noqa: F811
    report = client.work / "out" / "report.md"
    first = (await _publish(client, "out/report.md")).json()["artifact"]
    assert (first["version"], first["versions"], first["edited"]) == (1, 1, False)

    # The same bytes again: retitled, no new version.
    again = (await _publish(client, "out/report.md", "Q3 memo")).json()["artifact"]
    assert (again["id"], again["version"], again["title"]) == (first["id"], 1, "Q3 memo")

    report.write_text("# Q3\n\nRevenue is up 12%.")
    edited = await _get(client, first["id"])
    assert edited["edited"] is True and edited["version"] == 1

    second = (await _publish(client, "out/report.md")).json()["artifact"]
    assert (second["version"], second["versions"], second["edited"]) == (2, 2, False)

    versions = await _versions(client, first["id"])
    assert [v["n"] for v in versions] == [2, 1], "newest first"
    assert all(v["kept"] for v in versions)
    assert [v["origin"] for v in versions] == ["agent", "agent"]
    old = await client.get(f"/api/artifacts/{first['id']}/versions/1/content", headers=HEADERS)
    assert old.status_code == 200 and old.text == "# Q3\n\nRevenue is up."
    assert "immutable" in old.headers["cache-control"]
    new = await client.get(f"/api/artifacts/{first['id']}/versions/2/content", headers=HEADERS)
    assert new.text == "# Q3\n\nRevenue is up 12%."
    # The working file stays the truth for what the artifact opens to.
    cur = await client.get(f"/api/artifacts/{first['id']}/content", headers=HEADERS)
    assert cur.text == "# Q3\n\nRevenue is up 12%."
    dl = await client.get(f"/api/artifacts/{first['id']}/versions/1/content?download=1", headers=HEADERS)
    assert "v1-report.md" in dl.headers["content-disposition"]


@pytest.mark.asyncio
async def test_a_file_written_again_unchanged_is_edited_until_published(client):  # noqa: F811
    report = client.work / "out" / "report.md"
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    st = report.stat()
    report.write_text(report.read_text())
    os.utime(report, (st.st_atime, st.st_mtime + 5))
    assert (await _get(client, a["id"]))["edited"] is True
    b = (await _publish(client, "out/report.md")).json()["artifact"]
    assert (b["version"], b["edited"]) == (1, False), "the same bytes are not a new version"


@pytest.mark.asyncio
async def test_an_uploads_one_version_is_the_upload_itself(client):  # noqa: F811
    await _upload(client, "photo.png", _png(8, 8), "image/png")
    (row,) = await client.db.list_artifacts(user_id=None, origin="upload")
    described = await _get(client, row["id"])
    assert (described["version"], described["versions"], described["edited"]) == (1, 1, False)
    (v,) = await _versions(client, row["id"])
    assert (v["origin"], v["kept"]) == ("upload", True)
    stored = (await client.db.get_artifact_version(row["id"], 1))["stored_path"]
    assert stored == row["path"], "the attachment, never copied"
    assert not os.path.exists(_store(row["id"])) or not any(
        n.startswith("v") for n in os.listdir(_store(row["id"]))
    )
    body = await client.get(f"/api/artifacts/{row['id']}/versions/1/content", headers=HEADERS)
    assert body.content == _png(8, 8)


@pytest.mark.asyncio
async def test_a_file_too_large_to_keep_still_gets_its_number(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(art, "SNAPSHOT_MAX_BYTES", 10)
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    (v,) = await _versions(client, a["id"])
    assert (v["n"], v["kept"], v["size"]) == (1, False, len("# Q3\n\nRevenue is up."))
    gone = await client.get(f"/api/artifacts/{a['id']}/versions/1/content", headers=HEADERS)
    assert gone.status_code == 404
    refused = await client.post(f"/api/artifacts/{a['id']}/versions/1/restore", headers=HEADERS)
    assert refused.status_code == 409


@pytest.mark.asyncio
async def test_only_the_newest_versions_keep_their_bytes(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(art, "KEEP_VERSIONS", 2)
    report = client.work / "out" / "report.md"
    a = None
    for i in range(4):
        report.write_text(f"draft {i}")
        a = (await _publish(client, "out/report.md")).json()["artifact"]
    assert a is not None and a["version"] == 4
    versions = await _versions(client, a["id"])
    assert [(v["n"], v["kept"]) for v in versions] == [(4, True), (3, True), (2, False), (1, False)]
    kept_files = sorted(n for n in os.listdir(_store(a["id"])) if n.startswith("v"))
    assert kept_files == ["v3__report.md", "v4__report.md"]


@pytest.mark.asyncio
async def test_concurrent_publishes_take_distinct_numbers_and_leave_nothing_behind(client):  # noqa: F811
    report = client.work / "out" / "report.md"
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    row = await client.db.get_artifact(a["id"], None)
    report.write_text("one")
    numbers = await asyncio.gather(
        art.keep_version(client.db, row, origin="agent"),
        art.keep_version(client.db, row, origin="agent"),
    )
    assert sorted(numbers) in ([2, 2], [2, 3])  # the same bytes may or may not race into two
    assert not [n for n in os.listdir(_store(a["id"])) if n.startswith(".incoming")]


@pytest.mark.asyncio
async def test_another_requests_commit_cannot_land_inside_a_version_insert(client):  # noqa: F811
    """`INSERT … RETURNING` is a write still in progress until its row is
    read, and on the shared connection another request's commit between the
    two fails with "SQL statements in progress" — as a gated image build once
    did. Here the commit is queued exactly there, every time: the version
    insert is issued first and the commit is the next job on the connection."""
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    for i in range(5):
        n, _ = await asyncio.gather(
            client.db.add_artifact_version(
                artifact_id=a["id"], user_id=None, origin="agent", sha256=f"h{i}",
                size=1, mtime=0.0, stored_path=None, created_at=f"2026-12-07T00:00:0{i}Z",
            ),
            client.db.conn.commit(),
        )
        assert n == i + 2


@pytest.mark.asyncio
async def test_a_versions_bytes_are_confined_to_the_artifacts_own_store(client, tmp_path):  # noqa: F811
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    outside = tmp_path / "secret.txt"
    await client.db.set_artifact_version_path(a["id"], 1, str(outside))
    r = await client.get(f"/api/artifacts/{a['id']}/versions/1/content", headers=HEADERS)
    assert r.status_code == 404
    # Nor through a symlink planted in the store.
    store = _store(a["id"])
    link = os.path.join(store, "v1__report.md.link")
    os.symlink(outside, link)
    await client.db.set_artifact_version_path(a["id"], 1, link)
    r = await client.get(f"/api/artifacts/{a['id']}/versions/1/content", headers=HEADERS)
    assert r.status_code == 404


# ------------------------------------------------------------------- restore


@pytest.mark.asyncio
async def test_restore_writes_a_version_back_and_keeps_it_as_a_new_one(client, monkeypatch):  # noqa: F811
    seen: list[dict] = []
    original = session_manager._broadcast

    async def spy(event, **kw):
        seen.append(event)
        return await original(event, **kw)

    monkeypatch.setattr(session_manager, "_broadcast", spy)
    report = client.work / "out" / "report.md"
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    report.write_text("worse")
    await _publish(client, "out/report.md")

    r = await client.post(f"/api/artifacts/{a['id']}/versions/1/restore", headers=HEADERS)
    assert r.status_code == 200, r.text
    assert report.read_text() == "# Q3\n\nRevenue is up."
    assert (r.json()["version"], r.json()["edited"]) == (3, False)
    versions = await _versions(client, a["id"])
    assert [(v["n"], v["origin"]) for v in versions][:1] == [(3, "restore")]
    assert versions[0]["sha256"] == versions[2]["sha256"]
    assert any(e.get("type") == "artifact_saved" and e["artifact"]["version"] == 3 for e in seen)


@pytest.mark.asyncio
async def test_restore_puts_back_a_file_that_was_deleted(client):  # noqa: F811
    report = client.work / "out" / "report.md"
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    report.unlink()
    assert (await _get(client, a["id"]))["exists"] is False
    r = await client.post(f"/api/artifacts/{a['id']}/versions/1/restore", headers=HEADERS)
    assert r.status_code == 200, r.text
    assert report.read_text() == "# Q3\n\nRevenue is up." and r.json()["exists"] is True


@pytest.mark.asyncio
async def test_restore_never_writes_outside_the_working_directory(client, tmp_path):  # noqa: F811
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    # The directory the file was in is swapped for a link out of the workspace.
    out = client.work / "out"
    for p in out.iterdir():
        p.unlink()
    out.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, out)
    r = await client.post(f"/api/artifacts/{a['id']}/versions/1/restore", headers=HEADERS)
    assert r.status_code == 409
    assert list(elsewhere.iterdir()) == []


@pytest.mark.asyncio
async def test_what_restore_refuses(client):  # noqa: F811
    await _upload(client, "photo.png", _png(4, 4), "image/png")
    (up,) = await client.db.list_artifacts(user_id=None, origin="upload")
    r = await client.post(f"/api/artifacts/{up['id']}/versions/1/restore", headers=HEADERS)
    assert r.status_code == 409, "an upload has nothing to restore it over"
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    r = await client.post(f"/api/artifacts/{a['id']}/versions/9/restore", headers=HEADERS)
    assert r.status_code == 404


# ---------------------------------------------------------------- thumbnails


@pytest.mark.asyncio
async def test_a_raster_images_thumbnail_is_small_kept_and_keyed_to_the_file(client):  # noqa: F811
    big = client.work / "photo.png"
    big.write_bytes(_png(2000, 1000))
    a = (await _publish(client, "photo.png")).json()["artifact"]
    key = a["thumbnail"]
    assert key and key.startswith(f"{big.stat().st_size}-")

    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": key}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/webp"
    assert "immutable" in r.headers["cache-control"] and "private" in r.headers["cache-control"]
    im = Image.open(io.BytesIO(r.content))
    assert im.size == (480, 240)
    assert len(r.content) < 20_000
    made = os.path.join(_store(a["id"]), f"thumb-{key}-480.webp")
    assert os.path.exists(made)
    # The card's size, from the same file, kept beside it.
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": key, "w": 960}, headers=HEADERS)
    assert Image.open(io.BytesIO(r.content)).size == (960, 480)
    large = os.path.join(_store(a["id"]), f"thumb-{key}-960.webp")
    assert os.path.exists(made) and os.path.exists(large)
    odd = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": key, "w": 5000}, headers=HEADERS)
    assert odd.status_code == 422

    # A stale key is refused; the new file gets a new key, and the old
    # thumbnail goes when the new one is made.
    big.write_bytes(_png(600, 600, (10, 200, 10)))
    stale = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": key}, headers=HEADERS)
    assert stale.status_code == 404
    fresh = (await _get(client, a["id"]))["thumbnail"]
    assert fresh != key
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": fresh}, headers=HEADERS)
    assert Image.open(io.BytesIO(r.content)).size == (480, 480)
    assert not os.path.exists(made) and not os.path.exists(large)


@pytest.mark.asyncio
async def test_a_photo_is_turned_the_way_its_exif_says(client):  # noqa: F811
    im = Image.new("RGB", (200, 100), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to display
    out = io.BytesIO()
    im.save(out, "JPEG", exif=exif.tobytes())
    (client.work / "phone.jpg").write_bytes(out.getvalue())
    a = (await _publish(client, "phone.jpg")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert Image.open(io.BytesIO(r.content)).size == (100, 200)


@pytest.mark.asyncio
async def test_transparency_is_kept_and_an_animation_is_its_first_frame(client):  # noqa: F811
    (client.work / "logo.png").write_bytes(_png(64, 64, (0, 0, 0, 0), mode="RGBA"))
    a = (await _publish(client, "logo.png")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    thumb = Image.open(io.BytesIO(r.content))
    assert thumb.mode == "RGBA" and thumb.getpixel((5, 5))[3] == 0

    frames = [Image.new("RGB", (40, 20), c) for c in ((255, 0, 0), (0, 255, 0))]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    (client.work / "spin.gif").write_bytes(out.getvalue())
    g = (await _publish(client, "spin.gif")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{g['id']}/thumbnail", params={"k": g["thumbnail"]}, headers=HEADERS)
    first = Image.open(io.BytesIO(r.content)).convert("RGB").getpixel((10, 10))
    assert first[0] > 200 and first[1] < 50, "the first frame"


@pytest.mark.asyncio
async def test_an_image_that_cannot_be_read_is_tried_once(client, monkeypatch):  # noqa: F811
    (client.work / "broken.png").write_bytes(b"not a png at all")
    a = (await _publish(client, "broken.png")).json()["artifact"]
    calls = []
    real = art._make_thumbnail

    def counting(data, px):
        calls.append(1)
        return real(data, px)

    monkeypatch.setattr(art, "_make_thumbnail", counting)
    for _ in range(2):
        r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
        assert r.status_code == 404
    assert calls == [1]


@pytest.mark.asyncio
async def test_a_decompression_bomb_gets_no_thumbnail(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(art, "THUMB_MAX_PIXELS", 100)
    (client.work / "huge.png").write_bytes(_png(50, 50))
    a = (await _publish(client, "huge.png")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_a_long_screenshot_shows_its_top_and_a_panorama_its_middle(client):  # noqa: F811
    # A phone's scrolling screenshot: 1:22. All of it at 480 px tall would be
    # a 22-px sliver; the thumbnail is its top third-of-a-strip instead.
    tall = Image.new("RGB", (400, 9000), (255, 255, 255))
    tall.paste((255, 0, 0), (0, 0, 400, 300))  # the top, where it starts
    out = io.BytesIO()
    tall.save(out, "JPEG", quality=90)
    (client.work / "scroll.jpg").write_bytes(out.getvalue())
    a = (await _publish(client, "scroll.jpg")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert r.status_code == 200, r.text
    thumb = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert thumb.size == (160, 480)
    assert thumb.getpixel((80, 5))[0] > 200 and thumb.getpixel((80, 5))[1] < 60, "it starts at the top"

    wide = Image.new("RGB", (3000, 500), (0, 0, 255))
    wide.paste((0, 255, 0), (1400, 0, 1600, 500))  # the middle
    out = io.BytesIO()
    wide.save(out, "PNG")
    (client.work / "pano.png").write_bytes(out.getvalue())
    p = (await _publish(client, "pano.png")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{p['id']}/thumbnail", params={"k": p["thumbnail"]}, headers=HEADERS)
    thumb = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert thumb.size == (480, 160)
    assert thumb.getpixel((240, 80))[1] > 200, "the middle is kept"


@pytest.mark.asyncio
async def test_a_large_photo_is_decoded_small_rather_than_refused(client, monkeypatch):  # noqa: F811
    # 2420x9000 is over this limit decoded whole, and well under it at the
    # JPEG reduction the thumbnail needs.
    monkeypatch.setattr(art, "THUMB_MAX_PIXELS", 2420 * 9000 // 2)
    out = io.BytesIO()
    Image.new("RGB", (2420, 9000), (90, 90, 90)).save(out, "JPEG")
    (client.work / "long.jpg").write_bytes(out.getvalue())
    a = (await _publish(client, "long.jpg")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_pillows_own_bomb_refusal_is_no_thumbnail_not_an_error(client, monkeypatch):  # noqa: F811
    from PIL import Image as PILImage

    monkeypatch.setattr(PILImage, "MAX_IMAGE_PIXELS", 100)  # open() raises past 2× this
    (client.work / "big.png").write_bytes(_png(100, 100))
    a = (await _publish(client, "big.png")).json()["artifact"]
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_only_raster_images_have_thumbnails(client):  # noqa: F811
    (client.work / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    for path in ("icon.svg", "out/report.md", "page.html"):
        a = (await _publish(client, path)).json()["artifact"]
        assert a["thumbnail"] is None, path
        r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": "1-1"}, headers=HEADERS)
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_each_kept_version_has_its_own_thumbnail(client):  # noqa: F811
    pic = client.work / "pic.png"
    pic.write_bytes(_png(100, 50, (255, 0, 0)))
    a = (await _publish(client, "pic.png")).json()["artifact"]
    pic.write_bytes(_png(50, 100, (0, 0, 255)))
    await _publish(client, "pic.png")
    versions = await _versions(client, a["id"])
    assert [v["thumbnail"] for v in versions] == ["v2", "v1"]
    sizes = []
    for n in (1, 2):
        r = await client.get(f"/api/artifacts/{a['id']}/versions/{n}/thumbnail", headers=HEADERS)
        assert r.status_code == 200
        sizes.append(Image.open(io.BytesIO(r.content)).size)
    assert sizes == [(100, 50), (50, 100)]


@pytest.mark.asyncio
async def test_an_uploaded_photo_has_a_thumbnail(client):  # noqa: F811
    await _upload(client, "IMG_1923.png", _png(900, 300), "image/png")
    (row,) = await client.db.list_artifacts(user_id=None, origin="upload")
    a = await _get(client, row["id"])
    r = await client.get(f"/api/artifacts/{a['id']}/thumbnail", params={"k": a["thumbnail"]}, headers=HEADERS)
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (480, 160)


# --------------------------------------------------------------- the rest


@pytest.mark.asyncio
async def test_a_large_page_renders_where_large_text_does_not(client):  # noqa: F811
    (client.work / "saved.html").write_text("<p>" + "x" * (3 * 1024 * 1024) + "</p>")
    (client.work / "long.md").write_text("x" * (3 * 1024 * 1024))
    page = (await _publish(client, "saved.html")).json()["artifact"]
    text = (await _publish(client, "long.md")).json()["artifact"]
    assert page["renderable"] is True
    assert text["renderable"] is False


@pytest.mark.asyncio
async def test_an_upload_is_dated_by_its_file_once_repaired(client):  # noqa: F811
    await _upload(client, "old.txt", b"from september", "text/plain")
    (row,) = await client.db.list_artifacts(user_id=None, origin="upload")
    # What the startup backfill did to an upload older than message times.
    await client.db.set_artifact_times(row["id"], "2026-12-06T00:07:15+00:00", "2026-12-06T00:07:15+00:00")
    path = row["path"]
    sent = 1758180000.0  # 2025-09-18
    os.utime(path, (sent, sent))
    assert await art.repair_upload_dates(client.db) == 1
    fixed = await client.db.get_artifact(row["id"], None)
    assert fixed["created_at"].startswith("2025-09-18") and fixed["updated_at"] == fixed["created_at"]
    assert await art.repair_upload_dates(client.db) == 0, "idempotent"


@pytest.mark.asyncio
async def test_every_earlier_artifact_gets_a_first_version_once(client):  # noqa: F811
    await _publish(client, "out/report.md")
    await _publish(client, "chart.png")
    await _upload(client, "a.txt", b"hello", "text/plain")
    await client.db.conn.execute("DELETE FROM artifact_versions")
    await client.db.conn.commit()
    (client.work / "chart.png").unlink()  # a file already gone gets none

    assert await art.backfill_versions(client.db) == 2
    assert await art.backfill_versions(client.db) == 0
    rows = {r["title"]: r for r in await client.db.list_artifacts(user_id=None)}
    assert rows["report.md"]["version"] == 1 and rows["a.txt"]["version"] == 1
    assert rows["chart.png"]["version"] == 0


@pytest.mark.asyncio
async def test_removing_an_artifact_or_its_session_removes_what_was_kept(client):  # noqa: F811
    a = (await _publish(client, "out/report.md")).json()["artifact"]
    assert os.path.isdir(_store(a["id"]))
    r = await client.delete(f"/api/artifacts/{a['id']}", headers=HEADERS)
    assert r.status_code == 204
    assert not os.path.exists(_store(a["id"]))
    assert await client.db.list_artifact_versions(a["id"]) == []

    b = (await _publish(client, "chart.png")).json()["artifact"]
    assert os.path.isdir(_store(b["id"]))
    r = await client.delete(f"/api/sessions/{client.sid}", headers=HEADERS)
    assert r.status_code in (200, 204), r.text
    assert not os.path.exists(_store(b["id"]))


@pytest.mark.asyncio
async def test_one_accounts_versions_are_not_anothers(two_accounts):  # noqa: F811
    from server.applications import application_manager
    from server.routers import applications as applications_mod

    ctx = two_accounts
    c = ctx["client"]
    application_manager.bind(session_mgr=session_manager, db=ctx["db"])
    applications_mod.set_manager(application_manager)
    archer, vera = _as(ctx["archer"]["token"]), _as(ctx["vera"]["token"])
    work = ctx["archer"]["session"].working_dir
    with open(os.path.join(work, "pic.png"), "wb") as f:
        f.write(_png(30, 30))
    archer_bearer = mint(ctx["archer"]["session"].id, None, ctx["archer"]["user"]["id"])
    r = await c.post("/api/v1/artifacts", json={"path": "pic.png"}, headers=_as(archer_bearer))
    assert r.status_code == 201, r.text
    a = r.json()["artifact"]
    for method, url in (
        ("GET", f"/api/artifacts/{a['id']}/versions"),
        ("GET", f"/api/artifacts/{a['id']}/versions/1/content"),
        ("GET", f"/api/artifacts/{a['id']}/versions/1/thumbnail"),
        ("GET", f"/api/artifacts/{a['id']}/thumbnail?k={a['thumbnail']}"),
        ("POST", f"/api/artifacts/{a['id']}/versions/1/restore"),
    ):
        assert (await c.request(method, url, headers=vera)).status_code == 404, url
        assert (await c.request(method, url, headers=archer)).status_code == 200, url
    # Archer's store is under Archer's own attachments.
    stored = (await ctx["db"].get_artifact_version(a["id"], 1))["stored_path"]
    assert stored.startswith(attachments_root(ctx["archer"]["user"]["id"]) + "/.artifacts/")
