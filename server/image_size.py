"""An image's displayed width and height, read from its header.

Recorded on an attachment when it is uploaded, so the chat can give the
thumbnail its final size before a byte of it has loaded
(docs/plans/chat-scroll.md §5.1): a thumbnail that grows when it arrives
pushes the newest message off screen.

A stdlib parser for four formats rather than a dependency for a header read.
Anything it cannot read — HEIC, SVG, a truncated file — has no dimensions,
and the chat falls back to a fixed box.

*Displayed* size: a JPEG whose EXIF orientation is 5–8 is shown rotated by a
quarter turn (browsers apply `image-orientation: from-image`), so its width
and height swap. Phone photos are exactly this case.
"""

from __future__ import annotations

import struct

# How much of a file to read: a JPEG's SOF can sit after a large
# EXIF/thumbnail. The file is in its owner's runtime (runtime-providers.md
# §12), so the caller reads this much through it and passes the bytes here.
HEADER_BYTES = 256 * 1024


def dimensions_from_header(head: bytes) -> tuple[int, int] | None:
    """The dimensions an image's first `HEADER_BYTES` say it has."""
    try:
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return _png(head)
        if head[:3] == b"GIF" and head[3:6] in (b"87a", b"89a"):
            return _gif(head)
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return _webp(head)
        if head[:2] == b"\xff\xd8":
            return _jpeg(head)
    except (struct.error, IndexError, ValueError):
        return None
    return None


def _valid(w: int, h: int) -> tuple[int, int] | None:
    return (w, h) if w > 0 and h > 0 else None


def _png(b: bytes) -> tuple[int, int] | None:
    if b[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", b[16:24])
    return _valid(w, h)


def _gif(b: bytes) -> tuple[int, int] | None:
    w, h = struct.unpack("<HH", b[6:10])
    return _valid(w, h)


def _webp(b: bytes) -> tuple[int, int] | None:
    chunk = b[12:16]
    if chunk == b"VP8X":
        w = int.from_bytes(b[24:27], "little") + 1
        h = int.from_bytes(b[27:30], "little") + 1
        return _valid(w, h)
    if chunk == b"VP8L":
        if b[20] != 0x2F:
            return None
        bits = int.from_bytes(b[21:25], "little")
        return _valid((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8 ":
        if b[23:26] != b"\x9d\x01\x2a":
            return None
        w, h = struct.unpack("<HH", b[26:30])
        return _valid(w & 0x3FFF, h & 0x3FFF)
    return None


_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg(b: bytes) -> tuple[int, int] | None:
    i = 2
    orientation = 1
    while i + 4 <= len(b):
        if b[i] != 0xFF:
            return None
        marker = b[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = struct.unpack(">H", b[i + 2:i + 4])[0]
        segment = b[i + 4:i + 2 + length]
        if marker == 0xE1 and segment[:6] == b"Exif\x00\x00":
            orientation = _exif_orientation(segment[6:]) or 1
        if marker in _SOF:
            h, w = struct.unpack(">HH", segment[1:5])
            if orientation in (5, 6, 7, 8):
                w, h = h, w
            return _valid(w, h)
        i += 2 + length
    return None


def _exif_orientation(tiff: bytes) -> int | None:
    order = tiff[:2]
    if order == b"II":
        endian = "<"
    elif order == b"MM":
        endian = ">"
    else:
        return None
    ifd = struct.unpack(endian + "I", tiff[4:8])[0]
    count = struct.unpack(endian + "H", tiff[ifd:ifd + 2])[0]
    for n in range(count):
        entry = tiff[ifd + 2 + 12 * n: ifd + 14 + 12 * n]
        tag = struct.unpack(endian + "H", entry[:2])[0]
        if tag == 0x0112:
            return struct.unpack(endian + "H", entry[8:10])[0]
    return None
