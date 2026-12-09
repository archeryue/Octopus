"""The harness CLI health check (harness-errors.md §5).

The CLIs here are shell scripts standing in for `claude` / `codex`, resolved
through the same lookup a turn uses and run through the runtime, so what is
under test is the real spawn path — only the binary and the registry are fake.
"""

from __future__ import annotations

import asyncio
import logging
import stat
from pathlib import Path

import httpx
import pytest

from server.harness import health
from server.harness.health import CliHealthMonitor, check, is_older, parse_version
from server.harness.registry import get_harness


def get_profile(backend: str):
    return get_harness(backend).profile


@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    """Only binaries written into this directory resolve — `claude` as
    `fake-claude`, so the hermetic tier's guard against starting a real model
    CLI (tests/conftest.py) still holds around these tests."""
    d = tmp_path / "bin"
    d.mkdir()

    def which(binary: str) -> str | None:
        p = d / f"fake-{binary}"
        return str(p) if p.exists() else None

    monkeypatch.setattr("server.harness.run._which_with_fallback", which)
    return d


def _cli(bindir: Path, name: str, body: str) -> None:
    p = bindir / f"fake-{name}"
    p.write_text(f"#!/bin/sh\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


def _latest(version: str | None):
    calls: list[str] = []

    async def lookup(package: str) -> str | None:
        calls.append(package)
        return version

    lookup.calls = calls  # type: ignore[attr-defined]
    return lookup


# ------------------------------------------------------------------ versions


@pytest.mark.parametrize(
    "text, version",
    [
        ("2.0.14 (Claude Code)", "2.0.14"),
        ("codex-cli 0.46.0", "0.46.0"),
        ("codex-cli 0.46.0-alpha.3", "0.46.0"),
        ("no version here", None),
    ],
)
def test_parse_version(text, version):
    assert parse_version(text) == version


def test_versions_compare_numerically():
    assert is_older("0.9.0", "0.10.0")
    assert not is_older("0.10.0", "0.9.0")
    assert not is_older("1.2", "1.2.0")
    assert is_older("1.2", "1.2.1")
    assert not is_older("2.0.14", "2.0.14")


# --------------------------------------------------------------------- check


@pytest.mark.asyncio
async def test_a_current_cli_is_ok(bindir):
    _cli(bindir, "claude", 'echo "2.0.14 (Claude Code)"')
    lookup = _latest("2.0.14")
    h = await check("claude-code", lookup)
    assert (h.status, h.version, h.latest, h.detail) == ("ok", "2.0.14", "2.0.14", None)
    assert h.path == str(bindir / "fake-claude")
    assert lookup.calls == ["@anthropic-ai/claude-code"]


@pytest.mark.asyncio
async def test_an_older_cli_is_outdated(bindir):
    _cli(bindir, "codex", 'echo "codex-cli 0.9.0"')
    h = await check("codex", _latest("0.10.0"))
    assert h.status == "outdated"
    assert "0.9.0" in h.detail and "0.10.0" in h.detail


@pytest.mark.asyncio
async def test_an_unknown_latest_is_not_evidence_of_anything(bindir):
    _cli(bindir, "codex", 'echo "codex-cli 0.9.0"')
    h = await check("codex", _latest(None))
    assert (h.status, h.latest) == ("ok", None)


@pytest.mark.asyncio
async def test_a_cli_that_does_not_resolve_is_missing(bindir):
    lookup = _latest("1.0.0")
    h = await check("codex", lookup)
    assert (h.status, h.path, h.version) == ("missing", None, None)
    assert "not installed" in h.detail
    assert lookup.calls == [], "nothing to compare, so the registry is not asked"


@pytest.mark.asyncio
async def test_a_cli_that_fails_is_broken_in_its_own_words(bindir):
    _cli(bindir, "codex", 'echo "Error: Cannot find module \'@openai/codex-linux\'" >&2; exit 1')
    h = await check("codex", _latest("1.0.0"))
    assert h.status == "broken"
    assert "exited 1" in h.detail and "Cannot find module" in h.detail


@pytest.mark.asyncio
async def test_a_runtime_that_cannot_start_it_reports_why(bindir, monkeypatch):
    from server.runtime.local import LocalRuntime

    async def refuse(self, spec):
        raise RuntimeError("runtime offline")

    _cli(bindir, "codex", 'echo "codex-cli 0.46.0"')
    monkeypatch.setattr(LocalRuntime, "exec", refuse)
    h = await check("codex", _latest("0.46.0"))
    assert h.status == "broken" and "runtime offline" in h.detail


@pytest.mark.asyncio
async def test_a_cli_that_prints_no_version_is_broken(bindir):
    _cli(bindir, "claude", 'echo "welcome!"')
    h = await check("claude-code", _latest("1.0.0"))
    assert h.status == "broken" and "printed no version" in h.detail


@pytest.mark.asyncio
async def test_a_cli_that_hangs_is_broken_and_killed(bindir, tmp_path, monkeypatch):
    monkeypatch.setattr(health, "VERSION_TIMEOUT", 0.5)
    pidfile = tmp_path / "pid"
    _cli(bindir, "claude", f'echo $$ > {pidfile}; sleep 30')
    h = await check("claude-code", _latest("1.0.0"))
    assert h.status == "broken" and "did not answer" in h.detail
    pid = int(pidfile.read_text())
    await asyncio.sleep(0.1)
    assert not Path(f"/proc/{pid}").exists() or "zombie" in Path(f"/proc/{pid}/status").read_text().lower()


# ------------------------------------------------------------------ registry


@pytest.mark.asyncio
async def test_npm_latest_reads_the_latest_dist_tag(monkeypatch):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"name": "@openai/codex", "version": "0.46.0"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        health.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    assert await health.npm_latest("@openai/codex") == "0.46.0"
    assert seen == ["https://registry.npmjs.org/@openai/codex/latest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, json={"error": "not found"}),
        httpx.Response(200, text="<html>captive portal</html>"),
        httpx.Response(200, json={"version": "latest-ish"}),
    ],
)
async def test_npm_latest_is_none_when_the_registry_cannot_say(monkeypatch, response):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        health.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: response), **kw),
    )
    assert await health.npm_latest("@openai/codex") is None


