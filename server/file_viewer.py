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
  - Oversized files: 2 MiB cap returns FileTooLarge so the caller can
    surface a clear error instead of streaming a 1 GB log into the
    browser modal.
  - Unsupported / hostile types: extension allowlist of the formats
    the modal can actually render (markdown, plain text, code, images,
    pdf). Anything else is rejected before bytes leave the disk.
"""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import PurePosixPath

from .runtime import TenantId, get_runtime

# Hard cap. PDFs and screenshots are the realistic ceiling; 2 MiB
# comfortably covers both without letting the model surface multi-MB
# log files that would freeze the browser.
MAX_FILE_BYTES = 2 * 1024 * 1024


# Extension → semantic kind the frontend renderer dispatches on.
# Keys are lowercase, with the leading dot.
EXT_KINDS: dict[str, str] = {
    # Markdown
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdx": "markdown",
    # Images
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".bmp": "image",
    ".avif": "image",
    # PDF
    ".pdf": "pdf",
    # Code (rendered with syntax highlighting)
    ".py": "code",
    ".pyi": "code",
    ".js": "code",
    ".jsx": "code",
    ".ts": "code",
    ".tsx": "code",
    ".mjs": "code",
    ".cjs": "code",
    ".rs": "code",
    ".go": "code",
    ".java": "code",
    ".kt": "code",
    ".c": "code",
    ".h": "code",
    ".cpp": "code",
    ".hpp": "code",
    ".cs": "code",
    ".rb": "code",
    ".php": "code",
    ".swift": "code",
    ".scala": "code",
    ".sh": "code",
    ".bash": "code",
    ".zsh": "code",
    ".sql": "code",
    ".html": "code",
    ".css": "code",
    ".scss": "code",
    ".less": "code",
    ".vue": "code",
    ".lua": "code",
    ".r": "code",
    ".dart": "code",
    ".toml": "code",
    ".yaml": "code",
    ".yml": "code",
    ".json": "code",
    ".xml": "code",
    ".ini": "code",
    ".env": "code",
    ".dockerfile": "code",
    ".tf": "code",
    # Plain text
    ".txt": "text",
    ".log": "text",
    ".csv": "text",
    ".tsv": "text",
}


# Files whose *name* (case-insensitive, no extension) we also want
# to render. Treated as code-with-no-language.
ALLOWLISTED_BARE_NAMES = {
    "dockerfile",
    "makefile",
    "readme",
    "license",
    "notice",
    "changelog",
    "authors",
    ".gitignore",
    ".dockerignore",
    ".editorconfig",
    ".prettierrc",
    ".eslintrc",
}


class FileViewerError(Exception):
    """Base. Each subclass maps to a distinct HTTP status."""


class PathRejected(FileViewerError):
    """Path is outside working_dir, or otherwise malformed."""


class FileNotFound(FileViewerError):
    """Resolved path does not point at a regular file."""


class FileTooLarge(FileViewerError):
    """File exceeds MAX_FILE_BYTES."""


class UnsupportedType(FileViewerError):
    """Extension is not in the allowlist."""


@dataclass(frozen=True)
class ResolvedFile:
    """Validated, ready-to-serve descriptor.

    `kind` is the renderer hint the frontend uses to pick its
    component (markdown / image / pdf / code / text). `mime_type`
    is the Content-Type for the HTTP response.
    """

    abs_path: PurePosixPath  # in the owner's runtime
    relative_path: str
    kind: str
    mime_type: str
    size: int


def _classify(path: PurePosixPath) -> str:
    suffix = path.suffix.lower()
    if suffix in EXT_KINDS:
        return EXT_KINDS[suffix]
    if path.name.lower() in ALLOWLISTED_BARE_NAMES:
        return "code"
    raise UnsupportedType(
        f"Unsupported file type: {path.name!r}. "
        "The viewer renders markdown, code, images, PDFs, and plain text."
    )


def _mime_for(path: PurePosixPath, kind: str) -> str:
    # mimetypes covers the common ones; we override only where its
    # default is wrong for what the browser wants.
    if kind == "markdown":
        return "text/markdown; charset=utf-8"
    if kind == "pdf":
        return "application/pdf"
    if kind == "image":
        guessed, _ = mimetypes.guess_type(path.name)
        if guessed:
            return guessed
        # SVG is sometimes missed depending on the platform mimetypes DB.
        if path.suffix.lower() == ".svg":
            return "image/svg+xml"
        return "application/octet-stream"
    if kind == "code" or kind == "text":
        # Always text/plain so the browser never tries to execute or
        # download. Charset matters — files are read as UTF-8.
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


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

    if st.size > MAX_FILE_BYTES:
        raise FileTooLarge(
            f"File is {st.size} bytes; viewer limit is {MAX_FILE_BYTES} bytes"
        )

    kind = _classify(resolved)
    mime = _mime_for(resolved, kind)
    rel = str(resolved.relative_to(root))

    return ResolvedFile(
        abs_path=resolved,
        relative_path=rel,
        kind=kind,
        mime_type=mime,
        size=st.size,
    )
