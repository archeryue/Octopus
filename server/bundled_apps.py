"""Bundled Applications (docs/plans/apps-in-the-conversation.md §7).

An application that ships with Octopus rather than being built by an agent:
its source is in the repository at ``apps/<slug>/``, it is served read-only
from the install, and it changes when Octopus is upgraded — never because a
build turn rewrote it.

Each account gets **one row** per bundled app (``applications.bundled`` is the
slug), so the user can pin, unpin, rename, re-icon and archive it like any
other application. What makes the row different:

  * its files are the install's, read on this box through `InstallFiles` — not
    a directory in the account's runtime, so no account can write to them;
  * it has no build session and no backend; "change it" is **Fork**, which
    copies it into an ordinary app the account owns (`ApplicationManager.fork`);
  * it cannot be deleted while it ships. Archiving hides it, and an upgrade
    that stops shipping one archives every row of it.

The rows are made in two places, both idempotent: `sync` at startup (every
account, and the install itself before accounts exist) and `install_for` when
an account is created.
"""

from __future__ import annotations

import logging
import posixpath
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .runtime import DirEntry, FileStat, TenantId
from .runtime.local_files import LocalFiles
from .scoping import UNSCOPED

if TYPE_CHECKING:
    from .database import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BundledApp:
    """One application the install ships. `pinned` is where a new account
    finds it: Artifacts is in the sidebar from the start, anything else is on
    the Applications page until the user pins it."""

    slug: str
    name: str
    description: str
    pinned: bool = False
    entrypoint: str = "index.html"
    #: For whoever operates the install — an admin, or the operator before
    #: accounts — and no one else: installed for them alone, and archived for
    #: an account that is not one (its data answers an admin only).
    admin_only: bool = False


#: Every application this version of Octopus ships, in sidebar order.
BUNDLED_APPS: tuple[BundledApp, ...] = (
    BundledApp(
        slug="artifacts",
        name="Artifacts",
        description=(
            "Every file your agents published for you to look at, and every "
            "file you sent them — by conversation, agent and kind."
        ),
        pinned=True,
    ),
    BundledApp(
        slug="agent-board",
        name="AgentBoard",
        description=(
            "Every Agent's work in one place, as it happens: what is running, "
            "what needs you, and what each session last did."
        ),
        pinned=True,
    ),
    BundledApp(
        slug="usage",
        name="Usage",
        description=(
            "What your engines and Agents spent: tokens by engine, Agent and "
            "model, per day or week, with their API list-price equivalent."
        ),
        pinned=True,
    ),
    BundledApp(
        slug="monitor",
        name="Monitor",
        description=(
            "The install's own numbers: activity, turns and their latency, the "
            "errors seen most, and the memory its engines use."
        ),
        pinned=True,
        admin_only=True,
    ),
)

#: Where their source is: the repository's (and the image's) `apps/`. Read at
#: call time by `bundled_dir`, so a test can point it at a directory of its own.
INSTALL_APPS_DIR = str(Path(__file__).resolve().parent.parent / "apps")


def shipped(slug: str | None) -> BundledApp | None:
    """The bundled app `slug` names, if this install still ships it."""
    if not slug:
        return None
    return next((b for b in BUNDLED_APPS if b.slug == slug), None)


def bundled_dir(slug: str) -> str:
    return posixpath.join(INSTALL_APPS_DIR, slug)


class InstallFiles:
    """The install's own files, in the shape of a runtime's read operations.

    A bundled app's source is part of Octopus — like `web/dist`, which the
    server has always served from its own disk — so it is read here and not
    through the account's runtime: under a remote runtime the account's
    machine does not have it, and should not be able to change it. Read-only
    on purpose: there is no write here for a caller to reach for. The tenant
    is accepted and ignored, so this stands wherever a runtime would.
    """

    def __init__(self) -> None:
        self._files = LocalFiles()

    async def stat(self, tenant: TenantId, path: str) -> FileStat | None:
        return await self._files.stat(path)

    async def realpath(self, tenant: TenantId, path: str) -> str:
        return await self._files.realpath(path)

    async def read_file(
        self, tenant: TenantId, path: str, *, offset: int = 0, length: int = -1
    ) -> bytes:
        return await self._files.read_file(path, offset=offset, length=length)

    async def list_dir(self, tenant: TenantId, path: str) -> list[DirEntry]:
        return await self._files.list_dir(path)


install_files = InstallFiles()


async def walk(root: str) -> list[tuple[str, FileStat]]:
    """Every regular file under `root`, as (path relative to it, stat), in a
    stable order. Symlinks are not followed out of the tree: a link whose
    target is outside `root` is skipped, so a fork can never copy a file the
    app does not contain."""
    base = await install_files.realpath(None, root)
    out: list[tuple[str, FileStat]] = []

    async def visit(rel: str) -> None:
        here = posixpath.join(base, rel) if rel else base
        for entry in sorted(await install_files.list_dir(None, here), key=lambda e: e.name):
            child_rel = posixpath.join(rel, entry.name) if rel else entry.name
            real = await install_files.realpath(None, posixpath.join(base, child_rel))
            if real != base and not real.startswith(base.rstrip("/") + "/"):
                continue
            st = await install_files.stat(None, real)
            if st is None:
                continue
            if st.kind == "dir":
                await visit(child_rel)
            elif st.kind == "file":
                out.append((child_rel, st))

    if (await install_files.stat(None, base)) is not None:
        await visit("")
    return out


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


