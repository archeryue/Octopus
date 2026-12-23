"""`octox`, the client (docs/plans/octo-cli.md §2.4, §7.3).

The commands run for real — `main()` in a worker thread, its requests carried
onto this test's event loop and into the app — so what is pinned is the whole
round trip an agent makes: arguments → request → scope check → JSON on stdout
and an exit code that means something. One test runs the shim as a process,
which is the only way to prove it starts on its own: no server import, the
right interpreter, `octox` found on an agent's PATH.
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from server.child_env import OCTO_BIN_DIR, agent_env, agent_path
from server.octo import cli
from server.octo_env import octo_env
from tests.test_api_v1 import world  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _no_ambient_octo(monkeypatch, tmp_path):
    """A test run inside an Octopus session inherits that session's OCTO_*
    and the developer's own config; neither may decide what these see."""
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def _bridge(client, loop):
    """A `cli.Transport` that sends each request through the test's ASGI
    client, on the loop that owns it."""

    def transport(method, url, headers, body, timeout=None):
        path = url.removeprefix("http://test")
        fut = asyncio.run_coroutine_threadsafe(
            client.request(method, path, headers=headers, content=body), loop
        )
        resp = fut.result(timeout=30)
        return resp.status_code, resp.content

    return transport


async def octo(world, capsys, *argv: str, token: str | None = None) -> tuple[int, object, str]:  # noqa: F811
    env = {"OCTO_API_BASE": "http://test", **({"OCTO_TOKEN": token} if token else {})}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        transport = _bridge(world["c"], asyncio.get_running_loop())
        code = await asyncio.to_thread(cli.main, list(argv), transport)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    captured = capsys.readouterr()
    out = captured.out.strip()
    try:
        parsed: object = json.loads(out) if out else None
    except ValueError:
        parsed = out
    return code, parsed, captured.err


async def test_whoami_inside_a_session(world, capsys):  # noqa: F811
    code, me, _ = await octo(world, capsys, "whoami", token=world["vera"]["session_token"])
    assert code == cli.EXIT_OK
    assert me["kind"] == "session" and me["session_id"] == world["vera"]["session"].id


async def test_exit_codes_mean_something(world, capsys):  # noqa: F811
    vera = world["vera"]
    code, _, err = await octo(world, capsys, "sessions", "show", "nope", token=vera["token"])
    assert code == cli.EXIT_NOT_FOUND
    assert json.loads(err)["error"] == {"status": 404, "message": "Session not found"}

    code, _, err = await octo(world, capsys, "monitor", "server", token=vera["token"])
    assert code == cli.EXIT_FORBIDDEN and "monitor:read" in err

    code, _, _ = await octo(world, capsys, "whoami", token="wrong")
    assert code == cli.EXIT_FORBIDDEN

    code, _, err = await octo(
        world, capsys, "schedule", "create", "--prompt", "p", "--every", "10m",
        "--cron", "0 9 * * *", "--agent", "vera-agent", token=vera["token"],
    )
    assert code == cli.EXIT_USAGE and "exactly one" in json.loads(err)["error"]["message"]

    with pytest.raises(SystemExit) as usage:
        cli.main(["sessions", "list", "--status", "dancing"])
    assert usage.value.code == cli.EXIT_USAGE


def test_an_unreachable_server_is_exit_5(capsys, monkeypatch):
    monkeypatch.setenv("OCTO_API_BASE", "http://127.0.0.1:9")
    monkeypatch.setenv("OCTO_TOKEN", "t")
    assert cli.main(["whoami"]) == cli.EXIT_UNREACHABLE
    assert "unreachable" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_no_server_configured_says_how_to_configure_one(capsys):
    assert cli.main(["whoami"]) == cli.EXIT_USAGE
    assert "OCTO_API_BASE" in capsys.readouterr().err


async def test_human_output_is_a_table(world, capsys):  # noqa: F811
    code, text, _ = await octo(
        world, capsys, "sessions", "list", "--human", token=world["vera"]["token"]
    )
    assert code == 0
    header, rule, *rows = text.splitlines()
    assert header.split()[:3] == ["id", "name", "agent_id"]
    assert set(rule.replace(" ", "")) == {"-"}
    assert len(rows) == 2


