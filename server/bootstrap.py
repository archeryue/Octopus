"""Turning a single-user install into its first account (multi-tenancy.md §9).

One operation, because the pieces have to happen together or not at all: an
install with a user whose secrets are still keyed to the retired token, or with
rows nobody owns, is worse than either the before or the after.

    create the account  ->  re-key its secrets  ->  adopt its rows
                        ->  remember where it already works

It is a one-way door on a live box, so the order is chosen for what a failure
leaves behind. The account is created first because everything else needs an
owner; the secrets are re-keyed before the rows are adopted because a failure
there must not leave rows pointing at a user whose credentials do not open;
and `extra_roots` is set last because it is the only part that is merely
convenient rather than correct.

Available exactly once: the route that calls this is refused the moment an
account exists, which is also when the legacy token it authenticates with stops
working. The two facts are the same fact.
"""

from __future__ import annotations

import json
import logging
import posixpath
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import settings
from .crypto import decrypt, encrypt
from .runtime import get_runtime
from .scoping import UNSCOPED
from .users import UserError, UserManager

if TYPE_CHECKING:  # annotations only
    from .database import Database

logger = logging.getLogger(__name__)

# The same tables `token_rotation` re-keys, for the same reason: they are
# every ciphertext the key protects.
_SECRET_COLUMNS = (
    ("credential_secrets", "credential_id", "secret_encrypted"),
    ("connector_installation_secrets", "installation_id", "secret_encrypted"),
    ("channel_secrets", "connection_id", "secret_encrypted"),
)

# And the install's own, which move to the **master key** instead: an OAuth
# client is this box's app registration with a provider, not a user's secret, so
# handing it to whoever happens to create the first account would be wrong in
# exactly the way that matters when a second one arrives (multi-tenancy.md §4).
_INSTALL_SECRET_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("connector_oauth_clients", "kind", "client_secret_encrypted"),
)


class BootstrapError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


async def _rekey_secrets(db: Database, old_key: str, new_key: str) -> dict[str, int]:
    """Move every stored secret off the old key. All, or none.

    A user's secrets go to `new_key`, their own DEK; the install's own go to the
    master key, because they belong to the box rather than to the first person
    who claimed it.

    Read and re-key everything before writing anything, which is the lesson
    `token_rotation` already paid for: a row that will not decrypt must cost
    nothing rather than leave the rows before it on the new key and the rows
    after it on the old.
    """
    from .crypto import master_key

    await db._ensure_connected()
    counts: dict[str, int] = {}
    updates: list[tuple[str, str, str, str, str]] = []

    for tables, destination in (
        (_SECRET_COLUMNS, new_key),
        (_INSTALL_SECRET_COLUMNS, master_key()),
    ):
        for table, key_col, secret_col in tables:
            cursor = await db.conn.execute(
                f"SELECT {key_col}, {secret_col} FROM {table}"  # noqa: S608
            )
            counts[table] = 0
            for row_key, ciphertext in await cursor.fetchall():
                if not ciphertext:
                    continue
                try:
                    plaintext = decrypt(ciphertext, old_key)
                except ValueError as exc:
                    raise BootstrapError(
                        f"{table}.{key_col}={row_key!r} could not be decrypted "
                        f"with the current token, so nothing was changed "
                        f"({exc}). Fix or delete that row and try again."
                    ) from exc
                updates.append(
                    (
                        table,
                        key_col,
                        secret_col,
                        row_key,
                        encrypt(plaintext, destination),
                    )
                )
                counts[table] += 1

    for table, key_col, secret_col, row_key, ciphertext in updates:
        await db.conn.execute(
            f"UPDATE {table} SET {secret_col} = ? WHERE {key_col} = ?",  # noqa: S608
            (ciphertext, row_key),
        )
    await db.conn.commit()
    return counts


async def _existing_working_dirs(db: Database) -> list[str]:
    """Every distinct directory this install's sessions already work in.

    They become the first account's `extra_roots`, because confining them to a
    workspace that did not exist when they were created would break live
    sessions on the first turn after the upgrade — including, on the machine
    this was written on, the ones working on Octopus itself.
    """
    rows = await db.load_sessions(include_archived=True, user_id=UNSCOPED)  # unscoped: the upgrade adopts every row; no account exists yet
    roots: list[str] = []
    for row in rows:
        raw = (row.get("working_dir") or "").strip()
        if not raw:
            continue
        path = str(Path(raw).expanduser())
        if path not in roots:
            roots.append(path)
    return roots


async def _move_entries(tenant: str, source: str, destination: str) -> int:
    """Move every entry of `source` into `destination`, in `tenant`'s runtime;
    an entry already at the destination is left where it is. Returns how many
    moved.

    A move rather than a copy: two copies diverging is worse than either. The
    install's files and an account's are on one machine — an install without
    accounts is one box's (multi-tenancy.md §9) — so this is a rename.
    """
    rt = get_runtime()
    st = await rt.stat(tenant, source)
    if st is None or st.kind != "dir":
        return 0
    moved = 0
    for entry in await rt.list_dir(tenant, source):
        target = posixpath.join(destination, entry.name)
        if await rt.stat(tenant, target) is not None:
            continue
        await rt.rename(tenant, posixpath.join(source, entry.name), target)
        moved += 1
    return moved


