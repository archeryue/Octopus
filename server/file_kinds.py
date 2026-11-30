"""What a file is, for showing it: its renderer kind, the Content-Type it is
served as, whether it can be rendered in the page, and whether it may be
answered inline (apps-in-the-conversation.md §3).

One table for every file the conversation shows — a `/showme` path, an
upload, an artifact — so a `.md` is markdown and an `.html` is inert text
wherever it comes from. Pure functions of a file's *name* (and size): what is
in the bytes is never trusted to decide how the browser treats them.
"""

from __future__ import annotations

import mimetypes
from pathlib import PurePosixPath

from .models import FileMeta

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


# Every image extension above, by its type — written out rather than asked of
# `mimetypes`, whose database differs by platform (no `.webp` on some, no
# `.svg` on others), and a type decides whether an answer may be inline.
IMAGE_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
}

# Text-like files are put into the page whole; past this they are offered as
# a download instead of freezing the tab. Images and PDFs are drawn by the
# browser itself, so their size is not a rendering problem.
RENDER_LIMIT_BYTES = 2 * 1024 * 1024

_TEXT_KINDS = frozenset({"markdown", "code", "text"})

# Answered `inline` when asked to be shown: types a browser *displays* and
# cannot run as a page on our origin. SVG is an image to an `<img>` but a
# document — with script — when navigated to, so it is not here; nor is
# anything text-like, which reaches the viewer through `fetch` (where the
# disposition does not matter) and must never be navigable as HTML.
INLINE_SAFE_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/avif",
    "application/pdf",
})


def kind_of(name: str) -> str:
    """The renderer kind for a file called `name`; `file` for one the viewer
    cannot render (it is still shown — as a download card)."""
    path = PurePosixPath(name)
    kind = EXT_KINDS.get(path.suffix.lower())
    if kind is not None:
        return kind
    if path.name.lower() in ALLOWLISTED_BARE_NAMES:
        return "code"
    return "file"


def mime_for(name: str, kind: str) -> str:
    """The Content-Type `name` is served as. Every text-like kind is
    `text/plain`, so the browser never executes or sniffs it."""
    if kind == "markdown":
        return "text/markdown; charset=utf-8"
    if kind in ("code", "text"):
        return "text/plain; charset=utf-8"
    if kind == "pdf":
        return "application/pdf"
    if kind == "image":
        return IMAGE_TYPES[PurePosixPath(name).suffix.lower()]
    # An unrenderable file is only ever downloaded; its real type is what a
    # "Save as" wants, and `attachment` keeps it from being shown.
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def renderable(kind: str, size: int) -> bool:
    """Whether the viewer can draw it, or should offer it as a download."""
    if kind == "file":
        return False
    return not (kind in _TEXT_KINDS and size > RENDER_LIMIT_BYTES)


def disposition_for(mime_type: str, *, download: bool) -> str:
    """`inline` only when the request is to show it and the type is safe to
    show on our origin; `attachment` otherwise."""
    if download:
        return "attachment"
    base = mime_type.split(";", 1)[0].strip().lower()
    return "inline" if base in INLINE_SAFE_TYPES else "attachment"


def describe(path: str, name: str, size: int) -> FileMeta:
    """The viewer's `FileMeta` for a file called `name` of `size` bytes — one
    constructor for every source (a working-dir file, an upload, an artifact),
    so the answer cannot drift between them."""
    kind = kind_of(name)
    mime = mime_for(name, kind)
    return FileMeta(
        path=path,
        name=name,
        kind=kind,
        mime_type=mime,
        size=size,
        renderable=renderable(kind, size),
        inline=disposition_for(mime, download=False) == "inline",
    )