async def test_all_follows_every_page(world, capsys):  # noqa: F811
    vera = world["vera"]
    from server.session_manager import session_manager

    for i in range(4):
        await session_manager.create_session(vera["agent"]["id"], f"more {i}", vera["session"].working_dir)
    code, one, _ = await octo(world, capsys, "sessions", "list", "--limit", "2", token=vera["token"])
    assert len(one["items"]) == 2 and one["next_cursor"]
    code, every, _ = await octo(
        world, capsys, "sessions", "list", "--limit", "2", "--all", token=vera["token"]
    )
    assert len(every["items"]) == 6 and every["next_cursor"] is None
    code, after, _ = await octo(
        world, capsys, "sessions", "list", "--limit", "2", "--cursor", one["next_cursor"],
        token=vera["token"],
    )
    assert not {s["id"] for s in after["items"]} & {s["id"] for s in one["items"]}


async def test_read_a_transcript(world, capsys):  # noqa: F811
    vera = world["vera"]
    for seq in range(6):
        await world["db"].append_message(vera["session"].id, seq, "user", "text", content=f"m{seq}")
    code, page, _ = await octo(
        world, capsys, "sessions", "read", vera["session"].id, "--tail", "2",
        token=vera["session_token"],
    )
    assert [m["text"] for m in page["items"]] == ["m4", "m5"]
    code, text, _ = await octo(
        world, capsys, "sessions", "read", vera["session"].id, "--before", "4", "--limit", "2",
        "--human", token=vera["session_token"],
    )
    assert text.splitlines() == [
        "(older: --before 2)", "[2] user/text: m2", "[3] user/text: m3", "(newer: --after 3)",
    ]


async def test_schedule_create_update_delete(world, capsys):  # noqa: F811
    t = world["vera"]["session_token"]
    code, made, _ = await octo(
        world, capsys, "schedule", "create", "--prompt", "check the build", "--every", "2h",
        "--name", "build", "--in-session", token=t,
    )
    assert code == 0, made
    assert made["interval_seconds"] == 7200 and made["origin_session_id"] == world["vera"]["session"].id
    # In a session that is also the default; `--new-session-each-fire` opts out.
    code, default, _ = await octo(
        world, capsys, "schedule", "create", "--prompt", "p", "--every", "2h", token=t,
    )
    assert default["origin_session_id"] == world["vera"]["session"].id
    code, fresh, _ = await octo(
        world, capsys, "schedule", "create", "--prompt", "p", "--every", "2h",
        "--new-session-each-fire", token=t,
    )
    assert fresh["origin_session_id"] is None
    for sid in (default["id"], fresh["id"]):
        await octo(world, capsys, "schedule", "delete", sid, token=t)
    code, changed, _ = await octo(
        world, capsys, "schedule", "update", made["id"], "--cron", "0 9 * * *", "--tz", "UTC",
        "--disable", token=t,
    )
    assert changed["cron"] == "0 9 * * *" and changed["interval_seconds"] is None
    assert changed["enabled"] is False
    code, listed, _ = await octo(world, capsys, "schedule", "list", token=t)
    assert [s["id"] for s in listed["items"]] == [made["id"]]
    code, gone, _ = await octo(world, capsys, "schedule", "delete", made["id"], token=t)
    assert code == 0 and gone == {"deleted": made["id"]}


async def test_bg_run_takes_a_command_as_words_or_one_string(world, capsys):  # noqa: F811
    t = world["vera"]["session_token"]
    code, one, _ = await octo(world, capsys, "bg", "run", "echo a && echo b", token=t)
    assert code == 0 and one["command"] == "echo a && echo b"
    code, words, _ = await octo(world, capsys, "bg", "run", "--", "printf", "%s\n", "two words", token=t)
    assert words["command"] == "printf '%s\n' 'two words'"
    code, listed, _ = await octo(world, capsys, "bg", "list", token=t)
    assert {x["id"] for x in listed["items"]} == {one["id"], words["id"]}


