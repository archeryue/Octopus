"""Where a user's files live, and where a session is allowed to work.

Single-user Octopus put everything under one set of directories and let a
session name any absolute path on the box as its working directory. Neither
survives accounts (multi-tenancy.md §6):

* every directory becomes a function of a user, so one account's agent memory,
  applications and uploads cannot be another's;
* a working directory has to resolve *inside* that user's workspace, or the
  first thing an agent does with a shell is read someone else's.

Both eras are the same shape. `paths_for(None)` — the pre-accounts install —
answers the directories Octopus has always used, and confinement is off,
because there is no owner to confine to and the one operator's existing
sessions point wherever they already point. From the first account on, every
answer is per-user and confinement is on.

**Symlinks are resolved before the check, not after.** A check against the
literal path is decoration: `ln -s /home/someone-else ~/work/theirs` walks
straight through it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import settings


class WorkspaceError(Exception):
    """A path outside what this account may reach."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class UserPaths:
    """One account's corner of the disk."""

    workspace: Path
    agents: Path
    applications: Path
    attachments: Path
    large_prompts: Path
    codex_home: Path
    # The account's skills library (skills.md §4).
    skills: Path
    # One home per Antigravity sign-in (`<id>/.gemini/`), as `codex_home` is
    # one CODEX_HOME per Codex sign-in.
    antigravity_home: Path
    # A full-copy /fork's private copy of its working directory
    # (session-fork.md): one account's files, so under that account.
    forks: Path
    # The account's session history (runtime-providers.md §14) — a *file*,
    # LocalRuntime's SQLite store of every transcript the account has.
    history: Path

    def ensure(self) -> UserPaths:
        for path in (
            self.workspace,
            self.agents,
            self.applications,
            self.attachments,
            self.large_prompts,
            self.codex_home,
            self.antigravity_home,
            self.forks,
            self.history.parent,
        ):
            path.mkdir(parents=True, exist_ok=True)
        return self


def _expand(raw: str) -> Path:
    """A configured directory, absolute. One given relative, as the default
    workspace is (`.`), means the server's own directory, and is said so once,
    here: a runtime takes no relative path, since it would mean another place on
    another machine."""
    return Path(raw).expanduser().absolute()


def user_root(user_id: str) -> Path:
    return _expand(settings.users_root) / user_id


def paths_for(user_id: str | None) -> UserPaths:
    """Where this account's files live — or the install's, before accounts.

    The pre-accounts answer is deliberately the legacy layout rather than a
    `users/None/` directory: an install being upgraded must keep reading the
    agent memory and applications it already has, and moving them is §9's job,
    done once and deliberately, not something path resolution does by surprise.
    """
    if user_id is None:
        return UserPaths(
            workspace=_expand(settings.default_working_dir),
            agents=_expand(settings.agents_dir),
            applications=_expand(settings.applications_dir),
            attachments=_expand(settings.attachments_dir),
            large_prompts=_expand(settings.large_prompts_dir),
            codex_home=_expand(settings.codex_home_dir),
            skills=_expand(settings.skills_dir),
            antigravity_home=_expand(settings.antigravity_home_dir),
            forks=_expand(settings.fork_dir),
            history=_expand(settings.history_db_path),
        )
    root = user_root(user_id)
    return UserPaths(
        workspace=root / "workspace",
        agents=root / "agents",
        applications=root / "applications",
        attachments=root / "attachments",
        large_prompts=root / "large-prompts",
        codex_home=root / "codex",
        skills=root / "skills",
        antigravity_home=root / "antigravity",
        forks=root / "forks",
        history=root / "history.db",
    )