async def _move_agent_memory(user_id: str) -> int:
    """Move the install's agent memory under the new account. Nothing there is
    the fresh-install case."""
    rt = get_runtime()
    return await _move_entries(
        user_id, str(rt.paths(None).agents), str(rt.paths(user_id).agents)
    )


async def _into_owner(
    owner: str, src: str, dst: str
) -> None:
    """`src` to `dst` in the owner's runtime; when both exist (a crash between
    two moves) the entries are merged and the emptied source dropped."""
    rt = get_runtime()
    if await rt.stat(owner, dst) is None:
        await rt.rename(owner, src, dst)
        return
    await _move_entries(owner, src, dst)
    if not await rt.list_dir(owner, src):
        await rt.remove(owner, src)


async def _subdirs(root: str) -> list[str]:
    rt = get_runtime()
    st = await rt.stat(None, root)
    if st is None or st.kind != "dir":
        return []
    return [e.name for e in await rt.list_dir(None, root) if e.kind == "dir"]


async def move_files_to_owners(db: Any) -> dict[str, int]:
    """Move what each account owns out of the install's shared directories
    into its own (runtime-providers.md §12): a session's uploads and prompt
    spills, and a directory-backed credential's home (a Codex CODEX_HOME, an
    Antigravity home).

    Every account once kept them in the install's one `attachments`,
    `large-prompts`, `codex` and `antigravity` directory, so an install that gained accounts
    before that was fixed has them there still. Run at bootstrap, for what it
    adopts, and at every start, for an install upgraded with the files already
    in place; what nobody owns stays, since the shared directory *is* the
    pre-accounts install's own. Returns how many directories moved, per kind.
    """
    rt = get_runtime()
    users = UserManager(db)
    install = rt.paths(None)
    moved = {"attachments": 0, "large_prompts": 0, "codex_home": 0, "antigravity_home": 0}
    for kind in ("attachments", "large_prompts"):
        root = str(getattr(install, kind))
        for name in await _subdirs(root):
            owner = await db.session_owner(name)
            if owner is None:
                continue
            await _into_owner(
                owner,
                posixpath.join(root, name),
                posixpath.join(str(getattr(rt.paths(owner), kind)), name),
            )
            moved[kind] += 1

    for kind in ("codex_home", "antigravity_home"):
        root = str(getattr(install, kind))
        for name in await _subdirs(root):
            row = await db.get_credential(name, UNSCOPED)  # unscoped: finding each credential's owner
            owner = row.get("user_id") if row else None
            if owner is None:
                continue
            dst = posixpath.join(str(getattr(rt.paths(owner), kind)), name)
            await _into_owner(owner, posixpath.join(root, name), dst)
            # The row names its directory (routers/credentials.py); keep it true.
            await db.update_credential(
                name, secret_encrypted=encrypt(dst, await users.data_key_for(owner))
            )
            moved[kind] += 1

    if any(moved.values()):
        logger.info("moved files to their owners' directories: %s", moved)
    return moved


async def bootstrap_first_account(
    db: Any,
    *,
    username: str,
    password: str,
    adopt: bool = True,
    session_manager: Any = None,
) -> dict[str, Any]:
    """Create the install's first account and hand it everything.

    Returns a summary of what moved, so the operator sees the upgrade rather
    than trusting it.

    `session_manager` is the live one, when there is one. Rows are only half
    the install: the sessions already loaded into memory carry the owner too,
    and a server that is not restarted would go on serving them as unowned.
    """
    users = UserManager(db)
    if await db.count_users() > 0:
        raise BootstrapError(
            "This install already has an account", status_code=409
        )

    try:
        user = await users.create_user(
            username=username, password=password, is_admin=True,
            # Not yet: adopting the rows below brings the install's own
            # Default Agent, and an account has exactly one.
            default_agent=False,
        )
    except UserError as exc:
        raise BootstrapError(exc.message, status_code=exc.status_code) from exc

    summary: dict[str, Any] = {"user_id": user["id"], "username": user["username"]}

    # Secrets before rows: a failure here must not leave rows pointing at an
    # account whose credentials do not open.
    summary["reencrypted"] = await _rekey_secrets(
        db, settings.auth_token, users.data_key(user)
    )

    if adopt:
        summary["adopted"] = await db.adopt_orphan_rows(user["id"])
        roots = await _existing_working_dirs(db)
        if roots:
            await db.update_user_field(user["id"], extra_roots=json.dumps(roots))
        summary["extra_roots"] = roots
        summary["agent_memory_moved"] = await _move_agent_memory(user["id"])
        await get_runtime().provision(user["id"])
        summary["files_moved"] = await move_files_to_owners(db)
        if session_manager is not None:
            summary["live_sessions_adopted"] = session_manager.adopt_orphan_sessions(
                user["id"]
            )

    # The adopted agent when there was one; a fresh one when nothing was
    # adopted (or the install never had one).
    summary["default_agent"] = (await users.ensure_default_agent(user["id"]))["id"]
    # The install's bundled apps came over with the orphan rows; anything it
    # had none of (an install that never started this version) is made now.
    from . import bundled_apps

    summary["bundled_apps_installed"] = len(await bundled_apps.install_for(db, user["id"]))

    logger.info("bootstrapped the first account: %s", summary)
    return summary
