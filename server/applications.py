"""ApplicationManager — agent-built web apps (docs/plans/applications.md).

An **application** is a directory of static files that one of the user's
agents wrote, served back under ``/apps/{id}/`` and rendered in the main pane
like a browser tab. The row owns three things:

  * the directory (allocated under the owner's ``paths().applications``),
  * the *build session* — a normal ``Session`` with ``origin='application'``
    whose turns write the files (the same "reuse the session concept" trick
    delegations use for children),
  * a ``building | ready | failed`` status, derived from whether the
    entrypoint exists when a build turn ends.

Status is not something the model reports; it's observed. This manager
subscribes to ``SessionManager``'s broadcast bus (the ``DelegationManager``
pattern) and re-evaluates an application every time its build session starts
or finishes a turn. So "ask for changes" — which is just another turn in the
same session — gets live status for free, whether it was requested from the
application view or typed straight into the chat.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import posixpath
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol

from . import bundled_apps
from .instance import TurnsRefused, instance
from .runtime import DirEntry, ExecSpec, FileStat, TenantId, get_runtime
from .scoping import UNSCOPED

if TYPE_CHECKING:
    from .database import Database
    from .session_manager import SessionManager

logger = logging.getLogger(__name__)

# Status values. `building` covers "a build turn is in flight"; the terminal
# pair is decided by whether the entrypoint file landed.
STATUS_BUILDING = "building"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

DEFAULT_ENTRYPOINT = "index.html"


class ApplicationError(Exception):
    """Surface-level error carrying an HTTP status for the REST layer."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def app_scope_token(app_id: str) -> str:
    """The credential an application's *backend* uses to reach Octopus.

    Derived, not stored: ``HMAC-SHA256(master_key, "app:<id>")``. It opens
    exactly one application's ``/apps/<id>/…`` surface and nothing else, which
    is what lets a backend hold a conversation with an agent without ever
    seeing a user's credential — the promise ``script_env`` makes by refusing
    to inherit the server's environment (application-backends.md §4).

    Keyed on the **master key** since accounts (multi-tenancy.md §7). It was
    keyed on `OCTOPUS_AUTH_TOKEN`, which is being retired — and more to the
    point, a token that belongs to a person is the wrong lifetime for a
    credential a *server process* holds: every running application backend
    would have been locked out the moment somebody changed their password.

    Still derived, so there is no new secret to store, back up or leak, and
    rotating the master key rotates every app's token with it.
    (app-agent-access.md §4)
    """
    from .crypto import master_key

    return hmac.new(
        master_key().encode("utf-8"),
        f"app:{app_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def is_app_scope_token(app_id: str, candidate: str | None) -> bool:
    """Constant-time check of a presented app token against `app_id`'s."""
    if not candidate:
        return False
    return hmac.compare_digest(app_scope_token(app_id), candidate)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def applications_root(tenant: TenantId) -> str:
    """The managed root an account's application directories live under, as
    its runtime sees it — the install's `applications_dir` before accounts,
    `<users_root>/<id>/applications` after (multi-tenancy.md §6). Read at call
    time so tests and the e2e suite can repoint `OCTOPUS_APPLICATIONS_DIR`
    after Settings has been constructed."""
    return str(get_runtime().paths(tenant).applications)


def slugify(name: str) -> str:
    """Filesystem-safe, human-readable stem for an application directory."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug[:48] or "app"


async def allocate_app_dir(name: str, user_id: TenantId) -> str:
    """Pick an unused directory for `name` under the owner's managed root.

    The slug is the readable part; collisions get a `-2`, `-3`, … suffix so
    two applications never share a directory. The result is stored on the row,
    which is why renaming an application later never has to move files — and
    why applications that already exist keep working when this root moves: the
    row says where they are, not this function.

    Under the owner's root (multi-tenancy.md §6), which also means two
    accounts' apps cannot collide on a slug.
    """
    rt = get_runtime()
    root = applications_root(user_id)
    await rt.make_dirs(user_id, root)
    stem = slugify(name)
    candidate = posixpath.join(root, stem)
    n = 2
    while await rt.exists(user_id, candidate):
        candidate = posixpath.join(root, f"{stem}-{n}")
        n += 1
    return candidate


class AppFileSource(Protocol):
    """What reading an application's files needs: the runtime's read
    operations, which `bundled_apps.InstallFiles` also offers for an app that
    ships with Octopus."""

    async def stat(self, tenant: TenantId, path: str) -> FileStat | None: ...

    async def realpath(self, tenant: TenantId, path: str) -> str: ...

    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes: ...

    async def list_dir(self, tenant: TenantId, path: str) -> list[DirEntry]: ...


@dataclass(frozen=True)
class AppFiles:
    """Where one application's files are, and how to read them: an ordinary
    app's are in its owner's runtime at `app_dir`; a bundled one's are the
    install's `apps/<slug>` (apps-in-the-conversation.md §7). Every read of an
    app's files starts from here, so no route has to know which kind it is."""

    source: AppFileSource
    tenant: TenantId
    root: str
    bundled: bool


def app_files(row: dict[str, Any]) -> AppFiles:
    slug = row.get("bundled")
    if slug:
        return AppFiles(
            bundled_apps.install_files, None, bundled_apps.bundled_dir(slug), True
        )
    return AppFiles(get_runtime(), row.get("user_id"), row["app_dir"], False)


def app_data_dir(row: dict[str, Any]) -> str:
    """The directory an app's own state lives in — what its agent
    conversations run in (app-agent-access.md §5). A bundled app has no
    directory of the account's to put one beside, so it gets one under the
    account's applications root, out of the way of any app's slug."""
    slug = row.get("bundled")
    if slug:
        return posixpath.join(
            applications_root(row.get("user_id")), ".bundled", f"{slug}.data"
        )
    return data_dir_for(row["app_dir"])


def data_dir_for(app_dir: str) -> str:
    """The app's own state, as a SIBLING of the code directory.

    A sibling and not a subdirectory: a rebuild rewrites the code directory,
    and anything the running app owns — a cloned repo, a database file,
    uploads — must survive that (application-backends.md §3). Never served
    statically.
    """
    return app_dir.rstrip("/") + ".data"


def runtime_dir_for(app_dir: str) -> str:
    """Where `install.sh` puts dependencies.

    Separate from the data directory because a venv or node_modules is
    *derived*: this directory can be deleted to force a clean reinstall without
    risking anything the user cares about, and a backup of the data directory
    doesn't carry a few hundred megabytes of packages.
    """
    return app_dir.rstrip("/") + ".runtime"


async def backend_script(tenant: TenantId, app_dir: str, name: str) -> str | None:
    """Path to `install.sh` / `start.sh` if the app ships an executable one.

    Presence of `start.sh` IS the declaration that an application has a
    backend — there is no manifest (application-backends.md §2). A file that
    isn't executable is reported as missing rather than run, so a
    `chmod`-forgotten script fails as "no backend" instead of as a confusing
    exec error.
    """
    if name not in ("install.sh", "start.sh"):
        raise ValueError(f"not a backend script: {name}")
    path = await resolve_within(tenant, app_dir, name)
    if path is None:
        return None
    st = await get_runtime().stat(tenant, path)
    return path if st is not None and st.executable else None


async def has_backend(tenant: TenantId, app_dir: str) -> bool:
    return await backend_script(tenant, app_dir, "start.sh") is not None


def _contains(root: str, target: str) -> bool:
    return target == root or target.startswith(root.rstrip("/") + "/")


async def is_inside_root(tenant: TenantId, path: str) -> bool:
    """True iff `path` resolves strictly inside the owner's managed
    applications root, on the owner's runtime. Guards the delete path — a
    hand-edited `app_dir` must not be able to make us remove something outside
    our own tree. The owner's root, not the install's: compared against the
    install's, every account's application failed the check and its files
    were left behind on delete."""
    rt = get_runtime()
    try:
        root = await rt.realpath(tenant, applications_root(tenant))
        target = await rt.realpath(tenant, path)
    except (OSError, ValueError):
        return False
    return target != root and _contains(root, target)


#: How large a directory an Agent may register as an application.
REGISTER_MAX_FILES = 2000
REGISTER_MAX_BYTES = 200 * 1024 * 1024

# `octox apps exec` (octo-cli.md §8.13): how long a command may run, and how
# much of its output comes back.
EXEC_DEFAULT_TIMEOUT_S = 120.0
EXEC_MAX_TIMEOUT_S = 600.0
EXEC_MAX_OUTPUT = 64 * 1024


async def _tree_size(tenant: TenantId, root: str) -> tuple[int, int]:
    """Files and bytes under `root`, stopping once past either limit."""
    rt = get_runtime()
    files = size = 0
    stack = [root]
    while stack:
        here = stack.pop()
        for e in await rt.list_dir(tenant, here):
            if e.kind == "dir":
                stack.append(posixpath.join(here, e.name))
            else:
                files += 1
                size += e.size
            if files > REGISTER_MAX_FILES or size > REGISTER_MAX_BYTES:
                return files, size
    return files, size


async def _resolve_source(tenant: TenantId, working_dir: str, source: str) -> str:
    """`source` as a directory an Agent may make or update an app from: it
    resolves, symlinks followed, inside `working_dir` (the asking session's),
    is a directory, and is not too large (octo-cli.md §8.10, §8.12)."""
    rt = get_runtime()
    try:
        root = await rt.realpath(tenant, working_dir)
        given = (source or "").strip()
        if not given or given.startswith("~") or "\x00" in given:
            raise ApplicationError("Name a directory in this session's working directory")
        candidate = given if posixpath.isabs(given) else posixpath.join(root, given)
        resolved = await rt.realpath(tenant, candidate)
    except OSError as e:
        raise ApplicationError(f"Cannot read {source!r}: {e}") from None
    if not (resolved == root or _contains(root, resolved)):
        raise ApplicationError(f"{source!r} is outside this session's working directory", status_code=403)
    st = await rt.stat(tenant, resolved)
    if st is None or st.kind != "dir":
        raise ApplicationError(f"{source!r} is not a directory", status_code=404)
    files, size = await _tree_size(tenant, resolved)
    if files > REGISTER_MAX_FILES or size > REGISTER_MAX_BYTES:
        raise ApplicationError(
            f"{source!r} is too large to be an application ({files} files, {size // (1024 * 1024)} MB; "
            f"at most {REGISTER_MAX_FILES} files and {REGISTER_MAX_BYTES // (1024 * 1024)} MB)",
            status_code=413,
        )
    return resolved


def is_safe_relative_path(rel_path: str) -> bool:
    """True iff `rel_path` is a relative path that can't climb out of its own
    directory. Used to validate a stored `entrypoint` before it ever reaches
    the filesystem."""
    if not rel_path or rel_path.startswith("/"):
        return False
    parts = PurePosixPath(rel_path).parts
    return bool(parts) and ".." not in parts


async def resolve_within(
    tenant: TenantId,
    app_dir: str,
    rel_path: str,
    *,
    files: AppFileSource | None = None,
) -> str | None:
    """Resolve `rel_path` inside `app_dir`, on the owner's runtime, or None if
    it escapes.

    Used by the static-file route. Returns None for absolute paths, `..`
    traversal, and symlinks pointing out of the directory — the caller turns
    that into a 404 rather than a 403, so probing can't confirm what exists
    outside the app.
    """
    if "\x00" in rel_path:
        return None
    rt = files if files is not None else get_runtime()
    try:
        base = await rt.realpath(tenant, app_dir)
        target = await rt.realpath(tenant, posixpath.join(base, rel_path.lstrip("/")))
    except (OSError, ValueError):
        return None
    if not _contains(base, target):
        return None
    return target


# Icon discovery (feature request: "let an Application supply its own icon").
#
# Two sources, because neither alone covers how apps actually ship a logo:
# a conventional file at the root (what `compose_build_prompt` now asks agents
# to write), and the `<link rel="icon">` the app already declares in its own
# entry point. Real apps overwhelmingly do the second — one points at a file in
# a subdirectory, another inlines a `data:` SVG — and a convention-only
# implementation would light up neither.
_ICON_CANDIDATES = (
    "icon.svg",
    "icon.png",
    "favicon.svg",
    "favicon.png",
    "apple-touch-icon.png",
    "favicon.ico",
)

# A file this big isn't a sidebar icon. Skipping it keeps a stray large asset
# from being fetched on every render.
_MAX_ICON_BYTES = 512 * 1024

# A `data:` icon is stored inline on the row and shipped in every API response,
# so it has to stay small. A real inline SVG favicon is well under a kilobyte.
_MAX_DATA_ICON_CHARS = 64 * 1024

_ICON_LINK_RE = re.compile(
    r"""<link\b[^>]*\brel\s*=\s*["'][^"']*\bicon\b[^"']*["'][^>]*>""",
    re.IGNORECASE,
)
# Capture the opening quote and stop only at the MATCHING one: a data: URI
# routinely contains the other quote character (`<svg xmlns='…'>` inside a
# double-quoted href), and a naive [^"']+ truncates it mid-payload.
_HREF_RE = re.compile(r"""\bhref\s*=\s*(["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)


async def _usable_icon_file(
    tenant: TenantId, app_dir: str, rel_path: str, files: AppFileSource | None
) -> str | None:
    """`rel_path` if it's a sane icon file inside `app_dir`, else None.

    Goes through `resolve_within`, so `..` and symlinks pointing outside are
    rejected exactly as they are for the static route — an icon is just another
    file the app asked us to serve.
    """
    target = await resolve_within(tenant, app_dir, rel_path, files=files)
    if target is None:
        return None
    st = await (files or get_runtime()).stat(tenant, target)
    if st is None or st.kind != "file":
        return None
    if st.size > _MAX_ICON_BYTES:
        logger.info("icon candidate %s is too large; skipping", rel_path)
        return None
    return rel_path.lstrip("/")


async def discover_icon_src(
    tenant: TenantId,
    app_dir: str,
    entrypoint: str,
    *,
    files: AppFileSource | None = None,
) -> str | None:
    """What the UI should put in an `<img src>` for this app, or None.

    Returns either a path relative to the app directory (served through
    `/apps/{id}/…`) or a `data:` URI to use verbatim. Server-owned: callers
    never pass this in, so a rebuild can refresh it and a deleted icon clears
    it, without ever touching the emoji a user typed.
    """
    for candidate in _ICON_CANDIDATES:
        found = await _usable_icon_file(tenant, app_dir, candidate, files)
        if found:
            return found

    # Fall back to whatever the page itself declares.
    entry = await resolve_within(tenant, app_dir, entrypoint, files=files)
    if entry is None:
        return None
    try:
        # The link lives in <head>; no need to read a large document.
        head = (
            await (files or get_runtime()).read_file(tenant, entry, length=64 * 1024)
        ).decode("utf-8", errors="replace")
    except OSError:
        return None

    for tag in _ICON_LINK_RE.findall(head):
        match = _HREF_RE.search(tag)
        if not match:
            continue
        href = match.group(2).strip()
        if not href:
            continue
        low = href.lower()
        if low.startswith("data:"):
            # Inline SVG/PNG favicons are common and are the app's real mark.
            # Rendered through <img src>, so scripts inside an SVG don't run.
            if not low.startswith("data:image/"):
                continue
            if len(href) > _MAX_DATA_ICON_CHARS:
                logger.info("inline icon for %s is too large; skipping", app_dir)
                continue
            return href
        if "://" in low or low.startswith("//"):
            continue  # remote icon: not ours to serve, and not always reachable
        found = await _usable_icon_file(
            tenant, app_dir, href.split("?")[0].split("#")[0], files
        )
        if found:
            return found
    return None


class ApplicationManager:
    """App-lifetime singleton; bound in main.py's lifespan."""

    BROADCAST_KEY = "application-manager"

    def __init__(self) -> None:
        self.session_mgr: SessionManager | None = None
        self.db: Database | None = None

    def bind(self, session_mgr: SessionManager, db: Database) -> None:
        self.session_mgr = session_mgr
        self.db = db
        session_mgr.on_broadcast(self.BROADCAST_KEY, self._on_broadcast)

    def shutdown(self) -> None:
        if self.session_mgr is not None:
            self.session_mgr.remove_broadcast(self.BROADCAST_KEY)

    def _require_db(self) -> Database:
        if self.db is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        return self.db

    # ------------------------------------------------------------------ reads

    async def list_applications(
        self,
        *,
        include_archived: bool = False,
        only_archived: bool = False,
        user_id: str | None,
    ) -> list[dict[str, Any]]:
        return await self._require_db().load_applications(
            include_archived=include_archived,
            only_archived=only_archived,
            user_id=user_id,
        )

    async def get_application(
        self, app_id: str, user_id: str | None
    ) -> dict[str, Any]:
        """One application, or a 404 — which is also the answer for one that
        belongs to another account (multi-tenancy.md §5).

        Every write below opens with this call, so passing the caller's account
        here is what scopes them all; a method that forgot would be a method
        that does not read its own row.
        """
        row = await self._require_db().get_application(app_id, user_id)
        if row is None:
            raise ApplicationError("Application not found", status_code=404)
        return row

    # ----------------------------------------------------------------- create

    async def create_application(
        self,
        *,
        name: str,
        description: str = "",
        agent_id: str,
        icon: str | None = None,
        instructions: str = "",
        entrypoint: str = DEFAULT_ENTRYPOINT,
        user_id: str | None,
    ) -> dict[str, Any]:
        """Create the directory + row, open the build session under `agent_id`,
        and fire the build brief. Returns the row immediately — the app is
        `building` until the agent's turn ends (applications.md §4)."""
        db = self._require_db()
        # Before anything is written: a build refused after its row exists
        # would leave an application marked failed for no fault of its own.
        try:
            instance.refuse_turn(new_work=True)
        except TurnsRefused as e:
            raise ApplicationError(str(e), status_code=e.status_code) from None
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)

        name = (name or "").strip()
        if not name:
            raise ApplicationError("Application name is required")
        # The agent is resolved first because the owner comes from it — whoever
        # owns the agent that builds the app owns the app (multi-tenancy.md §5)
        # — and the name check below is "taken for *this account*", not for the
        # whole box: two people must both be able to have an app called Notes.
        agent = await db.get_agent(agent_id, user_id=user_id) if agent_id else None
        if agent is None:
            raise ApplicationError("Agent not found", status_code=404)
        owner_id = agent.get("user_id")

        if await db.get_application_by_name(name, user_id=owner_id) is not None:
            raise ApplicationError(
                f"An application named {name!r} already exists", status_code=409
            )
        description = (description or "").strip()
        if not description:
            raise ApplicationError("Application description is required")

        entrypoint = (entrypoint or DEFAULT_ENTRYPOINT).strip()
        if not is_safe_relative_path(entrypoint):
            raise ApplicationError("entrypoint must be a path inside the app")

        app_id = uuid.uuid4().hex[:12]
        app_dir = await allocate_app_dir(name, owner_id)
        await get_runtime().make_dirs(owner_id, app_dir)
        now = _now()
        await db.save_application(
            app_id=app_id,
            name=name,
            description=description,
            icon=icon,
            agent_id=agent_id,
            session_id=None,
            app_dir=app_dir,
            entrypoint=entrypoint,
            status=STATUS_BUILDING,
            created_at=now,
            updated_at=now,
            user_id=owner_id,
        )

        session = await self.session_mgr.create_session(
            agent_id=agent_id,
            name=f"Build: {name}",
            working_dir=app_dir,
            origin="application",
            backend=(agent.get("backend") or "claude-code"),
        )
        await db.update_application(app_id, session_id=session.id, updated_at=_now())

        # Announce the row BEFORE the first turn starts, so the `created`
        # event can never land after an `updated` one produced by that turn
        # (clients upsert by id — a late `created` would re-apply the stale
        # building row over a finished build).
        row = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_created", row)

        prompt = self.compose_build_prompt(
            name=name,
            description=description,
            app_dir=app_dir,
            entrypoint=entrypoint,
            instructions=instructions,
        )
        try:
            await self.session_mgr.start_message(session.id, prompt)
        except Exception as exc:
            logger.exception("Failed to start build session for application %s", app_id)
            await db.update_application(
                app_id,
                status=STATUS_FAILED,
                error=f"failed to start the build session: {exc}",
                updated_at=_now(),
            )
            row = await db.get_application(app_id, user_id=user_id)
            await self._broadcast_application("application_updated", row)
        assert row is not None  # written immediately above
        return row

    async def register_from(
        self,
        *,
        name: str,
        description: str,
        agent_id: str,
        working_dir: str,
        source: str,
        icon: str | None = None,
        entrypoint: str = DEFAULT_ENTRYPOINT,
        user_id: str | None,
    ) -> dict[str, Any]:
        """An application from a directory its Agent already wrote (octo-cli.md
        §8.10): copied whole into a new app directory, its status read from
        whether the entry page is there — as a build's is — and a build session
        opened under the Agent for later changes, with no turn run now.

        `source` resolves, symlinks followed, inside `working_dir` (the asking
        session's): an Agent registers its own work, never another place on
        the box. Too large a tree is refused before anything is copied."""
        db = self._require_db()
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        name = (name or "").strip()
        if not name:
            raise ApplicationError("Application name is required")
        description = (description or "").strip()
        if not description:
            raise ApplicationError("Application description is required")
        agent = await db.get_agent(agent_id, user_id=user_id) if agent_id else None
        if agent is None:
            raise ApplicationError("Agent not found", status_code=404)
        owner_id = agent.get("user_id")
        if await db.get_application_by_name(name, user_id=owner_id) is not None:
            raise ApplicationError(f"An application named {name!r} already exists", status_code=409)
        entrypoint = (entrypoint or DEFAULT_ENTRYPOINT).strip()
        if not is_safe_relative_path(entrypoint):
            raise ApplicationError("entrypoint must be a path inside the app")

        rt = get_runtime()
        resolved = await _resolve_source(owner_id, working_dir, source)

        app_id = uuid.uuid4().hex[:12]
        app_dir = await allocate_app_dir(name, owner_id)
        await rt.copy(owner_id, resolved, app_dir)
        now = _now()
        await db.save_application(
            app_id=app_id,
            name=name,
            description=description,
            icon=icon,
            agent_id=agent_id,
            session_id=None,
            app_dir=app_dir,
            entrypoint=entrypoint,
            status=STATUS_BUILDING,
            created_at=now,
            updated_at=now,
            user_id=owner_id,
        )
        session = await self.session_mgr.create_session(
            agent_id=agent_id,
            name=f"Build: {name}",
            working_dir=app_dir,
            origin="application",
            backend=(agent.get("backend") or "claude-code"),
        )
        await db.update_application(app_id, session_id=session.id, updated_at=_now())
        row = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_created", row)
        evaluated = await self._evaluate(
            app_id, error=f"{source!r} has no {entrypoint}: it cannot be opened as an application."
        )
        assert evaluated is not None
        return evaluated

    def may_work_on(self, row: dict[str, Any]) -> None:
        """Refuse only a bundled app, which ships read-only with Octopus
        (octo-cli.md §8.13). Any of the account's Agents that may use apps
        works inside any of its apps, as every Agent did before `octox` was
        the only way in: an app is often one Agent's tool and another's daily
        work — Weber keeps the Sapphire vault Octo built (Archer, 2026-12-13:
        never trade an Agent's work for safety)."""
        if row.get("bundled"):
            raise ApplicationError(
                f"{row['name']} ships with Octopus and is read-only; fork it to make a copy you can change.",
                status_code=409,
            )

    async def exec_in(
        self,
        row: dict[str, Any],
        command: str,
        *,
        where: str = "code",
        timeout: float = EXEC_DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Run a shell command inside an app's code directory (`where="code"`)
        or its data directory (`"data"`, its `$APP_DATA_DIR`), as the app's
        account runs anything — the way an Agent worked in an app's directories
        before `octox` was the only way in (octo-cli.md §8.13): an app's own
        scripts, `git` in its data, reading what it wrote.

        Over the `agent` base, as a turn's shell is, plus the app's own
        variables (never its app token). Output is stdout and stderr together,
        the last `EXEC_MAX_OUTPUT` bytes kept; past `timeout` the whole process
        group is killed. A command in the code directory re-reads the app's
        status after, as a build turn's end does."""
        from .app_backends import _kill_group, script_env

        tenant = row.get("user_id")
        app_dir = row["app_dir"].rstrip("/")
        cwd = app_dir if where == "code" else data_dir_for(app_dir)
        rt = get_runtime()
        # Its data directory, as its backend would make it: a script in the
        # code directory writes there too.
        await rt.make_dirs(tenant, data_dir_for(app_dir))
        env = {k: v for k, v in script_env(row["id"], app_dir, tenant=tenant).items() if not k.startswith("OCTOPUS_")}
        # It runs as the app, not as the asking turn: no agent's bearer, even
        # one the runtime's own environment happens to carry.
        env.update({"OCTO_TOKEN": "", "OCTO_API_BASE": ""})
        timeout = max(1.0, min(float(timeout), EXEC_MAX_TIMEOUT_S))
        proc = await rt.exec(
            ExecSpec(
                tenant=tenant,
                argv=["/bin/sh", "-c", command],
                env=env,
                base="agent",
                cwd=cwd,
                stderr="stdout",
                process_group=True,
            )
        )
        assert proc.stdout is not None
        chunks: list[bytes] = []
        kept = 0

        async def read() -> None:
            nonlocal kept
            while True:
                block = await proc.stdout.read(65536)
                if not block:
                    return
                chunks.append(block)
                kept += len(block)
                while kept > EXEC_MAX_OUTPUT and len(chunks) > 1:
                    kept -= len(chunks.pop(0))

        timed_out = False
        reader = asyncio.create_task(read())
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=timeout)
            await asyncio.wait_for(reader, timeout=5)
        except TimeoutError:
            timed_out = True
            _kill_group(proc)
            code = None
            reader.cancel()
        raw = b"".join(chunks)
        truncated = len(raw) > EXEC_MAX_OUTPUT
        output = raw[-EXEC_MAX_OUTPUT:].decode("utf-8", "replace")
        if where == "code":
            await self._evaluate(row["id"], error=f"{row['entrypoint']} is missing: it cannot be opened.")
        return {
            "exit_code": code,
            "output": output,
            "truncated": truncated,
            "timed_out": timed_out,
            "where": where,
            "cwd": cwd,
        }

    async def restart_backend(self, row: dict[str, Any]) -> dict[str, Any]:
        """Stop an app's backend and start it again now, with its current code
        (octo-cli.md §8.13). Its state after, as `describe` gives it."""
        from .app_backends import backend_supervisor

        tenant = row.get("user_id")
        app_dir = row["app_dir"].rstrip("/")
        before = await backend_supervisor.describe(row["id"], app_dir, tenant)
        if before.get("state") == "absent":
            raise ApplicationError(f"{row['name']} has no backend (no start.sh) to restart.", status_code=409)
        await backend_supervisor.stop(row["id"])
        await backend_supervisor.ensure_running(row["id"], app_dir, tenant=tenant)
        return await backend_supervisor.describe(row["id"], app_dir, tenant)

    async def backend_logs(self, row: dict[str, Any], lines: int = 200) -> dict[str, Any]:
        """An app's backend output, newest last: what the running backend has
        said since it started, else the end of its log file (octo-cli.md §8.13)."""
        from .app_backends import backend_supervisor

        tenant = row.get("user_id")
        app_dir = row["app_dir"].rstrip("/")
        state = await backend_supervisor.describe(row["id"], app_dir, tenant)
        lines = max(1, min(int(lines), 2000))
        tail = list(state.get("log_tail") or [])
        source = "running backend"
        if len(tail) < lines:
            path = posixpath.join(runtime_dir_for(app_dir), "logs", "backend.log")
            try:
                text = (await get_runtime().read_file(tenant, path)).decode("utf-8", "replace")
                tail = text.splitlines()
                source = "backend.log"
            except OSError:
                pass
        return {"state": state.get("state"), "error": state.get("error"), "source": source, "lines": tail[-lines:]}

    async def update_from(
        self,
        app_id: str,
        *,
        working_dir: str,
        source: str,
        user_id: str | None,
    ) -> dict[str, Any]:
        """Replace an application's code with a directory an Agent wrote
        (octo-cli.md §8.12) — what a build turn does, without a turn.

        Only the code directory changes. The app's data (`<app_dir>.data`) and
        installed dependencies (`<app_dir>.runtime`) are siblings that this
        never opens: the app directory keeps its path, so `$APP_DATA_DIR` still
        names the same directory afterwards. The new tree is copied beside the
        old one first and swapped in by rename, so a failed copy changes
        nothing; the backend is stopped for the swap and restarts (reinstalling
        its dependencies) on its next request, as after a build.

        Any of the account's Agents that may make apps, on any of its apps — not
        only the one that made it (Archer, 2026-12-13: never trade an Agent's
        work for safety). Never a bundled app; never while a build turn is
        writing the same directory."""
        row = await self.get_application(app_id, user_id)
        if row.get("bundled"):
            raise ApplicationError(
                f"{row['name']} ships with Octopus: its code cannot be replaced — fork it to make a copy you can change",
                status_code=409,
            )
        if row.get("status") == STATUS_BUILDING:
            raise ApplicationError(
                f"{row['name']} is being built right now; update it when the build has finished.",
                status_code=409,
            )
        tenant = row.get("user_id")
        rt = get_runtime()
        app_dir = row["app_dir"].rstrip("/")
        resolved = await _resolve_source(tenant, working_dir, source)
        for own in (app_dir, data_dir_for(app_dir), runtime_dir_for(app_dir)):
            if resolved == own or _contains(own, resolved) or _contains(resolved, own):
                raise ApplicationError(
                    f"{source!r} overlaps the application's own directories ({own}); "
                    "name the directory you wrote the new version in",
                    status_code=409,
                )

        # A version that cannot be opened is refused before anything moves: an
        # update must not turn a working app into a broken one.
        entry = await rt.stat(tenant, posixpath.join(resolved, row["entrypoint"]))
        if entry is None or entry.kind != "file":
            raise ApplicationError(
                f"{source!r} has no {row['entrypoint']} at its top: it could not be opened, "
                "so the application is left as it is",
                status_code=422,
            )

        from .app_backends import backend_supervisor

        # The build session works in the app directory; a CLI held open for it
        # would go on in the old one after the swap. Let it go — or, with a turn
        # running there, refuse rather than move the directory from under it.
        if row.get("session_id") and self.session_mgr is not None:
            if not await self.session_mgr.release_held_process(row["session_id"]):
                raise ApplicationError(
                    f"{row['name']}'s build session is working right now; update it when that turn has finished.",
                    status_code=409,
                )

        token = uuid.uuid4().hex[:8]
        incoming, outgoing = f"{app_dir}.update-{token}", f"{app_dir}.replaced-{token}"
        try:
            await rt.copy(tenant, resolved, incoming)
        except OSError as e:
            await rt.remove(tenant, incoming, recursive=True)
            raise ApplicationError(f"Could not copy {source!r}: {e}; the application is unchanged") from None
        await backend_supervisor.stop(app_id)
        try:
            await rt.rename(tenant, app_dir, outgoing)
        except OSError as e:
            await rt.remove(tenant, incoming, recursive=True)
            raise ApplicationError(f"Could not move the old version aside: {e}; the application is unchanged") from None
        try:
            await rt.rename(tenant, incoming, app_dir)
        except OSError as e:
            await rt.rename(tenant, outgoing, app_dir)
            await rt.remove(tenant, incoming, recursive=True)
            raise ApplicationError(f"Could not swap in the new version: {e}; the application is unchanged") from None
        await rt.remove(tenant, outgoing, recursive=True)
        evaluated = await self._evaluate(
            app_id, error=f"{source!r} has no {row['entrypoint']}: it cannot be opened as an application."
        )
        assert evaluated is not None
        return evaluated

    # ------------------------------------------------------------------ build

    async def request_build(
        self, app_id: str, prompt: str, user_id: str | None
    ) -> dict[str, Any]:
        """Run another build turn — "make the header sticky", "add a dark
        mode". Reuses the build session so the agent keeps its context; if that
        session is gone (deleted), a fresh one is opened under the same agent
        and given the full brief again."""
        db = self._require_db()
        # Before anything is written: a build refused after its row exists
        # would leave an application marked failed for no fault of its own.
        try:
            instance.refuse_turn(new_work=True)
        except TurnsRefused as e:
            raise ApplicationError(str(e), status_code=e.status_code) from None
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        row = await self.get_application(app_id, user_id)
        if row.get("bundled"):
            raise ApplicationError(
                f"{row['name']} ships with Octopus and changes when Octopus is "
                f"upgraded — fork it to make a copy you can change",
                status_code=409,
            )

        prompt = (prompt or "").strip()
        if not prompt:
            raise ApplicationError("prompt must be a non-empty string")

        session_id = row["session_id"]
        session = (
            self.session_mgr.get_session(session_id, user_id=user_id) if session_id else None
        )
        if session is None:
            agent_id = row["agent_id"]
            agent = await db.get_agent(agent_id, row["user_id"]) if agent_id else None
            if agent is None:
                raise ApplicationError(
                    "This application's agent is gone — pick a new one before "
                    "asking for changes",
                    status_code=409,
                )
            session = await self.session_mgr.create_session(
                agent_id=agent_id,
                name=f"Build: {row['name']}",
                working_dir=row["app_dir"],
                origin="application",
                backend=(agent.get("backend") or "claude-code"),
            )
            await db.update_application(app_id, session_id=session.id)
            body = self.compose_build_prompt(
                name=row["name"],
                description=row["description"],
                app_dir=row["app_dir"],
                entrypoint=row["entrypoint"],
                instructions=prompt,
            )
        else:
            body = self.compose_change_prompt(
                request=prompt,
                app_dir=row["app_dir"],
                entrypoint=row["entrypoint"],
            )

        await db.update_application(
            app_id, status=STATUS_BUILDING, error=None, updated_at=_now()
        )
        updated = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_updated", updated)
        await self.session_mgr.start_message(session.id, body)
        assert updated is not None  # written immediately above
        return updated

    # ------------------------------------------------------------------- fork

    async def fork(
        self, app_id: str, *, name: str, agent_id: str, user_id: str | None
    ) -> dict[str, Any]:
        """Copy a bundled application into an ordinary one the account owns
        (apps-in-the-conversation.md §7) — the way to change an app that ships
        with Octopus.

        The copy is the install's files as they are now, written into a new
        directory in the owner's runtime; from then on it is an app like any
        other. `agent_id` is who builds it from here: there is no build
        session yet, so the first Iterate opens one with the full brief
        (`request_build`), against the files already there.
        """
        db = self._require_db()
        row = await self.get_application(app_id, user_id)
        slug = row.get("bundled")
        if not slug:
            raise ApplicationError(
                "Only an application that ships with Octopus is forked — ask "
                "for changes to change this one"
            )
        agent = await db.get_agent(agent_id, user_id=user_id) if agent_id else None
        if agent is None:
            raise ApplicationError("Agent not found", status_code=404)
        owner_id = agent.get("user_id")

        name = (name or "").strip()
        if not name:
            raise ApplicationError("Application name is required")
        if await db.get_application_by_name(name, user_id=owner_id) is not None:
            raise ApplicationError(
                f"An application named {name!r} already exists", status_code=409
            )
        files = await bundled_apps.walk(bundled_apps.bundled_dir(slug))
        if not files:
            raise ApplicationError(
                f"This install has no files for {row['name']} to copy", status_code=409
            )

        rt = get_runtime()
        app_dir = await allocate_app_dir(name, owner_id)
        source = bundled_apps.bundled_dir(slug)
        try:
            await rt.make_dirs(owner_id, app_dir)
            for rel, st in files:
                dest = posixpath.join(app_dir, rel)
                await rt.make_dirs(owner_id, posixpath.dirname(dest))
                data = await bundled_apps.install_files.read_file(
                    None, posixpath.join(source, rel)
                )
                await rt.write_file(owner_id, dest, data, mode=st.mode)
        except OSError as e:
            await self._remove_tree(owner_id, app_dir)
            raise ApplicationError(f"Could not copy {row['name']}: {e}", status_code=500) from e

        new_id = uuid.uuid4().hex[:12]
        now = _now()
        await db.save_application(
            app_id=new_id,
            name=name,
            description=row.get("description") or "",
            icon=row.get("icon"),
            agent_id=agent["id"],
            session_id=None,
            app_dir=app_dir,
            entrypoint=row["entrypoint"],
            status=STATUS_BUILDING,
            created_at=now,
            updated_at=now,
            user_id=owner_id,
        )
        # Ready (or not) by the same rule as a build: the entry page is there.
        forked = await self._evaluate(new_id, broadcast=False)
        assert forked is not None  # written immediately above
        await self._broadcast_application("application_created", forked)
        return forked

    # ----------------------------------------------------------------- update

    async def update_application(
        self, app_id: str, user_id: str | None, **fields: Any
    ) -> dict[str, Any]:
        """Rename / re-icon / repoint the entrypoint. The directory never
        moves — `app_dir` is the identity of the files on disk."""
        db = self._require_db()
        row = await self.get_application(app_id, user_id)
        updates: dict[str, Any] = {}
        if row.get("bundled"):
            # The name, icon and pin are the account's; what the app *is* —
            # its description and its entry page — is the install's, and the
            # next startup would put it back anyway (`bundled_apps.sync`).
            shipped_fields = [
                f for f in ("description", "entrypoint") if fields.get(f) is not None
            ]
            if shipped_fields:
                raise ApplicationError(
                    f"{row['name']} ships with Octopus: its "
                    f"{' and '.join(shipped_fields)} cannot be changed — fork it "
                    f"to make a copy you can change",
                    status_code=409,
                )

        if "name" in fields and fields["name"] is not None:
            new_name = str(fields["name"]).strip()
            if not new_name:
                raise ApplicationError("Application name cannot be empty")
            clash = await db.get_application_by_name(
                new_name, user_id=row["user_id"]
            )
            if clash is not None and clash["id"] != app_id:
                raise ApplicationError(
                    f"An application named {new_name!r} already exists",
                    status_code=409,
                )
            updates["name"] = new_name
        if "description" in fields and fields["description"] is not None:
            updates["description"] = str(fields["description"]).strip()
        if "icon" in fields:
            updates["icon"] = fields["icon"]
        if "entrypoint" in fields and fields["entrypoint"] is not None:
            ep = str(fields["entrypoint"]).strip()
            if not is_safe_relative_path(ep):
                raise ApplicationError("entrypoint must be a path inside the app")
            updates["entrypoint"] = ep

        if not updates:
            assert row is not None  # just written above
            return row
        updates["updated_at"] = _now()
        await db.update_application(app_id, **updates)
        # An entrypoint change can flip a failed app to ready (and back), so
        # re-derive rather than trusting the stored status.
        if "entrypoint" in updates:
            await self._evaluate(app_id, broadcast=False)
        updated = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_updated", updated)
        assert updated is not None  # written immediately above
        return updated

    # ---------------------------------------------------------------- archive

    async def set_archived(
        self, app_id: str, archived: bool, user_id: str | None
    ) -> dict[str, Any]:
        """Archive an application (it leaves the sidebar) or restore it.

        Archiving keeps the row AND the files, so restoring is instant and the
        app renders exactly as it did — that's the whole point of archiving
        rather than deleting. A restore refuses a name a live application has
        taken since, matching create's uniqueness rule.
        """
        db = self._require_db()
        row = await self.get_application(app_id, user_id)
        if bool(row["archived"]) == archived:
            assert row is not None  # just written above
            return row
        if not archived and row.get("bundled") and not bundled_apps.shipped(row["bundled"]):
            raise ApplicationError(
                f"{row['name']} no longer ships with this version of Octopus",
                status_code=409,
            )
        if not archived:
            clash = await db.get_application_by_name(
                row["name"], user_id=row["user_id"]
            )
            if clash is not None and clash["id"] != app_id:
                raise ApplicationError(
                    f"An application named {row['name']!r} already exists — "
                    f"rename it before restoring this one",
                    status_code=409,
                )
        await db.update_application(
            app_id, archived=1 if archived else 0, updated_at=_now()
        )
        if not archived:
            # Restoring is choosing to use it again: it comes back to the
            # sidebar (where it was, if it was pinned when it left).
            await db.set_application_pinned(app_id, True)
        updated = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application(
            "application_archived" if archived else "application_updated",
            updated,
        )
        assert updated is not None  # written immediately above
        return updated

    # ------------------------------------------------------------------ pins

    async def set_pinned(
        self, app_id: str, pinned: bool, user_id: str | None
    ) -> dict[str, Any]:
        """Pin an application to the sidebar or unpin it (sidebar-pins.md).

        Only where it is *shown* changes — an unpinned app still serves, its
        backend still runs, and the Applications page still lists it.
        """
        db = self._require_db()
        row = await self.get_application(app_id, user_id)
        if row["archived"]:
            raise ApplicationError("Restore the application before pinning it")
        await db.set_application_pinned(app_id, pinned)
        updated = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_updated", updated)
        assert updated is not None  # written immediately above
        return updated

    async def set_allow_notifications(
        self, app_id: str, allowed: bool, user_id: str | None
    ) -> dict[str, Any]:
        """The person's grant for this app to tell them on their devices
        (agent-notify.md §8). Any of their apps, archived ones too: a grant
        taken back must not need the app restored first."""
        db = self._require_db()
        await self.get_application(app_id, user_id)
        await db.set_application_allow_notifications(app_id, allowed)
        updated = await db.get_application(app_id, user_id=user_id)
        await self._broadcast_application("application_updated", updated)
        assert updated is not None  # written immediately above
        return updated

    async def reorder_pins(
        self, ordered_ids: list[str], user_id: str | None
    ) -> list[dict[str, Any]]:
        """Set the sidebar order of the pinned applications; returns every
        live application. Every id must name a pinned, live one, once — and
        one of this account's, so an id from another account is "not a pinned
        application" rather than a row this reorders."""
        db = self._require_db()
        if len(set(ordered_ids)) != len(ordered_ids):
            raise ApplicationError("An application appears twice in the order")
        before = {
            a["id"]: a for a in await db.load_applications(user_id=user_id)
        }
        stray = [
            i for i in ordered_ids if i not in before or not before[i]["pinned"]
        ]
        if stray:
            raise ApplicationError(
                f"Not a pinned application: {', '.join(stray)}"
            )
        await db.reorder_application_pins(ordered_ids)
        after = await db.load_applications(user_id=user_id)
        # Other clients mirror rows from these events; only the rows whose
        # position actually moved need to travel.
        for row in after:
            if row["pin_order"] != before[row["id"]]["pin_order"]:
                await self._broadcast_application("application_updated", row)
        return after

    # ----------------------------------------------------------------- delete

    async def delete_application(
        self, app_id: str, *, keep_files: bool = False, user_id: str | None
    ) -> None:
        """Drop the row and (by default) the directory. The build session is
        never deleted — sessions are history.

        The app's *conversations* are the exception (app-agent-access.md §3):
        they belong to a program that no longer exists, they can't be reached
        once its `/apps/{id}/` surface is gone, and leaving them would grow a
        pile of threads nothing points at. Archiving doesn't touch them — a
        restored app finds its history where it left it.
        """
        db = self._require_db()
        row = await self.get_application(app_id, user_id)
        if row.get("bundled"):
            if bundled_apps.shipped(row["bundled"]):
                raise ApplicationError(
                    f"{row['name']} ships with Octopus and cannot be deleted — "
                    f"archive it to put it away",
                    status_code=409,
                )
            # No longer shipped: the row may go, but its directory is the
            # install's (or gone), never the account's to remove.
            keep_files = True

        from .app_agent import app_agent_manager

        try:
            await app_agent_manager.delete_conversations_for_app(app_id, owner=row.get("user_id"))
        except Exception:
            logger.exception(
                "failed deleting agent conversations for application %s", app_id
            )

        # Stop the backend FIRST. A running server outlives its application
        # otherwise: nothing points at it any more, so neither the reaper nor
        # shutdown can reach it, and it keeps holding its port and its files
        # open while we delete the directory underneath it.
        try:
            from .app_backends import backend_supervisor

            await backend_supervisor.stop(app_id)
        except Exception:
            logger.exception("failed stopping backend for application %s", app_id)

        if not keep_files:
            app_dir = row["app_dir"]
            owner = row.get("user_id")
            if await is_inside_root(owner, app_dir):
                # The data and runtime directories are siblings, so removing
                # the code directory leaves them behind. Deleting an
                # application means deleting its state too.
                for d in (app_dir, data_dir_for(app_dir), runtime_dir_for(app_dir)):
                    if d == app_dir or await is_inside_root(owner, d):
                        await self._remove_tree(owner, d)
            else:
                logger.warning(
                    "Refusing to delete application dir outside the managed "
                    "root: %s",
                    app_dir,
                )
        await db.delete_application(app_id)
        await self._broadcast_application("application_deleted", row)

    # ------------------------------------------------------------- build eval

    @staticmethod
    async def _remove_tree(owner: TenantId, path: str) -> None:
        """Best-effort: the row goes either way, so a failure is logged."""
        try:
            await get_runtime().remove(owner, path, recursive=True)
        except OSError:
            logger.warning("could not remove %s", path, exc_info=True)

    async def entrypoint_path(self, row: dict[str, Any]) -> str | None:
        """Absolute path of the app's entry file, or None if it escapes."""
        f = app_files(row)
        return await resolve_within(f.tenant, f.root, row["entrypoint"], files=f.source)

    async def is_built(self, row: dict[str, Any]) -> bool:
        path = await self.entrypoint_path(row)
        if path is None:
            return False
        f = app_files(row)
        st = await f.source.stat(f.tenant, path)
        return st is not None and st.kind == "file"

    async def refresh_icons(self) -> int:
        """Re-discover every live application's own icon. Returns how many changed.

        Discovery otherwise only happens in `_evaluate`, i.e. after a build —
        which would leave every application that already exists showing the
        generic fallback until someone happened to rebuild it. Running this at
        startup means an app that already ships a logo picks it up with no user
        action, and one whose icon was deleted outside a build stops pointing at
        a file that isn't there.

        Touches only `icon_src`; a user's emoji and the app's status are left
        exactly as they are.
        """
        db = self._require_db()
        changed = 0
        for row in await db.load_applications(include_archived=False, user_id=UNSCOPED):  # unscoped: refreshes every account's app icons at startup
            f = app_files(row)
            try:
                found = await discover_icon_src(
                    f.tenant, f.root, row["entrypoint"], files=f.source
                )
            except Exception:
                logger.exception(
                    "icon refresh failed for application %s", row["id"]
                )
                continue
            if found != row.get("icon_src"):
                await db.update_application(row["id"], icon_src=found)
                changed += 1
        if changed:
            logger.info("refreshed the icon on %d application(s)", changed)
        return changed

    async def _evaluate(
        self, app_id: str, *, error: str | None = None, broadcast: bool = True
    ) -> dict[str, Any] | None:
        """Derive terminal status from the filesystem: the entrypoint exists →
        `ready`, it doesn't → `failed`. `error` is the turn-level failure
        message, used only when the entrypoint is also missing (an agent can
        hit an error *after* writing a perfectly good app)."""
        db = self._require_db()
        row = await db.get_application(app_id, user_id=UNSCOPED)  # unscoped: re-derives status after any build turn, on the server's behalf
        if row is None or row.get("bundled"):
            # A bundled app is never built here; its status is the install's
            # (`bundled_apps.sync`).
            return row
        built = await self.is_built(row)
        if built:
            fields = {
                "status": STATUS_READY,
                "error": None,
                "last_built_at": _now(),
            }
        else:
            fields = {
                "status": STATUS_FAILED,
                "error": error
                or (
                    f"The build finished but {row['entrypoint']} was never "
                    f"written. Ask for changes to try again."
                ),
            }
        # Re-discover the app's own icon on every evaluation, including a
        # failed one: an agent can write a perfectly good logo in a build that
        # also errored, and an icon deleted since the last build must clear
        # rather than linger. Never touches `icon` — a user's typed emoji is
        # theirs and always wins in the UI.
        try:
            fields["icon_src"] = await discover_icon_src(
                row.get("user_id"), row["app_dir"], row["entrypoint"]
            )
        except Exception:
            logger.exception("icon discovery failed for application %s", app_id)

        # A build turn rewrote the code, so a backend still running is running
        # the old one, and its dependencies may have changed
        # (application-backends.md §6).
        try:
            from .app_backends import backend_supervisor

            await backend_supervisor.on_rebuild(app_id, row["app_dir"])
        except Exception:
            logger.exception("failed restarting backend for application %s", app_id)

        fields["updated_at"] = _now()
        await db.update_application(app_id, **fields)
        updated = await db.get_application(app_id, user_id=row.get("user_id"))
        if broadcast:
            await self._broadcast_application("application_updated", updated)
        return updated

    async def _on_broadcast(self, msg: dict[str, Any]) -> None:
        """Watch the session bus for build-session turns.

        `status: running` means a build turn started (this is how a change
        typed directly into the build session's chat still flips the badge to
        "building"); `result` / `error` end one and hand status over to the
        filesystem check.
        """
        sid = msg.get("session_id")
        if not sid or self.db is None:
            return
        kind = msg.get("type")
        if kind not in ("status", "result", "error"):
            return
        if kind == "status" and msg.get("status") != "running":
            return
        try:
            rows = await self.db.get_applications_for_session(sid)
        except Exception:
            logger.exception("application lookup failed for session %s", sid)
            return
        for row in rows:
            try:
                if kind == "status":
                    if row["status"] == STATUS_BUILDING:
                        continue
                    await self.db.update_application(
                        row["id"], status=STATUS_BUILDING, updated_at=_now()
                    )
                    updated = await self.db.get_application(row["id"], user_id=row.get("user_id"))
                    await self._broadcast_application("application_updated", updated)
                elif kind == "result":
                    err = (
                        "The build turn ended with an error."
                        if msg.get("is_error")
                        else None
                    )
                    await self._evaluate(row["id"], error=err)
                else:  # error
                    await self._evaluate(
                        row["id"], error=str(msg.get("message") or "build error")
                    )
            except Exception:
                logger.exception("application %s status update failed", row["id"])

    # ---------------------------------------------------------------- prompts

    @staticmethod
    def compose_build_prompt(
        *,
        name: str,
        description: str,
        app_dir: str,
        entrypoint: str = DEFAULT_ENTRYPOINT,
        instructions: str = "",
    ) -> str:
        """The brief handed to the agent on the first build turn.

        The constraints aren't stylistic — they're what makes the result
        renderable at all: Octopus serves the directory as static files inside
        an iframe, with no build step and no server (applications.md §6).
        """
        extra = (instructions or "").strip()
        extra_block = f"\n\nAdditional instructions from the user:\n{extra}" if extra else ""
        return (
            f"Build a web application called \"{name}\".\n\n"
            f"What the user wants:\n{description}{extra_block}\n\n"
            f"Build it in this directory (it already exists and is your "
            f"working directory):\n  {app_dir}\n\n"
            f"How it will be run — this is a hard contract, not a preference:\n"
            f"- Octopus serves this directory as STATIC FILES and renders it "
            f"inside an iframe. There is no build step, no dev server, and no "
            f"backend.\n"
            f"- The entry point MUST be `{entrypoint}` at the root of that "
            f"directory, loadable directly by a browser.\n"
            f"- Plain HTML/CSS/JS (ES modules are fine). Any library must come "
            f"from a CDN <script>/<link> tag or be vendored as a file in the "
            f"directory. Never require `npm install`, bundling, or a "
            f"transpile step.\n"
            f"- Persist state in the browser (localStorage) — there is no "
            f"server to talk to.\n"
            f"- It is rendered at whatever size the pane happens to be, so it "
            f"must look right on both a wide desktop pane and a ~400px phone "
            f"width.\n"
            f"- Make it genuinely good: real layout, real styling, real empty "
            f"states. Not a wireframe.\n"
            f"\nIf it needs SERVER-SIDE work — running a program, talking to "
            f"a service that blocks browser requests, or storing more than a "
            f"few megabytes — it can have a real backend:\n"
            f"- Write an executable `start.sh` at the root that starts a "
            f"server in the FOREGROUND on `127.0.0.1:$PORT`. Use `exec` so "
            f"the server IS the process; a script that backgrounds it and "
            f"returns looks like a crash to Octopus.\n"
            f"- Put dependency installation in an executable `install.sh`, "
            f"installing into `$APP_RUNTIME_DIR`. It runs before the first "
            f"start and after every rebuild, so keep it idempotent.\n"
            f"- Keep the app's own data in `$APP_DATA_DIR`. A rebuild rewrites "
            f"your code and never touches that directory — anything you want "
            f"to survive goes there, nowhere else.\n"
            f"- The page reaches the backend at `api/…` relative to itself "
            f"(Octopus proxies `/apps/<id>/api/*`). Everything else is served "
            f"as a static file from this directory.\n"
            f"- No backend? Don't write the scripts. A static app stays "
            f"static.\n\n"
            f"It can also TALK TO THE USER'S OWN AGENTS. If the app is about "
            f"discussing, summarizing, explaining, drafting or deciding "
            f"anything, use this rather than shipping an API key for some "
            f"other model — there is no key to configure and the user's "
            f"agents already have their tools and memory:\n"
            f"- `POST agent/ask` (relative to the page) with JSON "
            f"`{{message, context?, conversation_id?, agent?, title?}}` "
            f"returns `{{conversation_id, reply}}`. `context` is the material "
            f"— the article, the selection, the row — kept separate from the "
            f"person's message.\n"
            f"- `POST agent/chat` takes the same body and streams the answer "
            f"back as Server-Sent Events: `conversation` (carries the id), "
            f"`delta` (text as it is written), `message`, `tool`, then one "
            f"`done` or `error`. Use it for anything chat-shaped; a reply "
            f"that appears word by word is the difference between fast and "
            f"broken.\n"
            f"- Keep the `conversation_id` from the first reply and send it "
            f"back with every later message — that is what makes it a "
            f"conversation instead of a series of strangers. "
            f"`GET agent/conversations` and "
            f"`GET agent/conversations/<id>` restore the panel after a "
            f"reload; `GET agent/agents` lists who can be addressed by name "
            f"(omit `agent` to get this application's own).\n"
            f"- From a backend script, the same API is at "
            f"`$OCTOPUS_AGENT_API` with the header "
            f"`X-Octopus-App-Token: $OCTOPUS_APP_TOKEN`.\n"
            f"- `agent/` and `api/` are reserved prefixes: don't put files "
            f"there.\n"
            f"- The agent replies in prose and will not edit this app's code "
            f"— that happens in this build session, not through the running "
            f"app.\n\n"
            f"MAKE ITS PAGES LINKABLE. The user's agents can hand them a link "
            f"to a page in this app — a note, a record, a search — that opens "
            f"it in the side panel beside the conversation:\n"
            f"- Route by the URL hash (`#/item/42`, `#/search/term`): read "
            f"`location.hash` on load and on every `hashchange`, and update it "
            f"as the user moves around, so every page has an address.\n"
            f"- Declare those pages in an `octopus.json` at the root, so an "
            f"agent knows they exist:\n"
            f"    {{\"links\": [{{\"target\": \"#/item/{{id}}\", "
            f"\"describe\": \"One item, by its id\"}}], \"navigate\": \"hash\"}}\n"
            f"  `{{placeholders}}` say what an agent fills in; `\"navigate\": "
            f"\"hash\"` tells Octopus it can move the open app to another page "
            f"by setting the hash, without reloading it.\n"
            f"- When the page changes, tell Octopus where you are so the panel "
            f"shows it: `parent.postMessage({{type: \"octopus:v1:location\", "
            f"target: location.hash, title: <the page's title>}}, "
            f"location.origin)`.\n"
            f"- An app with a single page needs none of this; it opens at its "
            f"front page.\n\n"
            f"GIVE THE AGENTS TOOLS, if the app has a backend and something "
            f"an agent would want to do with it — search it, read a record, "
            f"start a job. The user's agents find each tool with `octox apps "
            f"tools <app>` and run it with `octox apps call <app> <name>`; it "
            f"runs on your backend, and answers "
            f"with text for the agent and, if you like, a CARD the user sees "
            f"in the conversation:\n"
            f"- Declare them in the same `octopus.json` (at most 8):\n"
            f"    {{\"tools\": [{{\"name\": \"search_items\", "
            f"\"description\": \"Find items by text. Returns the matches.\", "
            f"\"input_schema\": {{\"type\": \"object\", \"properties\": "
            f"{{\"query\": {{\"type\": \"string\"}}}}, \"required\": "
            f"[\"query\"]}}, \"endpoint\": \"api/tools\"}}]}}\n"
            f"  `name` is `[a-z][a-z0-9_]` up to 32; the description is what "
            f"an agent reads to decide when to call it, so say what it does "
            f"and returns; `input_schema` is JSON Schema (Octopus checks the "
            f"arguments against it before your backend sees them); "
            f"`endpoint` is a path under `api/`.\n"
            f"- Octopus POSTs `{{tool, arguments, card_id, session_id}}` to the "
            f"endpoint with the header `X-Octopus-App-Token` (equal to your "
            f"`$OCTOPUS_APP_TOKEN` — check it), and waits up to 60 s for JSON "
            f"`{{\"text\": \"…\", \"card\": {{…}}}}`. `text` is required "
            f"(what the agent reads); `card` is optional.\n"
            f"- A card is DATA, never HTML: Octopus draws it. Pick one "
            f"`layout` and fill its slots; every card has `title`, an "
            f"optional `subtitle` and `status` `{{label, tone: "
            f"ok|warn|error|busy}}`, and up to 3 `actions`, each a `label` "
            f"with exactly one of `open` (a page of this app, beside the "
            f"chat), `full` (the same, full width) or `send` (text sent as "
            f"the user's next message, on their click):\n"
            f"    `list` — `items`: up to 5 `{{title, subtitle?, target?}}`, a "
            f"target being a page of this app (e.g. `#/item/42`);\n"
            f"    `summary` — `fields`: up to 6 `{{label, value}}`;\n"
            f"    `media` — `image`: a path to a file of this app, plus "
            f"`caption` (no external URLs);\n"
            f"    `progress` — `progress`: `{{value: 0..1 or null, label}}`, "
            f"plus up to 3 `fields`.\n"
            f"  Keep it under 4 KB. Strings are capped (title 120, values "
            f"200).\n"
            f"- A card can be UPDATED after the call — a long job reports "
            f"progress and ends ok or error: `PUT $OCTOPUS_CARDS_API/<card_id>` "
            f"with the same token header and `{{\"card\": {{…}}, \"version\": "
            f"<current + 1>}}` (the call's own answer is version 1). A 409 "
            f"means the version moved; read it from the answer and retry. "
            f"An update keeps the card's SHAPE — same layout, no more list "
            f"items than the first version had, the same number of fields, "
            f"and actions present or absent as before — so reserve rows up "
            f"front. A tool that takes longer than a few seconds should "
            f"answer at once with a `progress` card and finish through "
            f"updates.\n"
            f"- `octopus/` joins `api/` and `agent/` as a reserved prefix.\n"
            f"- A tool may come with a PAGE instead, when the user has to DO "
            f"something a card cannot hold — pick from many, edit, arrange, "
            f"confirm with a preview. A card SHOWS; a page is for doing. Name "
            f"it on the tool: `\"view\": {{\"page\": \"plugins/pick.html\"}}`, "
            f"a file of this app. It is an MCP App (the open MCP Apps "
            f"standard; build it with `@modelcontextprotocol/ext-apps`'s "
            f"`App`): Octopus draws it under the call, apart from Octopus "
            f"(another origin, no cookies, no network unless the view "
            f"declares `\"csp\": {{\"connectDomains\": [\"https://…\"]}}`), "
            f"gives it the call's arguments and result (your answer's `text` "
            f"and, if you add it, `structuredContent`: JSON for the page), "
            f"and lets it call this app's own tools (`app.callServerTool`), "
            f"read this app's files (`ui://<app>/<path>`), and ask to send a "
            f"message as the user, which Octopus asks the user about first.\n\n"
            f"It can USE THE USER'S CONNECTORS that run actions — EndlexAPI's "
            f"deploys and rollbacks, for one — without holding any credential. "
            f"The user enables a connector for this app in its settings; then:\n"
            f"- `GET connectors` (relative to the page) lists the enabled ones: "
            f"`[{{id, kind, label, needs_reconnect, actions: [{{name, "
            f"description, input_schema, confirm}}]}}]`.\n"
            f"- `POST connectors/<id>/actions/<name>` with JSON `{{\"args\": "
            f"{{…}}}}` runs one and answers `{{\"text\": \"…\"}}`; an error "
            f"is a non-2xx with `detail`. The arguments are checked against "
            f"`input_schema`.\n"
            f"- An action with `confirm: true` moves something live. Run it "
            f"only from the PAGE, behind a button and an explicit \"are you "
            f"sure\" naming what it does. The backend reaches the same API at "
            f"`$OCTOPUS_CONNECTORS_API` with the header "
            f"`X-Octopus-App-Token: $OCTOPUS_APP_TOKEN` and may run every "
            f"other action, but is refused these, because an agent can reach "
            f"a backend through the app's tools.\n"
            f"- `connectors/` is a reserved prefix too.\n\n"
            f"It can TELL THE USER on their devices, if it has a backend and "
            f"something happens that they would want to know now — a job done, "
            f"a watched value crossing its line — and only once the user allows "
            f"it: they turn it on for this app on Octopus's Notifications page; "
            f"it is off until they do:\n"
            f"- `POST $OCTOPUS_NOTIFY_API` with the header "
            f"`X-Octopus-App-Token: $OCTOPUS_APP_TOKEN` and JSON `{{\"title\": "
            f"\"…\", \"body\": \"…\", \"quiet\": false}}` (title up to 120 "
            f"characters, body up to 400; `quiet` makes no sound). It answers "
            f"`{{sent, delivered_count, remaining_this_hour}}`; a tap opens this "
            f"app.\n"
            f"- 403 means the user has not allowed it: say so in the app's own "
            f"page, and never retry. 429 means it has told them 10 times this "
            f"hour, the most an app may. `GET $OCTOPUS_NOTIFY_API` says "
            f"`{{allowed, remaining_this_hour}}` without sending anything.\n"
            f"- Tell them only what cannot wait; everything else belongs in the "
            f"app, for them to read when they open it.\n\n"
            f"- Give it an icon: either `icon.svg` at the root (square, and "
            f"legible at 22px), or a `<link rel=\"icon\">` in "
            f"`{entrypoint}` pointing at a file in this directory. Octopus "
            f"picks it up automatically and shows it in the sidebar, so the "
            f"app isn't anonymous there.\n"
            f"- Also ship `apple-touch-icon.png` for phone home screens, and "
            f"link it from `{entrypoint}`:\n"
            f"    <link rel=\"apple-touch-icon\" href=\"apple-touch-icon.png\">\n"
            f"  Four rules that are easy to get wrong: it must be a **PNG** "
            f"(Safari ignores SVG here); **opaque**, with no alpha (iOS "
            f"composites transparency onto black); **180x180**; and "
            f"**full-bleed square** with no rounded corners of its own (iOS "
            f"applies its own mask, and your corners would show as dark "
            f"notches). Keep the href RELATIVE — an absolute "
            f"`/apple-touch-icon.png` resolves against Octopus, not your "
            f"app.\n\n"
            f"When you're done, verify `{entrypoint}` exists in that directory "
            f"and end with a one-paragraph summary of what you built."
        )

    @staticmethod
    def compose_change_prompt(
        *, request: str, app_dir: str, entrypoint: str = DEFAULT_ENTRYPOINT
    ) -> str:
        """Follow-up turn in the same build session — the agent already has the
        original brief in its transcript, so this stays short."""
        return (
            f"Update the application in {app_dir}.\n\n"
            f"Requested change:\n{request}\n\n"
            f"The same contract still applies: `{entrypoint}` stays the entry "
            f"point, the page is served as static files with no build step, "
            f"and anything server-side goes through the `start.sh` / "
            f"`install.sh` scripts (data in `$APP_DATA_DIR`). "
            f"When you're done, verify `{entrypoint}` still exists and briefly "
            f"say what changed."
        )

    # -------------------------------------------------------------- broadcast

    async def _broadcast_application(self, kind: str, row: dict[str, Any] | None) -> None:
        """Push a row change to every WS client. No `session_id` key: these are
        global events (the sidebar shows applications regardless of which
        session is open), and the client's snapshot-dedup only applies to
        events that carry one."""
        if self.session_mgr is None or row is None:
            return
        await self.session_mgr._broadcast(
            {"type": kind, "application_id": row["id"], "application": row},
            # As for agents: the row carries its owner, so the frame says whose
            # it is rather than leaving the bus to guess from a session that
            # is not there (multi-tenancy.md §7).
            user_id=row.get("user_id"),
        )


application_manager = ApplicationManager()
