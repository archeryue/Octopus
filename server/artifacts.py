"""Artifacts (docs/plans/apps-in-the-conversation.md §6): a named reference to
a file a conversation produced or received.

**A reference, not a copy** (§11.1). The row names the file; the file is the
truth about everything else. Opening an artifact shows what is on disk *now*,
and an artifact whose file has gone says so rather than showing a copy that
has drifted from it. So nothing here stores a size or a modification time —
`describe` reads them from the owner's runtime every time.

Three ways one is made (§6.3), one origin each:

  * ``agent`` — `mcp__artifacts__publish(path, title?)` from a turn;
  * ``user``  — "Save as artifact" on a file the viewer opened;
  * ``upload`` — every file the user sends (§6.2), recorded in the request that
    saves it, and backfilled once for the uploads an install already had.

A reference is **re-checked on every read** (§6.4): a working-directory file is
confined to its session's working directory again, symlinks resolved on the
runtime, exactly as the file viewer confines a path; an upload is looked up by
its attachment id again. A symlink swapped in after publishing therefore
cannot point an artifact outside what its session may show.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .attachments import get_path
from .file_kinds import describe as describe_file
from .file_kinds import kind_of, mime_for
from .file_viewer import FileNotFound, FileViewerError, resolve_safe_path
from .runtime import TenantId, get_runtime

if TYPE_CHECKING:
    from .database import Database
    from .session_manager import SessionManager

logger = logging.getLogger(__name__)

ORIGINS = ("agent", "upload", "user")

#: The bundled application that shows them (§6.6) — `apps/artifacts/`.
APP_SLUG = "artifacts"

# What the Artifacts app renders differently from the viewer's kinds: a page
# (in a frame with no access to Octopus) and a table. The rest are
# `file_kinds.kind_of`'s.
_EXTRA_KINDS = {".html": "html", ".htm": "html", ".csv": "table", ".tsv": "table"}


class ArtifactError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def artifact_kind(name: str) -> str:
    """`markdown | code | text | image | pdf | html | table | file`, from the
    name, decided when the artifact is published (§6.2)."""
    ext = posixpath.splitext(name.lower())[1]
    return _EXTRA_KINDS.get(ext) or kind_of(name)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def file_name(row: dict[str, Any]) -> str:
    """The name a person knows the file by: an upload's own name (on disk it
    is `<id>__<name>`), else the file's."""
    base = posixpath.basename(row["path"])
    if row["origin"] == "upload" and "__" in base:
        return base.split("__", 1)[1]
    return base


def display_path(row: dict[str, Any]) -> str:
    """Where the file is, as the conversation knows it: relative to the
    session's working directory when it is inside it, the upload's name for
    an upload."""
    if row["origin"] == "upload":
        return file_name(row)
    wd = (row.get("working_dir") or "").rstrip("/")
    if wd and row["path"].startswith(wd + "/"):
        return row["path"][len(wd) + 1 :]
    return row["path"]


async def publish(
    db: Database,
    *,
    session: dict[str, Any],
    path: str,
    title: str | None,
    origin: str,
) -> dict[str, Any]:
    """Make (or retitle) the artifact for `path` in `session`.

    `session` is the session's row as the caller already checked it belongs
    to the account: `id`, `user_id`, `agent_id`, `working_dir`. The path is
    resolved against the working directory and confined to it on the owner's
    runtime — the file viewer's rule, so an agent can publish exactly what
    the user could open with `/showme`, and nothing else.
    """
    if origin not in ("agent", "user"):
        raise ValueError(f"publish is for agent and user artifacts, not {origin!r}")
    owner: TenantId = session.get("user_id")
    try:
        resolved = await resolve_safe_path(owner, session["working_dir"], path)
    except FileNotFound as e:
        raise ArtifactError(str(e), status_code=404) from None
    except FileViewerError as e:
        raise ArtifactError(str(e), status_code=422) from None
    name = resolved.abs_path.name
    kind = artifact_kind(name)
    return await db.upsert_artifact(
        artifact_id=uuid.uuid4().hex[:12],
        user_id=owner,
        session_id=session["id"],
        agent_id=session.get("agent_id"),
        origin=origin,
        title=(title or "").strip()[:200] or name,
        path=str(resolved.abs_path),
        kind=kind,
        mime_type=mime_for(name, kind_of(name)),
        attachment_id=None,
        now=_now(),
    )


