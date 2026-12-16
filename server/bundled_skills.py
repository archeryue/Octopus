"""Skills every Agent is given (docs/plans/platform-skills.md).

A skill that ships with Octopus rather than being written for one Agent: its
source is in the repository at ``skills/<name>/``, read-only from the install
(`InstallFiles`, as bundled apps are), and it changes when Octopus is
upgraded. Every Agent of every account has it, on unless its person switched
it off for that Agent (`agent_builtin_skills_off`).

Two things can keep one from an Agent besides its switch:

  * **What it needs.** A skill names what it requires of the machine its
    Agent's turns run on (`BundledSkill.requires`); the browser skill needs a
    Chromium. Under a runtime without it, telling the Agent about a browser it
    cannot open would be worse than saying nothing, so it is not given there.
  * **The Agent's own of the same name.** A person who wants it changed makes
    a copy (`SkillManager.copy_builtin`), which is the Agent's own skill; the
    built-in one stands aside while that copy is live.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import time
from dataclasses import dataclass
from pathlib import Path

from .bundled_apps import install_files, walk
from .runtime import TenantId, get_runtime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BundledSkill:
    """One skill the install ships. `requires` names what the machine an
    Agent's turns run on must have for the skill to be given there."""

    name: str
    requires: tuple[str, ...] = ()


#: Every skill this version of Octopus gives its Agents.
BUNDLED_SKILLS: tuple[BundledSkill, ...] = (
    BundledSkill(name="browser", requires=("chromium",)),
)

#: Where their source is: the repository's (and the image's) `skills/`. Read at
#: call time, so a test can point it at a directory of its own.
INSTALL_SKILLS_DIR = str(Path(__file__).resolve().parent.parent / "skills")

#: What each requirement is called where a person reads why a skill is not given.
REQUIREMENT_SAID = {
    "chromium": "a Chromium for Playwright on the machine this Agent's turns run on",
}

# How long a runtime's answer about what it has is trusted. It changes only
# with the image (or a provider's machine), so minutes are plenty, and a turn
# should not ask the runtime again for every skill it lays out.
_HAS_SECONDS = 300.0


def shipped(name: str) -> BundledSkill | None:
    return next((s for s in BUNDLED_SKILLS if s.name == name), None)


def skill_dir(name: str) -> str:
    return posixpath.join(INSTALL_SKILLS_DIR, name)


_files: dict[str, dict[str, bytes]] = {}


async def files(name: str) -> dict[str, bytes]:
    """A bundled skill's files, by path under its directory. Read once per
    process: they are the install's, and change only with an upgrade, which
    restarts it."""
    if name not in _files:
        root = skill_dir(name)
        _files[name] = {
            rel: await install_files.read_file(None, posixpath.join(root, rel)) for rel, _st in await walk(root)
        }
    return _files[name]


def digest(found: dict[str, bytes]) -> str:
    """What a skill's files are, in a few characters: the per-turn layout is
    rewritten when this changes, as it is for an Agent's own skill's version."""
    h = hashlib.sha256()
    for path in sorted(found):
        h.update(path.encode() + b"\0" + found[path] + b"\0")
    return h.hexdigest()[:16]


_has: dict[tuple[TenantId, str], tuple[float, bool]] = {}


async def _has_chromium(tenant: TenantId) -> bool:
    """Whether the tenant's runtime has a Chromium Playwright can drive: the
    directory `PLAYWRIGHT_BROWSERS_PATH` names there (the image sets it), else
    Playwright's own default under the runtime's home, holding a
    `chromium-<revision>`."""
    rt = get_runtime()
    where = await rt.getenv(tenant, "PLAYWRIGHT_BROWSERS_PATH")
    if not where:
        where = posixpath.join(await rt.home(tenant), ".cache", "ms-playwright")
    try:
        entries = await rt.list_dir(tenant, where)
    except OSError:
        return False
    return any(e.kind == "dir" and e.name.startswith("chromium-") for e in entries)


_CHECKS = {"chromium": _has_chromium}


async def has(tenant: TenantId, requirement: str) -> bool:
    """Whether the tenant's runtime has what `requirement` names. A runtime
    that cannot be asked (offline, refusing) has nothing: a turn there would
    not run anyway, and a skill must never be given on a guess."""
    key = (tenant, requirement)
    now = time.monotonic()
    hit = _has.get(key)
    if hit is not None and now - hit[0] < _HAS_SECONDS:
        return hit[1]
    check = _CHECKS.get(requirement)
    try:
        answer = bool(check and await check(tenant))
    except Exception:
        logger.info("bundled skills: could not ask %s's runtime about %s", tenant, requirement, exc_info=True)
        return False
    _has[key] = (now, answer)
    return answer


async def missing(tenant: TenantId, skill: BundledSkill) -> list[str]:
    """What `skill` needs that the tenant's runtime lacks: empty when it may
    be given there."""
    return [r for r in skill.requires if not await has(tenant, r)]


def forget() -> None:
    """Drop what was read and asked, for a test that changes either."""
    _files.clear()
    _has.clear()
