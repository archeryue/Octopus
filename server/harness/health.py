"""Is each harness's CLI there, does it run, and is it current (harness-errors.md §5).

Every turn depends on a CLI installed on this host, and nothing used to look at
it: an unanswered `codex` after an image change, or one six releases behind the
API it talks to, surfaced only as turns failing in ways that read like the
provider's fault. This asks each CLI for its version through the runtime, as
every other spawn does, compares it with the newest release its npm package has
published, and keeps the answer where `/api/backends` and the Harness page can
show it.

Four states, each one a different thing to do about it:

- ``missing`` — the binary does not resolve; install it.
- ``broken`` — it resolves but `--version` fails, hangs or prints no version;
  the install is damaged (a half-finished upgrade, a node it can't find).
- ``outdated`` — it runs, and its package has published a newer release.
- ``ok`` — it runs, and either it is current or the registry could not be
  asked; an unknown latest is not evidence of anything.
"""

from __future__ import annotations

import asyncio
import logging
import re
import signal
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Literal

import httpx

from ..aio import drain_cancelled, stopped_within
from ..runtime import get_runtime
from .registry import all_backends, get_harness
from .run import _terminate_process_group, prepare_spawn, spawn_spec

logger = logging.getLogger(__name__)

HealthStatus = Literal["ok", "outdated", "missing", "broken"]

#: How long `<cli> --version` may take. Both answer in well under a second; a
#: CLI that takes this long to print its version will not start a turn either.
VERSION_TIMEOUT = 15.0
#: The registry is a nicety: a slow one must not hold the check up.
REGISTRY_TIMEOUT = 5.0
_REGISTRY_URL = "https://registry.npmjs.org/{package}/latest"
_VERSION = re.compile(r"\d+(?:\.\d+)+")


@dataclass(frozen=True)
class CliHealth:
    backend: str
    status: HealthStatus
    #: What `--version` reported, or None when it could not be asked.
    version: str | None
    #: The package's newest published release, or None when unknown.
    latest: str | None
    #: The binary's resolved path, or None when it does not resolve.
    path: str | None
    #: Why it is not ok, in the CLI's own words where it gave any.
    detail: str | None
    checked_at: str

    def to_dict(self) -> dict[str, str | None]:
        return asdict(self)

    def version_only(self) -> CliHealth:
        """What someone who cannot update the CLI is shown (§5.1): whether it
        is there and works, and which version — not that a newer one exists.
        An update is a release only the install's admin can start, so telling
        everyone else one is waiting is a prompt they can do nothing with."""
        if self.status != "outdated":
            return replace(self, latest=None)
        return replace(self, status="ok", latest=None, detail=None)


def parse_version(text: str) -> str | None:
    """The first dotted version in `text`: `2.0.14 (Claude Code)` → `2.0.14`,
    `codex-cli 0.46.0` → `0.46.0`."""
    m = _VERSION.search(text)
    return m.group(0) if m else None


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def is_older(installed: str, latest: str) -> bool:
    """Numeric, part by part: `0.9.0` is older than `0.10.0`. A missing
    trailing part counts as zero, so `1.2` and `1.2.0` are the same release."""
    a, b = _key(installed), _key(latest)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) < b + (0,) * (width - len(b))


async def npm_latest(package: str) -> str | None:
    """The `latest` dist-tag of `package`, or None when the registry can't say."""
    try:
        async with httpx.AsyncClient(timeout=REGISTRY_TIMEOUT) as client:
            res = await client.get(_REGISTRY_URL.format(package=package))
        if res.status_code != 200:
            logger.info("npm registry answered %s for %s", res.status_code, package)
            return None
        version = res.json().get("version")
        return version if isinstance(version, str) and parse_version(version) == version else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("npm registry unreachable for %s: %s", package, exc)
        return None


async def manifest_latest(url: str) -> str | None:
    """The `version` of a release manifest — what a self-updating CLI that is
    not on npm (agy) publishes as its current build."""
    try:
        async with httpx.AsyncClient(timeout=REGISTRY_TIMEOUT) as client:
            res = await client.get(url)
        if res.status_code != 200:
            logger.info("release manifest answered %s: %s", res.status_code, url)
            return None
        version = res.json().get("version")
        return version if isinstance(version, str) and parse_version(version) == version else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("release manifest unreachable (%s): %s", url, exc)
        return None


async def latest_release(source: str) -> str | None:
    """The current release named by a profile's source: a manifest URL, or an
    npm package name."""
    if source.startswith("https://"):
        return await manifest_latest(source)
    return await npm_latest(source)


LatestLookup = Callable[[str], Awaitable[str | None]]


