"""Artifacts (docs/plans/apps-in-the-conversation.md §6): a named reference to
a file a conversation produced or received.

**A reference, not a copy** (§11.1). The row names the file; the file is the
truth about everything else. Opening an artifact shows what is on disk *now*,
and an artifact whose file has gone says so rather than showing a copy that
has drifted from it. So nothing here stores a size or a modification time —
`describe` reads them from the owner's runtime every time.

Three ways one is made (§6.3), one origin each:

  * ``agent`` — `octox artifacts publish <path> [--title]` from a turn;
  * ``user``  — "Save as artifact" on a file the viewer opened;
  * ``upload`` — every file the user sends (§6.2), recorded in the request that
    saves it, and backfilled once for the uploads an install already had.

A reference is **re-checked on every read** (§6.4): a working-directory file is
confined to its session's working directory again, symlinks resolved on the
runtime, exactly as the file viewer confines a path; an upload is looked up by
its attachment id again. A symlink swapped in after publishing therefore
cannot point an artifact outside what its session may show.

**Versions** (artifacts-gallery-and-versions.md §3): the working file stays the
truth for what an artifact opens to, and each publish that changes its bytes
keeps a numbered snapshot of them — in the account's attachment store, under
`.artifacts/<id>/` — so what the agent changed can be seen, compared and put
back. An upload's one version is the upload itself. **Thumbnails** (§4) of a
raster image are made here, once, with Pillow, and kept beside the versions.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import posixpath
import uuid
import warnings
import weakref
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from .attachments import attachments_root, get_path
from .file_kinds import describe as describe_file
from .file_kinds import kind_of, mime_for
from .file_viewer import FileNotFound, FileViewerError, resolve_safe_path
from .runtime import FileStat, TenantId, get_runtime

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

# Versions (§3.2): a snapshot is kept for a file up to this size, and the
# newest this-many versions of an artifact keep their bytes. Constants, not
# settings — nobody has asked to tune them.
SNAPSHOT_MAX_BYTES = 25 * 1024 * 1024
KEEP_VERSIONS = 20
# A page renders in the Artifacts app's sandboxed frame up to this size; the
# file viewer's 2 MB is its limit for text it renders itself (§5.3).
HTML_RENDER_LIMIT_BYTES = 25 * 1024 * 1024

# Thumbnails (§4).
# Two widths: a gallery tile (≈240 CSS px at 2×) and the conversation's card
# (≈450 CSS px at 2×). A thumbnail is at most this on its longer side.
THUMB_SIZES = (480, 960)
THUMB_PX = THUMB_SIZES[0]
THUMB_SOURCE_MAX_BYTES = 40 * 1024 * 1024
# Decoded pixels a thumbnail may start from — a bound on a decompression bomb
# (a small file that decodes to gigabytes), checked before decoding.
THUMB_MAX_PIXELS = 100_000_000
RASTER_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})
# At most this many thumbnails decoded at once: each is CPU and memory on the
# server, and a gallery asks for a screenful together. One semaphore per
# event loop — one made at import would bind to whichever loop used it first.
_THUMB_SLOTS = 2
_thumb_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _thumb_slots.get(loop)
    if sem is None:
        sem = _thumb_slots[loop] = asyncio.Semaphore(_THUMB_SLOTS)
    return sem

_HASH_CHUNK = 4 * 1024 * 1024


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


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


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
    row = await db.upsert_artifact(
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
    await keep_version(db, row, origin=origin)
    return await _reread(db, row)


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
    """The artifact every upload is (§6.2), pointing at the stored file, with
    its one version (artifacts-gallery-and-versions.md §3.1).

    Dated by `when` — the backfill's date for an upload it found (§6) — or
    now, for one being sent."""
    when = when or _now()
    kind = artifact_kind(filename)
    row = await db.upsert_artifact(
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
        now=when,
    )
    await keep_version(db, row, origin="upload", when=when)
    return await _reread(db, row)


async def _file_time(owner: TenantId, path: str) -> str | None:
    """When a file was written, for an upload whose message is older than
    message times (§6): the moment it was written is the moment it was sent."""
    st = await get_runtime().stat(owner, path)
    return _iso(st.mtime) if st is not None else None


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
    renderable = present and meta.renderable
    if present and st is not None and row["kind"] == "html":
        renderable = st.size <= HTML_RENDER_LIMIT_BYTES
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
        "renderable": renderable,
        "version": row.get("version") or 0,
        "versions": row.get("versions") or 0,
        "edited": present and st is not None and _edited(row, st),
        "thumbnail": thumbnail_key(name, st) if present and st is not None else None,
    }


def _edited(row: dict[str, Any], st: FileStat) -> bool:
    """Whether the working file was written after its newest version was kept
    (§3.2) — exact, from the size and time recorded with that version. An
    upload is never edited; an artifact with no version yet has nothing to
    differ from."""
    if row["origin"] == "upload" or not row.get("version"):
        return False
    return st.size != row.get("version_size") or abs(st.mtime - (row.get("version_mtime") or 0)) > 1e-3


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
                when=created_at or await _file_time(owner, path),
            )
            existing.add(attachment_id)
            made += 1
    return made


async def _reread(db: Database, row: dict[str, Any]) -> dict[str, Any]:
    """The row again, with the version columns a write just changed."""
    fresh = await db.get_artifact(row["id"], None)
    return fresh if fresh is not None else row


# ------------------------------------------------------------------ versions


def store_dir(owner: TenantId, artifact_id: str) -> str:
    """Where an artifact's versions and thumbnails live (§3.3): inside the
    account's attachment store, beside the per-session upload directories. A
    session id is twelve hex characters, so `.artifacts` is never one."""
    if not artifact_id or not artifact_id.isalnum():
        raise ArtifactError(f"not an artifact id: {artifact_id!r}", status_code=404)
    return posixpath.join(attachments_root(owner), ".artifacts", artifact_id)


async def _hash(owner: TenantId, path: str, size: int) -> str:
    """SHA-256 of a file on the owner's runtime, read in chunks so a large one
    never sits in memory whole."""
    rt = get_runtime()
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        chunk = await rt.read_file(owner, path, offset=offset, length=_HASH_CHUNK)
        if not chunk:
            break
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()


async def keep_version(
    db: Database, row: dict[str, Any], *, origin: str, when: str | None = None
) -> int | None:
    """Keep what the artifact's file is now as its next version, unless the
    newest version already has these bytes (§3.1). Returns the newest
    version's number, or None when the file is gone.

    For a working-directory file the bytes are copied into the store *first*
    and the copy is what gets hashed, so an agent still writing the file
    cannot make the hash and the kept bytes disagree. An upload's version is
    the upload itself — it never changes, so it is never copied."""
    owner: TenantId = row.get("user_id")
    rt = get_runtime()
    path = await locate(row)
    st = await rt.stat(owner, path) if path else None
    if path is None or st is None or st.kind != "file":
        return None
    versions = await db.list_artifact_versions(row["id"])
    newest = versions[0] if versions else None
    when = when or _now()

    if row["origin"] == "upload":
        if newest is not None:
            return int(newest["n"])
        digest = await _hash(owner, path, st.size)
        return await db.add_artifact_version(
            artifact_id=row["id"], user_id=owner, origin="upload", sha256=digest,
            size=st.size, mtime=st.mtime, stored_path=path, created_at=when,
        )

    store = store_dir(owner, row["id"])
    staged = posixpath.join(store, f".incoming-{uuid.uuid4().hex}")
    try:
        return await _keep_snapshot(db, row, owner, path, st, newest, origin, when, store, staged)
    finally:
        # Whatever happened, this call's copy does not stay behind: a kept one
        # was renamed away from its staging name, so this finds only a
        # leftover — and only its own, never a concurrent publish's.
        if await rt.stat(owner, staged) is not None:
            await rt.remove(owner, staged)


async def _keep_snapshot(
    db: Database,
    row: dict[str, Any],
    owner: TenantId,
    path: str,
    st: FileStat,
    newest: dict[str, Any] | None,
    origin: str,
    when: str,
    store: str,
    staged: str,
) -> int:
    rt = get_runtime()
    snapshot = st.size <= SNAPSHOT_MAX_BYTES
    if snapshot:
        await rt.copy(owner, path, staged)
        kept = await rt.stat(owner, staged)
        size = kept.size if kept else st.size
        digest = await _hash(owner, staged, size)
    else:
        size = st.size
        digest = await _hash(owner, path, size)

    if newest is not None and newest["sha256"] == digest:
        # The same bytes: no new version. Its recorded stat follows the file,
        # so a file only touched (written again unchanged) is not "edited".
        await db.set_artifact_version_stat(row["id"], int(newest["n"]), size, st.mtime)
        return int(newest["n"])

    n = await db.add_artifact_version(
        artifact_id=row["id"], user_id=owner, origin=origin, sha256=digest,
        size=size, mtime=st.mtime, stored_path=None, created_at=when,
    )
    if snapshot:
        final = posixpath.join(store, f"v{n}__{file_name(row)}")
        await rt.rename(owner, staged, final)
        await db.set_artifact_version_path(row["id"], n, final)
    await _age_out(db, owner, row["id"])
    return n


async def _age_out(db: Database, owner: TenantId, artifact_id: str) -> None:
    """Drop the bytes of every version older than the newest KEEP_VERSIONS
    (§3.2). The rows stay, so numbering and the history of when stay whole."""
    rt = get_runtime()
    store = store_dir(owner, artifact_id)
    for v in (await db.list_artifact_versions(artifact_id))[KEEP_VERSIONS:]:
        stored = v.get("stored_path")
        if not stored or v["origin"] == "upload" or not stored.startswith(store + "/"):
            continue
        await rt.remove(owner, stored)
        for old in await rt.glob(owner, store, f"vthumb-{v['n']}-*"):
            await rt.remove(owner, old)
        await db.set_artifact_version_path(artifact_id, int(v["n"]), None)


async def version_path(row: dict[str, Any], version: dict[str, Any]) -> str | None:
    """Where a version's bytes are, re-checked on this read as a working file
    is (§6.4 of the first plan): a snapshot must be inside the artifact's own
    store, an upload's must still be its attachment. None when they were not
    kept, or are gone."""
    stored = version.get("stored_path")
    if not stored:
        return None
    owner: TenantId = row.get("user_id")
    rt = get_runtime()
    if version["origin"] == "upload":
        found = await get_path(owner, row["session_id"], row.get("attachment_id") or "")
        return found if found == stored else None
    store = await rt.realpath(owner, store_dir(owner, row["id"]))
    real = await rt.realpath(owner, stored)
    if not PurePosixPath(real).is_relative_to(PurePosixPath(store)):
        return None
    st = await rt.stat(owner, real)
    return real if st is not None and st.kind == "file" else None


async def describe_version(row: dict[str, Any], version: dict[str, Any]) -> dict[str, Any]:
    """One version as the API shows it (§7)."""
    path = await version_path(row, version)
    name = file_name(row)
    kept = path is not None
    return {
        "n": version["n"],
        "origin": version["origin"],
        "size": version["size"],
        "sha256": version["sha256"],
        "kept": kept,
        "created_at": version["created_at"],
        "thumbnail": f"v{version['n']}" if kept and _raster(name) and version["size"] <= THUMB_SOURCE_MAX_BYTES else None,
    }


async def _restore_target(row: dict[str, Any]) -> str:
    """Where a restore may write (§3.4): the artifact's own path, confined to
    its session's working directory with symlinks resolved — the file viewer's
    rule — whether or not the file is still there."""
    owner: TenantId = row.get("user_id")
    wd = row.get("working_dir")
    if not wd:
        raise ArtifactError("This artifact's conversation has no working directory", status_code=409)
    rt = get_runtime()
    root = PurePosixPath(await rt.realpath(owner, wd))
    target = PurePosixPath(await rt.realpath(owner, row["path"]))
    if not target.is_relative_to(root) or target == root:
        raise ArtifactError("This artifact's file is no longer inside its working directory", status_code=409)
    st = await rt.stat(owner, str(target))
    if st is not None and st.kind != "file":
        raise ArtifactError("Something other than a file is at this artifact's path", status_code=409)
    return str(target)


async def restore(db: Database, row: dict[str, Any], n: int) -> dict[str, Any]:
    """Put version n's bytes back as the working file and keep that as a new
    version (§3.4). Returns the artifact's row, re-read."""
    if row["origin"] == "upload":
        raise ArtifactError("An upload has one version; there is nothing to restore it over", status_code=409)
    version = await db.get_artifact_version(row["id"], n)
    if version is None:
        raise ArtifactError(f"Version {n} not found", status_code=404)
    source = await version_path(row, version)
    if source is None:
        raise ArtifactError(f"Version {n}'s bytes were not kept", status_code=409)
    owner: TenantId = row.get("user_id")
    target = await _restore_target(row)
    rt = get_runtime()
    await rt.write_file(owner, target, await rt.read_file(owner, source))
    await keep_version(db, row, origin="restore")
    return await _reread(db, row)