async def record_upload(
    db: Database,
    *,
    owner: TenantId,
    session_id: str,
    agent_id: str | None,
    attachment_id: str,
    filename: str,
    path: str,
    when: str | None = None,
) -> dict[str, Any]:
    """The artifact every upload is (§6.2), pointing at the stored file."""
    kind = artifact_kind(filename)
    return await db.upsert_artifact(
        artifact_id=uuid.uuid4().hex[:12],
        user_id=owner,
        session_id=session_id,
        agent_id=agent_id,
        origin="upload",
        title=filename[:200],
        path=path,
        kind=kind,
        mime_type=mime_for(filename, kind_of(filename)),
        attachment_id=attachment_id,
        now=when or _now(),
    )


async def locate(row: dict[str, Any]) -> str | None:
    """The file an artifact names, re-checked now (§6.4), or None when it is
    gone — or no longer where its session may show it."""
    owner: TenantId = row.get("user_id")
    if row["origin"] == "upload":
        found = await get_path(owner, row["session_id"], row.get("attachment_id") or "")
        return found if found == row["path"] else None
    if not row.get("working_dir"):
        return None
    try:
        resolved = await resolve_safe_path(owner, row["working_dir"], row["path"])
    except FileViewerError:
        return None
    return str(resolved.abs_path)


async def describe(row: dict[str, Any]) -> dict[str, Any]:
    """The row as the API shows it, with what the file says about itself
    right now."""
    path = await locate(row)
    st = await get_runtime().stat(row.get("user_id"), path) if path else None
    name = file_name(row)
    present = st is not None and st.kind == "file"
    meta = describe_file(name, name, st.size if present and st else 0)
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "session_name": row.get("session_name"),
        "agent_id": row.get("agent_id"),
        "agent_name": row.get("agent_name"),
        "origin": row["origin"],
        "title": row["title"],
        "name": name,
        "path": display_path(row),
        "kind": row["kind"],
        "mime_type": row["mime_type"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "exists": present,
        "size": st.size if present and st else None,
        "modified_at": (
            datetime.fromtimestamp(st.mtime, UTC).isoformat() if present and st else None
        ),
        "renderable": present and meta.renderable,
    }


async def announce(session_mgr: SessionManager, row: dict[str, Any]) -> dict[str, Any]:
    """Tell the owner's browsers an artifact was made or written again
    (app-tools-and-cards.md §7.1): `artifact_saved`, carrying what `describe`
    says now, so a card already on screen redraws its "missing" / "edited"
    state without asking. Returns the description, for the caller's answer."""
    described = await describe(row)
    await session_mgr._broadcast(
        {"type": "artifact_saved", "session_id": row["session_id"], "artifact": described},
        user_id=row.get("user_id"),
    )
    return described


async def describe_all(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list(await asyncio.gather(*(describe(r) for r in rows)))


async def app_link(db: Database, row: dict[str, Any]) -> dict[str, Any] | None:
    """The card a published artifact is shown as (§6.5): a link to it in the
    account's Artifacts app. None when the account has no live Artifacts app
    (archived, or an install that no longer ships it) — the card then says
    the artifact was published without offering to open it."""
    apps = await db.load_applications(user_id=row.get("user_id"))
    app = next((a for a in apps if a.get("bundled") == APP_SLUG), None)
    if app is None:
        return None
    return {
        "app": app["id"],
        "target": f"#/a/{row['id']}",
        "title": row["title"],
        "subtitle": app["name"],
    }


async def backfill_uploads(db: Database) -> int:
    """Make an artifact of every upload an install already had (§6.2), from
    the attachment metadata in each session's history. Idempotent — an upload
    that is already an artifact is left as it is — but walks every transcript,
    so the caller runs it once (a `history_state` stamp). Returns how many it
    made."""
    made = 0
    for session_id, owner, _seq, attachments, created_at in await db.attachment_rows():
        existing = {
            a["attachment_id"]
            for a in await db.list_artifacts(user_id=owner, session_id=session_id)
            if a["origin"] == "upload"
        }
        record = await db.session_record(session_id, owner)
        agent_id = record.get("agent_id") if record else None
        for a in attachments:
            attachment_id = str(a.get("id") or "")
            if not attachment_id or attachment_id in existing:
                continue
            path = await get_path(owner, session_id, attachment_id)
            if path is None:
                continue  # the file is gone; there is nothing to refer to
            filename = str(a.get("filename") or posixpath.basename(path).split("__", 1)[-1])
            await record_upload(
                db,
                owner=owner,
                session_id=session_id,
                agent_id=agent_id,
                attachment_id=attachment_id,
                filename=filename,
                path=path,
                when=created_at,
            )
            existing.add(attachment_id)
            made += 1
    return made