async def test_monitor_from_the_cli(world, capsys):  # noqa: F811
    t = world["archer"]["token"]
    code, state, _ = await octo(world, capsys, "monitor", "server", token=t)
    assert code == 0 and state["accounts"] is True
    code, events, _ = await octo(
        world, capsys, "monitor", "events", "--kind", "http", "--failed", "--exclude-route", "/mcp/*",
        token=t,
    )
    assert code == 0 and "items" in events
    code, report, _ = await octo(world, capsys, "monitor", "report", "latency", "--window", "1h", token=t)
    assert report["report"] == "latency" and report["window"] == "1h"
    code, logs, _ = await octo(world, capsys, "monitor", "logs", "--level", "error", token=t)
    assert code == 0 and "server_started_at" in logs


async def test_usage_from_the_cli(world, capsys):  # noqa: F811
    t = world["archer"]["token"]
    code, summary, _ = await octo(
        world, capsys, "usage", "summary", "--since", "7d", "--by", "agent", "--per", "day",
        "--tz", "America/Los_Angeles", token=t,
    )
    assert code == 0 and summary["by"] == "agent" and summary["per"] == "day"
    assert summary["tz"] == "America/Los_Angeles" and "totals" in summary
    code, sessions, _ = await octo(world, capsys, "usage", "sessions", "--limit", "5", token=t)
    assert code == 0 and sessions == []
    code, text, _ = await octo(world, capsys, "--human", "usage", "summary", token=t)
    assert code == 0 and "list-price equivalent" in text and "by backend" in text

async def test_login_saves_a_private_config_and_logout_revokes_it(world, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _prompt="": "vera")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt="": "vera-password-1")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    transport = _bridge(world["c"], asyncio.get_running_loop())
    code = await asyncio.to_thread(cli.main, ["login", "--base", "http://test"], transport)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["signed_in"]["username"] == "vera"
    path = cli.config_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text())
    assert saved["base"] == "http://test" and saved["token"]

    # The saved token is what the next command uses, with no env at all.
    code = await asyncio.to_thread(cli.main, ["whoami"], transport)
    assert json.loads(capsys.readouterr().out)["username"] == "vera"

    code = await asyncio.to_thread(cli.main, ["logout"], transport)
    assert json.loads(capsys.readouterr().out) == {"revoked": True, "config_removed": True}
    assert not path.exists()
    assert await world["users"].resolve_token(saved["token"]) is None


def test_a_sign_in_saved_under_the_old_name_moves_to_the_new_one():
    """`octo login` saved to `octo/config.json` before the rename (§8.9); the
    first read moves it, private as it was, and the new file wins after."""
    old = cli.legacy_config_path()
    old.parent.mkdir(parents=True)
    fd = os.open(old, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"base": "http://old", "token": "old-token"}, f)
    assert cli.read_config() == {"base": "http://old", "token": "old-token"}
    new = cli.config_path()
    assert new.parent.name == "octox" and new.exists() and not old.exists()
    assert not old.parent.exists()
    assert stat.S_IMODE(new.stat().st_mode) == 0o600

    # A stale old file never overrides a newer sign-in.
    old.parent.mkdir()
    old.write_text(json.dumps({"base": "http://older", "token": "t"}))
    assert cli.read_config()["base"] == "http://old"


