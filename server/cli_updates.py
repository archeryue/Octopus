"""Updating a harness CLI is a release (harness-errors.md §5.1).

A CLI is pinned in Octopus's image and upgraded only by releasing a new one: an
update written into a running container's layer is gone at its next start, and
it would run a version no suite has tried. So the Harness page's **Update** does
not install anything. It hands the release to one of the admin's agents, as a
session of that agent's carrying a request that says exactly what moves — the
Dockerfile's `ARG`s that pin this CLI (`RuntimeProfile.image_pins`), from which
version to which — and what a release of it takes: every suite against the new
version, then staging before production. Octopus itself holds neither the
source nor a way to deploy; an agent that can reach both is who does the work,
and the production switch still waits on the person's own Confirm.

Only the install's admin can ask (the route's `OperatorUser`). Asking again for
the same version opens the session already doing it rather than starting a
second release of the same change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .harness import get_harness
from .harness.health import CliHealth

if TYPE_CHECKING:  # annotations only
    from .sessions import SessionManager

#: The marker that opens the request, as `[scheduled:…]` opens a fire: what
#: kind of turn this is, before a word of it is read.
MARKER = "cli-update"


class UpdateRefused(Exception):
    """The CLI cannot be updated now; the message says why, for the person."""


@dataclass(frozen=True)
class UpdateStarted:
    session_id: str
    #: False when a session already releasing this version was opened instead.
    created: bool


def session_name(display: str, latest: str) -> str:
    return f"Update {display} to {latest}"


def release_request(backend: str, health: CliHealth) -> str:
    """The turn the agent is given: self-contained, since nothing else of the
    Harness page reaches it."""
    profile = get_harness(backend).profile
    if not profile.image_pins:
        raise UpdateRefused(f"{profile.display_name} is not pinned in the image.")
    if health.status != "outdated" or not health.version or not health.latest:
        raise UpdateRefused(f"{profile.display_name} is current; there is nothing to update.")
    version_arg, *rest = profile.image_pins
    if profile.release_manifest:
        source = (
            f"The release is published in the manifest at {profile.release_manifest}: "
            f"set {version_arg} to its `version`"
            + (
                f", and {', '.join(rest)} from the same manifest (the build is the "
                "path segment of its `url` that names the release; the sha512 is "
                "its `sha512`)"
                if rest
                else ""
            )
            + ". If the manifest has moved past "
            f"{health.latest} by now, release what it names, and say so."
        )
    else:
        pins = ", ".join(profile.image_pins)
        source = f"Set {pins} to {health.latest} (npm package `{profile.npm_package}`)."
    return (
        f"[{MARKER}:{backend}] Update {profile.display_name} in the Octopus image "
        f"from {health.version} to {health.latest}.\n\n"
        f"The install's admin asked for this from the Harness page. "
        f"{profile.display_name} is pinned in Octopus's Dockerfile and is "
        "upgraded only by releasing a new image — never in place — so this is a "
        "release, and the admin's request is the word for this one change and "
        "nothing else.\n\n"
        "1. In the Octopus source this install is built from, on a branch of its "
        f"own: {source}\n"
        f"2. Read what changed in {profile.display_name} between the two versions "
        "for anything that touches how Octopus drives it — its output, flags, "
        "sign-in, the protocol it speaks — and fix what it breaks.\n"
        "3. Verify as the repository's CLAUDE.md requires, every suite, with the "
        f"new {profile.display_name} installed where they run, its real-CLI tier "
        "included. Nothing is released that does not pass.\n"
        "4. Commit, merge to main and push.\n"
        "5. Release it as this install releases: staging first — deploy, switch, "
        "and verify that the new build answers and its Harness page shows "
        f"{profile.display_name} {health.latest} as current — then production, "
        "only when this install's release rules allow it. Give a timing table "
        "for each step.\n\n"
        "If a step fails, stop there and say what failed and why; never release "
        "part of the change."
    )


async def start_update(
    session_manager: SessionManager,
    *,
    backend: str,
    health: CliHealth | None,
    agent: dict[str, Any],
) -> UpdateStarted:
    """Open (or find) the session releasing `backend`'s update, under `agent`
    — an agent the caller owns, which the route has already established."""
    if health is None:
        raise UpdateRefused("The CLI has not been checked yet; check again first.")
    body = release_request(backend, health)
    assert health.latest is not None  # release_request refused otherwise
    name = session_name(get_harness(backend).profile.display_name, health.latest)
    owner = agent.get("user_id")
    for live in session_manager.sessions.values():
        if live.name == name and live.user_id == owner:
            return UpdateStarted(session_id=live.id, created=False)
    session = await session_manager.create_session(
        agent_id=agent["id"],
        name=name,
        backend=agent.get("backend") or "claude-code",
    )
    await session_manager.start_message(session.id, body)
    return UpdateStarted(session_id=session.id, created=True)
