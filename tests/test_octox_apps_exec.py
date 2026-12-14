"""Working inside an application through `octox` (octo-cli.md §8.13): `octox
apps exec` runs a command in an app's code or data directory, `octox apps
restart` restarts its backend, `octox apps logs` shows what it said.

Before `octox` was the only way in, an Agent worked in an app's directories
directly — OctoFeature's daily refresh ran its own script there, Weber read and
wrote the Sapphire vault with `git` — and the audit of every session found
nothing else of Octopus's an Agent needs that `octox` could not do. These are
what keep "only `octox`" from taking that away (Archer, 2026-12-13)."""
# ruff: noqa: F811  (`client` is a fixture, used by name)

from __future__ import annotations

import os

import pytest

from server import applications as applications_mod
from server.agent_manager import AgentManager
from server.app_backends import backend_supervisor
from server.mcp_identity import mint
from server.session_manager import session_manager
from tests.test_app_links import _octo_capture, run_octo  # noqa: F401  (fixture)
from tests.test_octox_create import client  # noqa: F401  (fixture)


async def _app(c, name="Tally", start=False) -> dict:
    # The maker uses apps as well as making them, as a new Agent does.
    await c.db.update_agent(c.maker["id"], capabilities=["bg", "ask", "apps", "create_agents", "create_apps"])
    src = c.work / name.lower()
    src.mkdir(exist_ok=True)
    (src / "index.html").write_text("<title>tally</title>")
    (src / "refresh.sh").write_text('#!/bin/sh\necho "refreshed $1" > "$APP_DATA_DIR/stamp"\necho done\n')
    (src / "refresh.sh").chmod(0o755)
    if start:
        (src / "start.sh").write_text("#!/bin/sh\nexec python3 -m http.server $PORT\n")
        (src / "start.sh").chmod(0o755)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "create", name, "--description", "Counts", "--from", name.lower())
    assert code == 0, err
    return await c.db.get_application(out["application"]["id"], user_id=None)


async def _bearer_for(c, capabilities: list[str], name: str) -> str:
    agent = await AgentManager(c.db).create_agent(name=name, capabilities=capabilities, user_id=None)
    session = await session_manager.create_session(agent_id=agent["id"], name=name, working_dir=str(c.work))
    return mint(session.id, None, None)


@pytest.mark.asyncio
async def test_its_own_agent_runs_its_scripts_and_works_in_its_data(client):
    c = client
    row = await _app(c)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "./refresh.sh", "today")
    assert code == 0, err
    assert out["exit_code"] == 0 and out["output"] == "done\n" and out["where"] == "code"
    assert out["cwd"] == row["app_dir"]
    data = row["app_dir"] + ".data"
    assert open(os.path.join(data, "stamp")).read() == "refreshed today\n"
    # In its data directory, with --data before or after the name.
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--data", "--", "cat stamp && pwd")
    assert code == 0, err
    assert out["output"].splitlines() == ["refreshed today", data] and out["where"] == "data"
    # A failing command says so, with its exit code.
    code, out, _ = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "exit 3")
    assert code == 1 and out["exit_code"] == 3 and "Exited 3" in out["note"]


@pytest.mark.asyncio
async def test_its_environment_is_the_apps_and_never_octopus_secrets(client):
    c = client
    row = await _app(c)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "env")
    assert code == 0, err
    env = dict(line.split("=", 1) for line in out["output"].splitlines() if "=" in line)
    assert env["APP_DATA_DIR"] == row["app_dir"] + ".data" and env["APP_DIR"] == row["app_dir"]
    assert not [k for k in env if k.startswith("OCTOPUS_")]
    # It runs as the app: no agent's bearer reaches it.
    assert env.get("OCTO_TOKEN", "") == "" and env.get("OCTO_API_BASE", "") == ""