def test_logout_forgets_a_sign_in_under_either_name(capsys):
    old = cli.legacy_config_path()
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    cli.write_config({"base": "http://new", "token": ""})
    code = cli.main(["logout"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["config_removed"] is True
    assert not old.exists() and not cli.config_path().exists()


def test_the_command_is_called_octox():
    assert cli.build_parser().prog == "octox"
    assert Path(OCTO_BIN_DIR, "octox").is_file()
    assert not Path(OCTO_BIN_DIR, "octo").exists()


def test_the_environment_wins_over_the_config(monkeypatch):
    cli.write_config({"base": "http://from-config", "token": "config-token"})
    assert cli.resolve_target(None) == cli.Target("http://from-config", "config-token")
    monkeypatch.setenv("OCTO_TOKEN", "env-token")
    monkeypatch.setenv("OCTO_API_BASE", "http://from-env/")
    assert cli.resolve_target(None) == cli.Target("http://from-env", "env-token")
    assert cli.resolve_target("http://flag").base == "http://flag"


def test_durations():
    assert [cli._duration(x) for x in ("90", "30m", "2h", "1d", "45s")] == [90, 1800, 7200, 86400, 45]
    with pytest.raises(argparse.ArgumentTypeError):
        cli._duration("soon")


# --------------------------------------------------------------- the shim


def test_the_client_imports_nothing_from_the_server():
    """Standard library only (§7.3): what makes it start fast and run where
    the server is not installed."""
    probe = (
        "import sys, server.octo.cli\n"
        "print(sorted(m for m in sys.modules if m.startswith('server') and not m.startswith('server.octo')))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert out.strip() == "['server']"


def test_the_agent_path_puts_the_shim_first_once():
    assert agent_path("/usr/bin:/bin").split(os.pathsep) == [OCTO_BIN_DIR, "/usr/bin", "/bin"]
    assert agent_path(agent_path("/bin")).split(os.pathsep) == [OCTO_BIN_DIR, "/bin"]
    assert agent_env({"PATH": "/bin", "OCTOPUS_AUTH_TOKEN": "x"})["PATH"].startswith(OCTO_BIN_DIR)
    assert os.access(os.path.join(OCTO_BIN_DIR, "octox"), os.X_OK)


def test_the_shim_runs_octo_against_a_server(tmp_path):
    """The whole path a shell in a session takes: `octox` found on the agent's
    PATH, started by the shim, talking HTTP to a server."""
    seen: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the stdlib's name
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization", "")
            body = json.dumps({"kind": "session", "scopes": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = agent_env({"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp_path)})
        env.update(OCTO_TOKEN="tok", OCTO_API_BASE=f"http://127.0.0.1:{server.server_port}")
        done = subprocess.run(
            ["octox", "whoami"], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30
        )
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"kind": "session", "scopes": []}
    assert seen == {"path": "/api/v1/whoami", "auth": "Bearer tok"}


def test_octo_env_is_the_sessions_bearer_and_the_runtimes_callback(monkeypatch):
    from server import crypto
    from server.config import settings
    from server.mcp_identity import verify

    monkeypatch.setattr(settings, "master_key", "test-master-key")
    crypto._MASTER_CACHE.clear()
    env = octo_env("sess-1", "user-1")
    scope = verify(env["OCTO_TOKEN"])
    assert scope is not None and (scope.session_id, scope.installation_id, scope.user_id) == (
        "sess-1", None, "user-1",
    )
    assert env["OCTO_API_BASE"] == f"http://127.0.0.1:{settings.port}"


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
def test_every_turn_carries_the_octo_identity_and_path(backend, monkeypatch):
    """Both backends, from the one place a turn's env is rendered (§7.4)."""
    from server import crypto
    from server.config import settings
    from server.harness import RunConfig, get_harness
    from server.mcp_identity import verify

    monkeypatch.setattr(settings, "master_key", "test-master-key")
    crypto._MASTER_CACHE.clear()
    run = get_harness(backend).create_run(RunConfig(session_id="s1", user_id="u1"))
    _argv, kwargs = run.build_argv("hi", "/tmp", None)
    env = kwargs["env"]
    assert verify(env["OCTO_TOKEN"]).session_id == "s1"
    assert env["OCTO_API_BASE"].startswith("http://127.0.0.1:")

    from server.harness.run import prepare_spawn

    _argv, spawned = prepare_spawn(["/bin/true"], kwargs)
    assert OCTO_BIN_DIR in spawned["env"]["PATH"].split(os.pathsep)

    none = get_harness(backend).create_run(RunConfig(session_id=None, user_id=None))
    assert "OCTO_TOKEN" not in none.build_argv("hi", "/tmp", None)[1]["env"]


def test_a_table_aligns_wide_characters_by_the_columns_they_take():
    """A schedule named in Chinese takes two columns a character; aligning by
    `len` left every column after it ragged."""
    out = cli.table(
        [{"name": "每日体重提醒", "id": "a"}, {"name": "Nightly", "id": "b"}],
        ["name", "id"],
    ).splitlines()
    # The second column starts at the same terminal column on every row.
    starts = {cli._width(line[: line.rindex(v)]) for line, v in zip(out[2:], "ab", strict=True)}
    assert starts == {cli._width("每日体重提醒") + 2}
    # Cut to a width, never through a wide character.
    assert cli._clip("每日体重", 5) == "每日"
    assert cli._width(cli._clip("每日体重", 5)) == 4
