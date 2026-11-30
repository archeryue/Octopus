"""Shared sandboxing + mime detection for the in-app file viewer.

The viewer lets the user open a file from the session's working_dir in a
browser modal via `/showme`. The endpoint funnels through
`resolve_safe_path` so the security model is single-sourced.

Threats addressed:
  - Path traversal (../../etc/passwd): realpath + containment gate, on
    the runtime's disk — the session's files are wherever its owner's
    runtime keeps them, so a check against this process's disk is decoration.
  - Symlink escape: a symlink under working_dir pointing outside is
    rejected after resolution.
  - Hostile types: what a file *is* comes from `file_kinds`, which serves
    every text-like format as `text/plain` and decides which answers may be
    inline (apps-in-the-conversation.md §3.3) — an `.html` or `.svg` in the
    working directory never runs on Octopus's origin.

A file the viewer cannot render, or a text file too large to render, is
still *resolved*: the viewer shows it as a download card rather than refusing
it, so opening a file is never an error just because of its type or size.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from .file_kinds import kind_of, mime_for, renderable
from .runtime import TenantId, get_runtime


class FileViewerError(Exception):
    """Base. Each subclass maps to a distinct HTTP status."""


class PathRejected(FileViewerError):
    """Path is outside working_dir, or otherwise malformed."""


class FileNotFound(FileViewerError):
    """Resolved path does not point at a regular file."""


@dataclass(frozen=True)
class ResolvedFile:
    """Validated, ready-to-serve descriptor.

    `kind` is the renderer hint the frontend uses to pick its
    component (markdown / image / pdf / code / text, or `file` for one it
    cannot render); `renderable` is False for `file` and for text too large to
    put in the page. `mime_type` is the Content-Type for the HTTP response.
    """

    abs_path: PurePosixPath  # in the owner's runtime
    relative_path: str
    kind: str
    mime_type: str
    size: int
    renderable: bool


async def resolve_safe_path(
    tenant: TenantId, working_dir: str, requested: str
) -> ResolvedFile:
    """Validate `requested` against `working_dir` in the tenant's runtime.
    Raises on rejection.

    `requested` may be absolute or relative. Either way, after
    resolution it must live under `working_dir` (also resolved, so
    symlinked roots work). Trailing whitespace, leading `~`, and
    bare empty strings are rejected up front — they're almost always
    a typo, not a deliberate request.
    """
    if not requested or not requested.strip():
        raise PathRejected("Empty path")

    cleaned = requested.strip()
    # No tilde expansion — we sandbox to working_dir, full stop.
    if cleaned.startswith("~"):
        raise PathRejected("Tilde paths are not allowed; use a working-dir-relative path")
    if "\x00" in cleaned:
        raise PathRejected("Path contains a NUL byte")

    rt = get_runtime()
    try:
        root = PurePosixPath(await rt.realpath(tenant, working_dir))
    except ValueError:
        raise PathRejected(f"Working directory is not absolute: {working_dir}") from None
    root_stat = await rt.stat(tenant, str(root))
    if root_stat is None or root_stat.kind != "dir":
        raise PathRejected(f"Working directory does not exist: {working_dir}")

    candidate = PurePosixPath(cleaned)
    if not candidate.is_absolute():
        candidate = root / candidate

    # Resolve symlinks even if the final component doesn't exist, so we can
    # surface "not found" cleanly below rather than as a confusing
    # path-rejected error.
    resolved = PurePosixPath(await rt.realpath(tenant, str(candidate)))

    if not (resolved == root or resolved.is_relative_to(root)):
        raise PathRejected(f"Path escapes working directory: {requested!r}")

    st = await rt.stat(tenant, str(resolved))
    if st is None:
        raise FileNotFound(f"File not found: {requested!r}")
    if st.kind != "file":
        raise FileNotFound(f"Not a regular file: {requested!r}")

    kind = kind_of(resolved.name)
    rel = str(resolved.relative_to(root))

    return ResolvedFile(
        abs_path=resolved,
        relative_path=rel,
        kind=kind,
        mime_type=mime_for(resolved.name, kind),
        size=st.size,
        renderable=renderable(kind, st.size),
    )
