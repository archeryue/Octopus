"""Storage for user-uploaded session attachments.

Files live in the session owner's runtime (runtime-providers.md §12):
    <paths(owner).attachments>/<session_id>/<attachment_id>__<sanitized_filename>

— `OCTOPUS_ATTACHMENTS_DIR` (default `~/.octopus/attachments`) before accounts,
`<users_root>/<id>/attachments` for an account. Every account once shared the
install's directory; `migrate_to_owners` moves those files to their owner's
(multi-tenancy.md §6). Filenames keep the original extension (so the agent's
`Read` tool picks the right handler), prefixed with a short unique id so two
uploads of `screenshot.png` don't collide.

The path recorded for an attachment is the one the *runtime* sees — what the
agent's `Read` tool opens, wherever the runtime is — and the server reaches
the file only through the runtime's file operations.

Lifecycle: attachments live as long as their owning session row. When a
session is hard-deleted (`DELETE /api/sessions/{id}`), the per-session
directory is removed too. There's no separate orphan GC — anything
uploaded but never sent gets wiped when its session is deleted.
"""

from __future__ import annotations

import logging
import mimetypes
import posixpath
import re
import uuid
from dataclasses import dataclass
from typing import Any

from .runtime import TenantId, get_runtime

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MB / file
MAX_ATTACHMENTS_PER_MESSAGE = 10

# Strip path separators, NUL, and other control chars from the user-supplied
# filename. We keep the rest (incl. unicode) so the agent sees something
# close to what the user uploaded.
_UNSAFE_CHAR_RE = re.compile(r"[\x00-\x1f\x7f/\\]+")
# `..` segments are removed entirely — collapsing them to `_` would still
# leave a recognisable shape that's easy to misread as path traversal.
_DOTDOT_RE = re.compile(r"\.{2,}")


class AttachmentError(ValueError):
    """Domain error raised by the attachments module.

    The HTTP layer maps these to 400/413 with the message visible to the
    client. Anything raised that isn't an AttachmentError is a bug and
    bubbles up as a 500.
    """


@dataclass(frozen=True)
class AttachmentRecord:
    id: str
    filename: str
    size: int
    mime_type: str
    path: str  # absolute, in the owner's runtime; what the agent's Read tool will open


def attachments_root(tenant: TenantId) -> str:
    """The owner's attachments root, as their runtime sees it."""
    return str(get_runtime().paths(tenant).attachments)


def session_dir(tenant: TenantId, session_id: str) -> str:
    """Per-session subdirectory (not created: a write makes its parents)."""
    if not session_id or "/" in session_id or "\\" in session_id or session_id in (".", ".."):
        # Defensive — session ids are uuid4 hex prefixes, never user input,
        # but a wrong id slipping in shouldn't be able to scribble outside
        # the root.
        raise AttachmentError(f"invalid session_id: {session_id!r}")
    return posixpath.join(attachments_root(tenant), session_id)


def _sanitize_filename(name: str) -> str:
    """Reduce a user-supplied filename to something safe to put on disk.

    Strips path separators / control chars, collapses `..` runs, and caps
    length to 200 chars so the final path stays well under the FS limit
    even after the id prefix and parent dirs.
    """
    cleaned = _UNSAFE_CHAR_RE.sub("_", name or "").strip()
    cleaned = _DOTDOT_RE.sub("_", cleaned)
    cleaned = cleaned.strip("._") or "file"
    if len(cleaned) > 200:
        # Preserve the extension when truncating.
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 16:
            cleaned = stem[: 200 - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:200]
    return cleaned


def _detect_mime(filename: str, declared: str | None) -> str:
    """Trust the client's declared MIME if it looks plausible; otherwise
    fall back to the extension. application/octet-stream as a last resort.
    """
    if declared and "/" in declared and len(declared) < 200:
        return declared
    guess, _ = mimetypes.guess_type(filename)
    return guess or "application/octet-stream"


async def save_upload(
    tenant: TenantId,
    session_id: str,
    filename: str,
    content: bytes,
    declared_mime: str | None = None,
) -> AttachmentRecord:
    """Persist `content` under the session's attachment dir and return its
    metadata. Raises AttachmentError on size cap or empty payload.
    """
    if not content:
        raise AttachmentError("attachment is empty")
    if len(content) > MAX_FILE_BYTES:
        raise AttachmentError(
            f"attachment exceeds {MAX_FILE_BYTES} bytes "
            f"({len(content)} given)"
        )

    sanitized = _sanitize_filename(filename)
    attachment_id = uuid.uuid4().hex[:12]
    # `<id>__<name>` so listing the dir is human-readable AND `id` alone
    # is enough to recover the file (we glob for `<id>__*`).
    dest = posixpath.join(session_dir(tenant, session_id), f"{attachment_id}__{sanitized}")
    await get_runtime().write_file(tenant, dest, content)

    return AttachmentRecord(
        id=attachment_id,
        filename=sanitized,
        size=len(content),
        mime_type=_detect_mime(sanitized, declared_mime),
        path=dest,
    )


