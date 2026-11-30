"""Image dimensions from the header (server/image_size.py; chat-scroll.md §5.1)."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from server.image_size import dimensions_from_header


def png(w: int, h: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return b"\x89PNG\r\n\x1a\n" + chunk


def gif(w: int, h: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00"


def webp_vp8x(w: int, h: int) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def webp_vp8l(w: int, h: int) -> bytes:
    bits = (w - 1) | ((h - 1) << 14)
    body = b"VP8L" + struct.pack("<I", 5) + b"\x2f" + bits.to_bytes(4, "little")
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def webp_vp8(w: int, h: int) -> bytes:
    frame = b"\x00\x00\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", w, h)
    body = b"VP8 " + struct.pack("<I", len(frame)) + frame
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def jpeg(w: int, h: int, orientation: int | None = None) -> bytes:
    out = b"\xff\xd8"
    if orientation is not None:
        # Little-endian TIFF with one IFD entry: Orientation (0x0112), SHORT.
        tiff = b"II" + struct.pack("<HI", 42, 8) + struct.pack("<H", 1) + struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0) + b"\x00\x00\x00\x00"
        app1 = b"Exif\x00\x00" + tiff
        out += b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
    sof = struct.pack(">BHHB", 8, h, w, 3) + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    out += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    return out + b"\xff\xd9"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (png(640, 480), (640, 480)),
        (gif(32, 16), (32, 16)),
        (webp_vp8x(1200, 800), (1200, 800)),
        (webp_vp8l(300, 200), (300, 200)),
        (webp_vp8(400, 225), (400, 225)),
        (jpeg(4032, 3024), (4032, 3024)),
        (jpeg(4032, 3024, orientation=1), (4032, 3024)),
        (jpeg(4032, 3024, orientation=3), (4032, 3024)),
        # A phone held upright: stored landscape, shown portrait.
        (jpeg(4032, 3024, orientation=6), (3024, 4032)),
        (jpeg(4032, 3024, orientation=8), (3024, 4032)),
    ],
)
def test_reads_displayed_dimensions(data, expected):
    assert dimensions_from_header(data) == expected


@pytest.mark.parametrize("data", [b"", b"not an image", png(640, 480)[:20], b"\xff\xd8\xff\xe0\x00", b"<svg/>"])
def test_unreadable_input_has_no_dimensions_and_no_error(data):
    assert dimensions_from_header(data) is None


@pytest.mark.asyncio
async def test_a_missing_file_has_no_dimensions(tmp_path):
    from server.attachments import dimensions

    assert await dimensions(None, str(tmp_path / "gone"), "image/png") == (None, None)


@pytest.mark.asyncio
async def test_the_backfill_fills_older_images_once_and_skips_the_rest(tmp_path, monkeypatch):
    from server import attachments
    from server.config import settings
    from server.database import Database

    monkeypatch.setattr(settings, "attachments_dir", str(tmp_path / "att"))
    d = Path(attachments.session_dir(None, "s1"))
    d.mkdir(parents=True)
    (d / "a1__photo.png").write_bytes(png(800, 600))
    db = Database(":memory:")
    await db.initialize()
    await db.save_session("s1", "n", "/w", "t", user_id=None)
    await db.append_message(
        session_id="s1", seq=0, role="user", type="text", content="look",
        attachments=[
            {"id": "a1", "filename": "photo.png", "size": 1, "mime_type": "image/png"},
            {"id": "gone", "filename": "x.png", "size": 1, "mime_type": "image/png"},
            {"id": "d1", "filename": "a.pdf", "size": 1, "mime_type": "application/pdf"},
        ],
    )
    await db.flush()

    assert await attachments.backfill_dimensions(db) == 1
    msg = (await db.load_messages("s1"))[0]
    by_id = {a["id"]: a for a in msg["attachments"]}
    assert (by_id["a1"]["width"], by_id["a1"]["height"]) == (800, 600)
    assert "width" not in by_id["gone"] and "width" not in by_id["d1"]
    assert await attachments.backfill_dimensions(db) == 0, "the backfill is not idempotent"
    await db.close()