async def _installed_version(
    binary: str, env: dict[str, str] | None = None
) -> tuple[str | None, str | None, str | None]:
    """`(path, version, detail)` for `binary --version`, run through the runtime
    under no tenant — it is a fact about the host, not anybody's work."""
    try:
        argv, kwargs = prepare_spawn([binary, "--version"], {"env": dict(env or {})})
    except FileNotFoundError:
        return None, None, f"{binary} is not installed on this host"
    path = argv[0]
    try:
        proc = await get_runtime().exec(spawn_spec(None, argv, kwargs, stdin="devnull"))
    except Exception as exc:
        # Whatever stopped it — an exec error, a runtime that refused — is what
        # the operator needs to see, so it goes in the answer, not the log.
        return path, None, f"{binary} could not be started: {exc}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=VERSION_TIMEOUT)
    except TimeoutError:
        _terminate_process_group(proc, signal.SIGKILL)
        await stopped_within(proc.wait(), f"{binary} --version", timeout=2.0)
        return path, None, f"`{binary} --version` did not answer within {VERSION_TIMEOUT:.0f}s"
    text = out.decode(errors="replace").strip()
    said = (err.decode(errors="replace").strip() or text)[-400:]
    if proc.returncode != 0:
        return path, None, f"`{binary} --version` exited {proc.returncode}: {said or 'no output'}"
    version = parse_version(text)
    if version is None:
        return path, None, f"`{binary} --version` printed no version: {said or 'no output'}"
    return path, version, None


async def check(backend: str, latest_lookup: LatestLookup = latest_release) -> CliHealth:
    """One harness's CLI, checked now."""
    profile = get_harness(backend).profile
    path, version, detail = await _installed_version(profile.binary, profile.cli_env)
    latest = None
    source = profile.npm_package or profile.release_manifest
    if version is not None and source:
        latest = await latest_lookup(source)
    status: HealthStatus
    if path is None:
        status = "missing"
    elif version is None:
        status = "broken"
    elif latest is not None and is_older(version, latest):
        status = "outdated"
        detail = f"{profile.binary} {version} is installed; {latest} is the current release"
    else:
        status = "ok"
    return CliHealth(
        backend=backend,
        status=status,
        version=version,
        latest=latest,
        path=path,
        detail=detail,
        checked_at=datetime.now(UTC).isoformat(),
    )


class CliHealthMonitor:
    """The last answer for every registered harness, refreshed on a timer.

    A change of state is logged once — WARNING into a bad state, INFO back out
    of it — so the log says when a CLI went missing rather than repeating it
    every interval."""

    def __init__(self, latest_lookup: LatestLookup = latest_release) -> None:
        self._latest_lookup = latest_lookup
        self._results: dict[str, CliHealth] = {}
        self._task: asyncio.Task[None] | None = None
        self._refreshing: asyncio.Task[dict[str, CliHealth]] | None = None

    def snapshot(self, *, updates: bool = True) -> dict[str, dict[str, str | None]]:
        """The last answer per harness; with `updates=False`, as
        `CliHealth.version_only` shows it."""
        return {
            kind: (h if updates else h.version_only()).to_dict()
            for kind, h in self._results.items()
        }

    def current(self, backend: str) -> CliHealth | None:
        """The last answer for one harness, or None before its first check."""
        return self._results.get(backend)

    async def refresh(self) -> dict[str, CliHealth]:
        """Check every harness. Callers arriving while a check is already
        running share it instead of starting a second."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._refresh())
        return await asyncio.shield(self._refreshing)

    async def _refresh(self) -> dict[str, CliHealth]:
        kinds = all_backends()
        results = await asyncio.gather(
            *(check(k, self._latest_lookup) for k in kinds), return_exceptions=True
        )
        for kind, result in zip(kinds, results, strict=True):
            if isinstance(result, BaseException):
                logger.exception("CLI health check for %s failed", kind, exc_info=result)
                continue
            self._record(result)
        return dict(self._results)

    def _record(self, health: CliHealth) -> None:
        before = self._results.get(health.backend)
        self._results[health.backend] = health
        if before is not None and before.status == health.status:
            return
        if health.status == "ok":
            if before is not None:
                logger.info("%s CLI is healthy again (%s)", health.backend, health.version)
        else:
            logger.warning("%s CLI is %s: %s", health.backend, health.status, health.detail)

    def start(self, interval_seconds: float) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(interval_seconds))

    async def _loop(self, interval_seconds: float) -> None:
        while True:
            try:
                await self.refresh()
            except Exception:
                logger.exception("CLI health refresh failed")
            await asyncio.sleep(interval_seconds)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            await drain_cancelled(task, "CLI health monitor")


cli_health = CliHealthMonitor()