def dimensions_of(head: bytes, mime_type: str) -> tuple[int | None, int | None]:
    """An image's displayed width and height from its first bytes, or
    (None, None)."""
    if not mime_type.startswith("image/"):
        return None, None
    from .image_size import dimensions_from_header

    dims = dimensions_from_header(head)
    return dims if dims else (None, None)


async def dimensions(tenant: TenantId, path: str, mime_type: str) -> tuple[int | None, int | None]:
    """An image attachment's displayed width and height, or (None, None) —
    read through the runtime, header only."""
    if not mime_type.startswith("image/"):
        return None, None
    from .image_size import HEADER_BYTES

    try:
        head = await get_runtime().read_file(tenant, path, length=HEADER_BYTES)
    except OSError:
        return None, None
    return dimensions_of(head, mime_type)


async def backfill_dimensions(db: Any) -> int:
    """Record the dimensions of image attachments uploaded before they were
    recorded (chat-scroll.md §5.1). Idempotent: entries that have them are
    skipped, and a file that is gone is left as it is. Returns how many
    messages were updated."""
    updated = 0
    for session_id, seq, attachments in await db.image_attachment_rows():
        tenant = await db.session_owner(session_id)
        changed = False
        for a in attachments:
            if not str(a.get("mime_type", "")).startswith("image/") or a.get("width"):
                continue
            path = await get_path(tenant, session_id, str(a.get("id", "")))
            if path is None:
                continue
            width, height = await dimensions(tenant, path, a["mime_type"])
            if width is not None:
                a["width"], a["height"] = width, height
                changed = True
        if changed:
            await db.set_message_attachments(session_id, seq, attachments)
            updated += 1
    return updated


async def get_path(tenant: TenantId, session_id: str, attachment_id: str) -> str | None:
    """Resolve an attachment id back to its path in the runtime. None if
    the file isn't there (deleted, wrong id, etc.).

    Only the id is needed because the on-disk name is `<id>__<filename>`
    — we glob for the prefix so callers don't need to remember the
    sanitized filename.
    """
    if not attachment_id or "/" in attachment_id or "\\" in attachment_id:
        return None
    if any(ch in attachment_id for ch in "*?["):
        return None  # a glob pattern, not an id
    try:
        d = session_dir(tenant, session_id)
    except AttachmentError:
        return None
    rt = get_runtime()
    for match in await rt.glob(tenant, d, f"{attachment_id}__*"):
        st = await rt.stat(tenant, match)
        if st is not None and st.kind == "file":
            return match
    return None


async def get_path_with_fork_fallback(
    tenant: TenantId, session_ids: list[str], attachment_id: str
) -> str | None:
    """Resolve an attachment id, trying each session id in order
    (session-rewind.md §5.1 step 5.2). A fork copies only attachment
    *metadata*, not files — so at read time we fall back from the fork's own
    dir to its `forked_from_session_id` ancestors. `session_ids` should be
    `[this_session, *ancestor_chain]`, all one owner's."""
    for sid in session_ids:
        p = await get_path(tenant, sid, attachment_id)
        if p is not None:
            return p
    return None


async def blit_attachment(tenant: TenantId, dest_session_id: str, src_path: str) -> None:
    """Copy `src_path` into `dest_session_id`'s own attachment dir, preserving
    the `<id>__<filename>` on-disk name (session-rewind.md §5.5). Used on
    parent-delete to materialize files a descendant fork only referenced by
    metadata, before the parent's dir is removed. No-op if already present."""
    try:
        dest = posixpath.join(session_dir(tenant, dest_session_id), posixpath.basename(src_path))
        rt = get_runtime()
        if await rt.stat(tenant, dest) is None:
            await rt.copy(tenant, src_path, dest)
    except (OSError, AttachmentError):
        # Best-effort: a failed blit must not block the parent delete.
        logger.warning("could not copy attachment %s to %s", src_path, dest_session_id, exc_info=True)


async def delete_session_attachments(tenant: TenantId, session_id: str) -> None:
    """Wipe the session's attachment dir. No-op if missing.

    Called from session_manager.delete_session. Best-effort: a failed
    removal shouldn't block the session delete itself, so it is logged.
    """
    try:
        await get_runtime().remove(tenant, session_dir(tenant, session_id), recursive=True)
    except (OSError, AttachmentError):
        logger.warning("could not remove the attachments of %s", session_id, exc_info=True)