async def normalise_root(raw: str, tenant: str | None) -> Path:
    """Vet one `extra_roots` entry for `tenant`, or raise `WorkspaceError`.

    An extra root is a hole in the confinement, so the rules are about what the
    hole may be rather than about typos:

    * **Absolute**, because a relative path means something different depending
      on where the server was started. `~` is the runtime's home.
    * **Real, and a directory** — a path that does not exist yet would be
      allowed to become anything later, including a symlink somewhere else.
    * **Resolved**, so what is stored is what `confine()` will compare against;
      storing the unresolved spelling would let a symlink change the meaning of
      an approved root after the fact.
    * **Not the filesystem root, and not a home directory's parent**: `/` or
      `/home` do not open a repository, they switch confinement off while
      leaving it looking switched on.

    All of it on the tenant's runtime's disk, which is where the root is and
    where `confine()` will compare against it (runtime-providers.md §12).
    """
    from .runtime import get_runtime

    text = (raw or "").strip()
    if not text:
        raise WorkspaceError("An extra root cannot be empty")
    if "\x00" in text:
        raise WorkspaceError("An extra root cannot contain a NUL byte")
    rt = get_runtime()
    if text == "~" or text.startswith("~/"):
        text = (await rt.home(tenant)).rstrip("/") + text[1:]
    if not text.startswith("/"):
        raise WorkspaceError(f"{raw.strip()} is not an absolute path")
    resolved = Path(await rt.realpath(tenant, text))
    st = await rt.stat(tenant, str(resolved))
    if st is None:
        raise WorkspaceError(f"{raw.strip()} does not exist")
    if st.kind != "dir":
        raise WorkspaceError(f"{raw.strip()} is not a directory")
    if resolved == Path(resolved.root) or resolved in (Path("/home"), Path("/Users")):
        raise WorkspaceError(
            f"{resolved} is too broad to be an extra root — name the directory "
            "you actually work in"
        )
    return resolved


def _within(candidate: Path, root: Path) -> bool:
    """Is `candidate` inside `root`, both already resolved?

    `Path.is_relative_to` rather than string prefixes, which say yes to
    `/home/archer-evil` for a root of `/home/archer`.
    """
    return candidate == root or candidate.is_relative_to(root)


def allowed_roots(user_id: str | None, extra_roots: list[str] | None = None) -> list[Path]:
    """Everywhere this account may put a working directory.

    The account's **root**, not just its workspace. The workspace is where a
    person works and stays the default, but the account owns more than that —
    an application's build session legitimately works inside that application's
    directory, which lives beside the workspace rather than in it.

    This does not weaken anything across accounts, which is the boundary that
    matters: one account's root contains only that account's files. It does
    mean an agent can read its own account's stored credentials, which it could
    anyway — the CLI it is already running holds them.
    """
    if user_id is None:
        return []
    roots = [user_root(user_id).resolve()]
    for raw in extra_roots or []:
        try:
            roots.append(_expand(raw).resolve())
        except OSError:  # pragma: no cover - an unreadable configured path
            continue
    return roots


def confine(
    requested: str | None,
    *,
    user_id: str | None,
    extra_roots: list[str] | None = None,
) -> str:
    """The absolute working directory a session may use, or raise.

    Resolved with symlinks followed *before* the comparison, because that is
    the only version of this check that means anything. A path that does not
    exist yet still resolves — `Path.resolve()` does not require existence —
    so creating a session in a directory the agent will make is still allowed,
    while `..` and symlinks are already collapsed by the time we compare.
    """
    paths = paths_for(user_id)
    if not requested:
        return str(paths.workspace.resolve())

    # As typed: what a relative one is relative to is decided below.
    expanded = Path(requested).expanduser()
    if user_id is None:
        # Pre-accounts: unchanged behaviour, because there is no owner to
        # confine to and the install's existing sessions point where they do.
        return str(expanded.resolve())

    # A *relative* path from an account holder means "inside my workspace" —
    # the folder name they typed in the new-session form — not a path relative
    # to wherever the server process happens to have been launched. Resolving it
    # against the server cwd (the old behaviour) sent a bare folder name to
    # `/home/start-up/<name>`, outside the workspace, and the session was
    # refused. An absolute path (or a `~`-path) is still taken literally and
    # checked against the allowed roots below.
    if expanded.is_absolute():
        candidate = expanded.resolve()
    else:
        candidate = (paths.workspace / expanded).resolve()

    roots = allowed_roots(user_id, extra_roots)
    if any(_within(candidate, root) for root in roots):
        return str(candidate)
    raise WorkspaceError(
        f"{requested} is outside your workspace. Sessions work inside "
        f"{paths.workspace}."
    )