async def remove_store(owner: TenantId, artifact_id: str) -> None:
    """An artifact's kept versions and thumbnails, with it (§3.3)."""
    try:
        await get_runtime().remove(owner, store_dir(owner, artifact_id), recursive=True)
    except (OSError, ArtifactError):
        logger.warning("could not remove the store of artifact %s", artifact_id, exc_info=True)


async def remove_session_stores(db: Database, owner: TenantId, session_id: str) -> None:
    """Before a session's rows go (they cascade), the stores of its artifacts."""
    for a in await db.list_artifacts(user_id=owner, session_id=session_id):
        await remove_store(owner, a["id"])


# ---------------------------------------------------------------- thumbnails


def _raster(name: str) -> bool:
    return posixpath.splitext(name.lower())[1] in RASTER_EXTS


def thumbnail_key(name: str, st: FileStat) -> str | None:
    """The current file's thumbnail key (§4) — its size and modification
    time, so it changes exactly when the file does — or None when there is
    no thumbnail to make."""
    if not _raster(name) or st.kind != "file" or st.size > THUMB_SOURCE_MAX_BYTES:
        return None
    return f"{st.size}-{int(st.mtime * 1000)}"


# A thumbnail shows at most this much of an extreme shape (§4): the top of a
# long screenshot, the middle of a panorama — a 3:1 strip is still a picture,
# where all of a 1:24 one shrunk to 480 px is a 20-px sliver.
THUMB_MAX_ASPECT = 3.0