@pytest.mark.asyncio
async def test_any_agent_that_uses_apps_works_in_any_app(client):
    """Not only the app's own Agent: Weber keeps the Sapphire vault Octo built,
    and an Agent's work must not be traded for safety (Archer, 2026-12-13)."""
    c = client
    await _app(c)
    # Plain did not make Tally, and has the `apps` capability every new Agent has.
    code, out, err = await run_octo(c, c.plain_bearer, "apps", "exec", "Tally", "--data", "--", "echo kept > note && cat note")
    assert code == 0, err
    assert out["output"] == "kept\n"
    code, out, err = await run_octo(c, c.plain_bearer, "apps", "logs", "Tally")
    assert code == 0, err
    # An Agent whose person switched off using apps may not run commands in one.
    without = await _bearer_for(c, ["bg"], "NoApps")
    code, _, err = await run_octo(c, without, "apps", "exec", "Tally", "--", "ls")
    assert code == 4 and "apps:write" in err


@pytest.mark.asyncio
async def test_a_bundled_app_is_read_only(client):
    c = client
    row = await _app(c)
    await c.db.conn.execute("UPDATE applications SET bundled = ? WHERE id = ?", ("artifacts", row["id"]))
    await c.db.conn.commit()
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "ls")
    assert code != 0 and "read-only" in err


@pytest.mark.asyncio
async def test_it_is_stopped_at_its_timeout_and_its_output_is_capped(client, monkeypatch):
    c = client
    await _app(c)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--timeout", "1", "--", "echo started; sleep 20")
    assert out["timed_out"] is True and out["exit_code"] is None
    assert "started" in out["output"] and "Stopped after 1s" in out["note"]
    monkeypatch.setattr(applications_mod, "EXEC_MAX_OUTPUT", 1000)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "seq 1 2000")
    assert code == 0, err
    assert out["truncated"] is True and out["output"].endswith("2000\n") and len(out["output"]) <= 1000


@pytest.mark.asyncio
async def test_a_command_that_removes_its_page_is_seen(client):
    """As after a build turn: the app's status is read again."""
    c = client
    row = await _app(c)
    code, _out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "rm index.html")
    assert code == 0, err
    assert (await c.db.get_application(row["id"], user_id=None))["status"] == "failed"
    code, _out, err = await run_octo(c, c.maker_bearer, "apps", "exec", "Tally", "--", "echo '<p>' > index.html")
    assert (await c.db.get_application(row["id"], user_id=None))["status"] == "ready"


@pytest.mark.asyncio
async def test_restart_and_logs(client, monkeypatch):
    c = client
    await _app(c, "Plainpage")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "restart", "Plainpage")
    assert code != 0 and "no backend" in err
    row = await _app(c, "Board", start=True)
    calls: list[str] = []
    state = {"state": "stopped", "error": None, "log_tail": []}

    async def describe(app_id, app_dir, tenant):
        return dict(state)

    async def stop(app_id):
        calls.append(f"stop {app_id}")

    async def ensure_running(app_id, app_dir, *, tenant=None):
        calls.append(f"start {app_id}")
        state.update(state="running", log_tail=["Serving HTTP on 127.0.0.1"])

    monkeypatch.setattr(backend_supervisor, "describe", describe)
    monkeypatch.setattr(backend_supervisor, "stop", stop)
    monkeypatch.setattr(backend_supervisor, "ensure_running", ensure_running)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "restart", "Board")
    assert code == 0, err
    assert calls == [f"stop {row['id']}", f"start {row['id']}"]
    assert out["state"] == "running" and "restarted and is running" in out["note"]
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "logs", "Board", "--lines", "1")
    assert code == 0, err
    assert out["lines"] == ["Serving HTTP on 127.0.0.1"] and out["source"] == "running backend"
    # Stopped, it is the log file that answers.
    state.update(state="stopped", log_tail=[])
    logs = row["app_dir"] + ".runtime/logs"
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "backend.log"), "w") as f:
        f.write("\n".join(f"line {i}" for i in range(10)) + "\n")
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "logs", "Board", "--lines", "3")
    assert code == 0, err
    assert out["lines"] == ["line 7", "line 8", "line 9"] and out["source"] == "backend.log"