@pytest.mark.asyncio
async def test_npm_latest_is_none_when_the_registry_is_unreachable(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route to host")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        health.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    assert await health.npm_latest("@openai/codex") is None


@pytest.mark.asyncio
async def test_manifest_latest_reads_a_release_manifest(monkeypatch):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"version": "1.5.27", "url": "https://x/cli.tar.gz", "sha512": "ab"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        health.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    assert await health.manifest_latest("https://updates.example/m.json") == "1.5.27"
    # A profile's source is a manifest when it is a URL, a package otherwise.
    assert await health.latest_release("https://updates.example/m.json") == "1.5.27"
    assert await health.latest_release("@openai/codex") == "1.5.27"
    assert seen[:2] == ["https://updates.example/m.json"] * 2
    assert seen[2] == "https://registry.npmjs.org/@openai/codex/latest"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text="down"),
        httpx.Response(200, json={"version": ""}),
        httpx.Response(200, json={"url": "https://x/cli.tar.gz"}),
    ],
)
async def test_manifest_latest_is_none_when_the_manifest_cannot_say(monkeypatch, response):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        health.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: response), **kw),
    )
    assert await health.manifest_latest("https://updates.example/m.json") is None


@pytest.mark.asyncio
async def test_agy_is_checked_against_its_manifest_with_self_update_off(bindir):
    # agy rewrites its own executable unless told exactly `true`; the version
    # check is a spawn like any other and must not be the one that updates it.
    _cli(
        bindir, "agy",
        '[ "$AGY_CLI_DISABLE_AUTO_UPDATE" = true ] && echo 1.5.26 || echo "self-updating…"',
    )
    lookup = _latest("1.5.27")
    h = await check("antigravity", lookup)
    assert (h.status, h.version, h.latest) == ("outdated", "1.5.26", "1.5.27")
    assert lookup.calls == [get_profile("antigravity").release_manifest]


# ------------------------------------------------------------------- monitor


@pytest.mark.asyncio
async def test_the_monitor_checks_every_harness(bindir):
    _cli(bindir, "claude", 'echo "2.0.14 (Claude Code)"')
    mon = CliHealthMonitor(_latest(None))
    await mon.refresh()
    snap = mon.snapshot()
    assert snap["claude-code"]["status"] == "ok"
    assert snap["codex"]["status"] == "missing"
    assert snap["antigravity"]["status"] == "missing"


@pytest.mark.asyncio
async def test_a_change_of_state_is_logged_once(bindir, caplog):
    caplog.set_level(logging.INFO, logger="server.harness.health")
    _cli(bindir, "claude", 'echo "2.0.14 (Claude Code)"')
    _cli(bindir, "agy", "echo 1.5.27")
    mon = CliHealthMonitor(_latest(None))
    await mon.refresh()
    await mon.refresh()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "codex CLI is missing" in warnings[0].getMessage()

    _cli(bindir, "codex", 'echo "codex-cli 0.46.0"')
    caplog.clear()
    await mon.refresh()
    assert [r.getMessage() for r in caplog.records] == ["codex CLI is healthy again (0.46.0)"]


@pytest.mark.asyncio
async def test_concurrent_refreshes_share_one_check(bindir):
    _cli(bindir, "claude", 'sleep 0.3; echo "2.0.14 (Claude Code)"')
    lookup = _latest("2.0.14")
    mon = CliHealthMonitor(lookup)
    await asyncio.gather(mon.refresh(), mon.refresh(), mon.refresh())
    assert lookup.calls == ["@anthropic-ai/claude-code"]


@pytest.mark.asyncio
async def test_the_monitor_runs_on_a_timer_and_stops(bindir):
    _cli(bindir, "claude", 'echo "2.0.14 (Claude Code)"')
    lookup = _latest(None)
    mon = CliHealthMonitor(lookup)
    mon.start(0.05)
    for _ in range(100):
        if len(lookup.calls) >= 2:
            break
        await asyncio.sleep(0.05)
    await mon.stop()
    assert len(lookup.calls) >= 2
    n = len(lookup.calls)
    await asyncio.sleep(0.2)
    assert len(lookup.calls) == n


# -------------------------------------------------------------------- routes


@pytest.mark.asyncio
async def test_backends_route_reports_health_and_rechecks(bindir, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from server.main import app

    _cli(bindir, "claude", 'echo "2.0.14 (Claude Code)"')
    mon = CliHealthMonitor(_latest("2.1.0"))
    monkeypatch.setattr(health, "cli_health", mon)
    headers = {"Authorization": "Bearer changeme"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        before = (await c.get("/api/backends", headers=headers)).json()
        assert before["health"] == {}
        res = await c.post("/api/backends/health", headers=headers)
        assert res.status_code == 200
        assert res.json()["health"]["claude-code"]["status"] == "outdated"
        after = (await c.get("/api/backends", headers=headers)).json()
        assert after["health"]["claude-code"]["latest"] == "2.1.0"
        assert (await c.post("/api/backends/health")).status_code == 401