def _make_thumbnail(data: bytes, px: int = THUMB_PX) -> bytes:
    """A WebP of at most `px` on its longer side, turned the way the image's
    EXIF says, the first frame of an animation, transparency kept, an extreme
    shape cropped to THUMB_MAX_ASPECT. Runs on a worker thread. Raises
    ValueError for anything it will not make one of."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    with warnings.catch_warnings():
        # THUMB_MAX_PIXELS is the limit here, checked below on what will
        # actually be decoded; Pillow's own warning about its default would
        # only be noise in the log.
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        try:
            im = Image.open(io.BytesIO(data))
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
            raise ValueError(f"not an image Pillow can read: {e}") from None
        try:
            if im.format == "JPEG":
                # Decode at the largest reduction (1/2 … 1/8) that still
                # covers the target: a 12-megapixel photo, or a phone's long
                # screenshot, decoded at a fraction of the time and memory.
                im.draft("RGB", (px, px))
            w, h = im.size
            if w <= 0 or h <= 0 or w * h > THUMB_MAX_PIXELS:
                raise ValueError(f"{w}x{h} is too many pixels to make a thumbnail of")
            im.seek(0)
            upright: Image.Image = ImageOps.exif_transpose(im) or im
            has_alpha = upright.mode in ("RGBA", "LA", "PA") or (
                upright.mode == "P" and "transparency" in upright.info
            )
            frame = upright.convert("RGBA" if has_alpha else "RGB")
            w, h = frame.size
            if h > w * THUMB_MAX_ASPECT:
                frame = frame.crop((0, 0, w, round(w * THUMB_MAX_ASPECT)))
            elif w > h * THUMB_MAX_ASPECT:
                keep = round(h * THUMB_MAX_ASPECT)
                left = (w - keep) // 2
                frame = frame.crop((left, 0, left + keep, h))
            frame.thumbnail((px, px), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            frame.save(out, "WEBP", quality=80, method=4)
        except (OSError, ValueError, Image.DecompressionBombError) as e:
            if isinstance(e, ValueError) and "too many pixels" in str(e):
                raise
            raise ValueError(f"could not make a thumbnail: {e}") from None
    return out.getvalue()


async def _thumbnail_at(
    owner: TenantId, source: str, dest: str, size: int, px: int
) -> str | None:
    """`dest`, made from `source` if it is not there yet; None when the image
    cannot be thumbnailed (remembered beside it, so it is tried once)."""
    rt = get_runtime()
    if await rt.stat(owner, dest) is not None:
        return dest
    refused = dest + ".none"
    if await rt.stat(owner, refused) is not None:
        return None
    if size > THUMB_SOURCE_MAX_BYTES:
        return None
    async with _slots():
        if await rt.stat(owner, dest) is not None:  # made while this one waited
            return dest
        data = await rt.read_file(owner, source)
        try:
            thumb = await asyncio.to_thread(_make_thumbnail, data, px)
        except ValueError as e:
            logger.info("no thumbnail for %s: %s", source, e)
            await rt.write_file(owner, refused, b"")
            return None
        await rt.write_file(owner, dest, thumb)
    return dest


async def thumbnail(row: dict[str, Any], key: str, px: int = THUMB_PX) -> str | None:
    """The current file's thumbnail at `px` (one of THUMB_SIZES), for the key
    it has *now* (§4). A stale key is None — its URL named a file that is no
    longer this one. Making a new one removes those of the old file."""
    if px not in THUMB_SIZES:
        return None
    owner: TenantId = row.get("user_id")
    path = await locate(row)
    rt = get_runtime()
    st = await rt.stat(owner, path) if path else None
    if path is None or st is None or thumbnail_key(file_name(row), st) != key:
        return None
    store = store_dir(owner, row["id"])
    dest = posixpath.join(store, f"thumb-{key}-{px}.webp")
    made = await _thumbnail_at(owner, path, dest, st.size, px)
    current = posixpath.join(store, f"thumb-{key}-")
    for old in await rt.glob(owner, store, "thumb-*"):
        if not old.startswith(current):
            await rt.remove(owner, old)
    return made


async def version_thumbnail(
    row: dict[str, Any], version: dict[str, Any], px: int = THUMB_PX
) -> str | None:
    """A kept version's thumbnail (§4) — the version switcher's picture."""
    if px not in THUMB_SIZES:
        return None
    path = await version_path(row, version)
    if path is None or not _raster(file_name(row)):
        return None
    owner: TenantId = row.get("user_id")
    dest = posixpath.join(store_dir(owner, row["id"]), f"vthumb-{version['n']}-{px}.webp")
    return await _thumbnail_at(owner, path, dest, int(version["size"]), px)


# ----------------------------------------------------- once, at startup


async def repair_upload_dates(db: Database) -> int:
    """Date each upload by its file (§6): the earlier of what the row says and
    the file's modification time. The startup backfill dated uploads older
    than message times by the moment it ran; for an upload made live the two
    already agree. Returns how many it changed."""
    rt = get_runtime()
    changed = 0
    for row in await db.list_artifacts(user_id=None, origin="upload"):
        st = await rt.stat(row.get("user_id"), row["path"])
        if st is None:
            continue
        born = _iso(st.mtime)
        if born >= row["created_at"]:
            continue
        updated = born if row["updated_at"] == row["created_at"] else row["updated_at"]
        await db.set_artifact_times(row["id"], born, updated)
        changed += 1
    return changed


async def backfill_versions(db: Database) -> int:
    """Version 1 for every artifact that has none (§3.2): an upload's is the
    upload, a published file's is a snapshot of the file as it is now. A file
    already gone gets none, and says it is missing as before."""
    made = 0
    for row in await db.artifacts_without_versions():
        try:
            n = await keep_version(db, row, origin=row["origin"], when=row["updated_at"])
        except (OSError, ArtifactError):
            logger.warning("could not keep a version of artifact %s", row["id"], exc_info=True)
            continue
        if n is not None:
            made += 1
    return made