async def _shipped_state(app: BundledApp) -> dict[str, Any]:
    """What the row should say about the files as this install has them:
    ready when the entry page is there, and "built" when its newest file was
    written — so an upgrade that changes the app reloads an open frame and
    busts the icon's cache, exactly as a rebuild does for an ordinary app."""
    root = bundled_dir(app.slug)
    files = await walk(root)
    names = {rel for rel, _ in files}
    if app.entrypoint in names:
        newest = max(st.mtime for _, st in files)
        return {"status": "ready", "error": None, "last_built_at": _iso(newest)}
    return {
        "status": "failed",
        "error": f"This install is missing apps/{app.slug}/{app.entrypoint}.",
        "last_built_at": None,
    }


async def _free_name(db: Database, name: str, user_id: TenantId) -> str:
    """`name`, or the first of "Name (Octopus)", "Name (Octopus) 2", … the
    account has no live app called. A user who already built an app called
    Artifacts keeps theirs exactly as it is."""
    candidates = [name, f"{name} (Octopus)"]
    n = 2
    while True:
        for candidate in candidates:
            if await db.get_application_by_name(candidate, user_id=user_id) is None:
                return candidate
        candidates = [f"{name} (Octopus) {n}"]
        n += 1


async def _operates(db: Database, user_id: TenantId) -> bool:
    """Whether `user_id` operates the install: an admin, or — before accounts,
    `None` — the operator the install token is."""
    if user_id is None:
        return True
    user = await db.get_user(user_id)
    return bool(user and user.get("is_admin"))


async def install_for(db: Database, user_id: TenantId) -> list[dict[str, Any]]:
    """Give `user_id` (None: the install, before accounts) a row for every
    bundled app it has none of. Returns the rows it made.

    "None of" counts archived rows: an app the user put away stays put away.
    The unique index on (owner, bundled) is what makes a race between two
    installs harmless — the second insert fails and is skipped.
    """
    have = {
        r["bundled"]
        for r in await db.load_applications(include_archived=True, user_id=user_id)
        if r.get("bundled")
    }
    operates = await _operates(db, user_id)
    made: list[dict[str, Any]] = []
    for app in BUNDLED_APPS:
        if app.slug in have or (app.admin_only and not operates):
            continue
        state = await _shipped_state(app)
        now = datetime.now(UTC).isoformat()
        app_id = uuid.uuid4().hex[:12]
        try:
            await db.save_application(
                app_id=app_id,
                name=await _free_name(db, app.name, user_id),
                description=app.description,
                app_dir=bundled_dir(app.slug),
                entrypoint=app.entrypoint,
                status=state["status"],
                created_at=now,
                updated_at=now,
                user_id=user_id,
                bundled=app.slug,
                pinned=app.pinned,
                last_built_at=state["last_built_at"],
            )
        except Exception as e:  # the unique index: installed meanwhile
            if "UNIQUE" not in str(e):
                raise
            logger.info("bundled app %s was installed for %s meanwhile", app.slug, user_id)
            continue
        if state["error"]:
            await db.update_application(app_id, error=state["error"])
        row = await db.get_application(app_id, user_id=user_id)
        if row is not None:
            made.append(row)
            logger.info("installed bundled app %s for %s", app.slug, user_id or "the install")
    return made


async def sync(db: Database) -> dict[str, int]:
    """Bring every bundled row in line with what this install ships. Run once
    at startup, before anything serves an application.

    * every account — or, before accounts, the install — gets the bundled
      apps it has no row for (`install_for`);
    * a row whose app still ships is refreshed from the install: its
      description, entry page, directory and status are the shipped ones (an
      upgrade can move the install or change the app). Its name, icon and
      pin are the user's and are left alone;
    * a row whose app no longer ships is archived, not deleted: the user's
      name for it and its place in their history stay where they were.
    """
    owners: list[TenantId] = (
        [u["id"] for u in await db.list_users()] if await db.count_users() else [None]
    )
    installed = 0
    for owner in owners:
        installed += len(await install_for(db, owner))

    refreshed = archived = 0
    states: dict[str, dict[str, Any]] = {}
    for row in await db.load_applications(include_archived=True, user_id=UNSCOPED):  # unscoped: brings every account's bundled rows up to this install
        slug = row.get("bundled")
        if not slug:
            continue
        app = shipped(slug)
        # An app that ships for operators alone, held by an account that does
        # not operate the install, is put away like one that no longer ships.
        if app is not None and app.admin_only and not await _operates(db, row.get("user_id")):
            app = None
        if app is None:
            if not row["archived"]:
                await db.update_application(
                    row["id"], archived=1, updated_at=datetime.now(UTC).isoformat()
                )
                archived += 1
            continue
        if slug not in states:
            states[slug] = await _shipped_state(app)
        want = {
            "description": app.description,
            "entrypoint": app.entrypoint,
            "app_dir": bundled_dir(slug),
            **states[slug],
        }
        changed = {k: v for k, v in want.items() if row.get(k) != v}
        if changed:
            await db.update_application(
                row["id"], **changed, updated_at=datetime.now(UTC).isoformat()
            )
            refreshed += 1
    summary = {"installed": installed, "refreshed": refreshed, "archived": archived}
    if any(summary.values()):
        logger.info("bundled applications: %s", summary)
    return summary
