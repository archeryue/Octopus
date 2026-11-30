"""Serving a file that lives in a runtime.

The attachment, file-viewer and application routes once answered with
`FileResponse`, which opens a path on this process's disk. Their files are on
the owner's runtime's (runtime-providers.md §12) and are read through it, so
what `FileResponse` did for them is here: stream in chunks rather than hold the
file, answer a single `Range` (a `<video>` seeks with one), honour `HEAD`, and
name the file for "Save As".
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from email.utils import formatdate
from typing import Protocol
from urllib.parse import quote

from fastapi import HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse

from ..runtime import FileStat, TenantId, get_runtime

CHUNK_BYTES = 1024 * 1024


class FileReader(Protocol):
    """The two reads a response needs. The owner's runtime by default; a
    bundled application's files are read from the install instead
    (`bundled_apps.InstallFiles`)."""

    async def stat(self, tenant: TenantId, path: str) -> FileStat | None: ...

    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes: ...

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# For an image answered inline: nothing may load or run, the image itself
# aside (a browser's image document styles itself inline).
IMAGE_CSP = "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"


def content_disposition(name: str, disposition: str = "attachment") -> str:
    """`attachment; filename=…` as Starlette's `FileResponse` writes it: the
    plain name when it is plain ASCII, RFC 5987 `filename*` otherwise."""
    quoted = quote(name)
    if quoted != name:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{name}"'


def _byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The one range `header` asks for, as inclusive `(start, end)`; None for
    no usable header (the whole file is sent, as RFC 9110 allows for a
    multi-range or malformed one). Raises 416 for a range past the end."""
    if not header:
        return None
    m = _RANGE_RE.match(header.strip())
    if m is None or (not m.group(1) and not m.group(2)):
        return None
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # a suffix: the last N bytes
        start, end = max(size - int(m.group(2)), 0), size - 1
    end = min(end, size - 1)
    if start >= size or start > end:
        raise HTTPException(
            status.HTTP_416_RANGE_NOT_SATISFIABLE,
            "Range not satisfiable",
            headers={"Content-Range": f"bytes */{size}"},
        )
    return start, end


async def _chunks(
    tenant: TenantId, path: str, start: int, length: int, files: FileReader | None
) -> AsyncIterator[bytes]:
    rt = files if files is not None else get_runtime()
    offset, left = start, length
    while left > 0:
        data = await rt.read_file(tenant, path, offset=offset, length=min(CHUNK_BYTES, left))
        if not data:
            return  # shrank under us: send what there was
        yield data
        offset += len(data)
        left -= len(data)


async def runtime_file_response(
    request: Request,
    tenant: TenantId,
    path: str,
    *,
    media_type: str,
    stat: FileStat | None = None,
    filename: str | None = None,
    disposition: str = "attachment",
    headers: dict[str, str] | None = None,
    files: FileReader | None = None,
) -> Response:
    """The file at `path` in `tenant`'s runtime, as `FileResponse` would have
    sent it from this disk. 404 when it is not a file.

    With a `filename` it is served *as a file* — a user's upload, a
    working-directory file — rather than as a page of an app: it carries
    `Content-Disposition` (`disposition`, which the caller decides with
    `file_kinds.disposition_for`) and `nosniff`, so the browser treats it as
    exactly the type it was given. An image shown inline also gets a sandbox
    CSP, so even navigated to directly it is an inert document. (Not a PDF:
    a `sandbox` policy stops Chrome's viewer from drawing it at all.)"""
    st = stat if stat is not None else await (files or get_runtime()).stat(tenant, path)
    if st is None or st.kind != "file":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    out = {
        "Accept-Ranges": "bytes",
        "Last-Modified": formatdate(st.mtime, usegmt=True),
        **(headers or {}),
    }
    if filename is not None:
        out["Content-Disposition"] = content_disposition(filename, disposition)
        out["X-Content-Type-Options"] = "nosniff"
        if disposition == "inline" and media_type.startswith("image/"):
            out["Content-Security-Policy"] = IMAGE_CSP
    rng = _byte_range(request.headers.get("range"), st.size)
    start, end = rng if rng is not None else (0, st.size - 1)
    length = max(end - start + 1, 0)
    out["Content-Length"] = str(length)
    code = status.HTTP_200_OK
    if rng is not None:
        code = status.HTTP_206_PARTIAL_CONTENT
        out["Content-Range"] = f"bytes {start}-{end}/{st.size}"
    if request.method == "HEAD":
        return Response(status_code=code, media_type=media_type, headers=out)
    return StreamingResponse(
        _chunks(tenant, path, start, length, files),
        status_code=code,
        media_type=media_type,
        headers=out,
    )
