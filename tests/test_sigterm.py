"""`docker stop` sends SIGTERM, then SIGKILL after the grace period
(deploy-pipeline.md §7.5).

What a release needs from that: the server exits on its own well inside the
grace period, every child it started exits with it, and the database is closed
cleanly — the WAL checkpointed into the main file, so the snapshot a rollback
may restore is the whole database.

Run as the real thing: `octopus serve` in a subprocess, over a data directory
of its own, with an application backend as the child to account for.

And with a request parked in it. uvicorn waits for open requests *before* it
runs the application's shutdown, without a limit; on 2026-12-08 a Confirm's
long-poll held a release's stop until `docker stop` SIGKILLed the process at
30 s, none of the teardown done. The first test here had nothing open and so
could not see it.
"""

from __future__ import annotations

import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "sigterm-test-token"
# `docker stop`'s grace period in the deploy config (deploy-pipeline.md §5.3).
GRACE_S = 30


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def _healthy(base: str) -> bool:
    try:
        return httpx.get(f"{base}/health", timeout=1).status_code == 200
    except httpx.HTTPError:
        return False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie is dead for every purpose here but still answers kill(0).
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except FileNotFoundError:
        return False


def _start(tmp_path: Path) -> tuple[subprocess.Popen, str, Path]:
    """`octopus serve` over a data directory of its own; healthy on return."""
    data = tmp_path / "data"
    data.mkdir()
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("OCTOPUS_")}
    env.update(
        OCTOPUS_DATA_DIR=str(data),
        OCTOPUS_HOST="127.0.0.1",
        OCTOPUS_PORT=str(port),
        OCTOPUS_AUTH_TOKEN=TOKEN,
    )
    # Not `cwd=ROOT`: Settings reads `.env` from the working directory, and a
    # developer checkout's `.env` names that install's own database and key
    # paths — which would point this server at them instead of `data`. The
    # package is found through PYTHONPATH instead.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH")) if p)
    server = subprocess.Popen(
        [sys.executable, "-m", "server.cli", "serve"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_for(lambda: _healthy(base), 60, "the server to report healthy")
    except BaseException:
        server.kill()
        server.wait()
        raise
    return server, base, data


def test_sigterm_stops_the_server_its_children_and_closes_the_database(tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    backend_pid_file = tmp_path / "backend.pid"
    start = app_dir / "start.sh"
    start.write_text(
        "#!/bin/sh\n"
        f"echo $$ > {backend_pid_file}\n"
        f'exec {sys.executable} -m http.server "$PORT" --bind 127.0.0.1\n'
    )
    start.chmod(0o755)
    (app_dir / "index.html").write_text("<p>app</p>")

    server, base, data = _start(tmp_path)
    try:
        # An application with a backend, written straight into the database:
        # the proxy reads the row per request, and starts the backend on first
        # use — a child of the server, which is the point.
        now = datetime.now(UTC).isoformat()
        conn = sqlite3.connect(data / "octopus.db", timeout=10)
        conn.execute(
            "INSERT INTO applications (id, name, app_dir, status, created_at, updated_at) "
            "VALUES ('a1b2c3d4e5f6', 'Probe', ?, 'ready', ?, ?)",
            (str(app_dir), now, now),
        )
        conn.commit()
        conn.close()
        resp = httpx.get(
            f"{base}/apps/a1b2c3d4e5f6/api/",
            headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30,
        )
        # Answered by the backend itself (Python's http.server), not by a 503
        # from the proxy saying it could not start one.
        assert "SimpleHTTP" in resp.headers.get("server", ""), resp.text
        backend_pid = int(backend_pid_file.read_text())
        assert _alive(backend_pid)

        started = time.monotonic()
        server.send_signal(signal.SIGTERM)
        code = server.wait(timeout=GRACE_S)
        took = time.monotonic() - started
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
    log = server.stdout.read().decode(errors="replace") if server.stdout else ""

    # uvicorn re-raises the signal it was stopped with once its graceful
    # shutdown is done (since 0.29), so a clean stop exits "killed by SIGTERM"
    # (Docker shows 143). The log says whether the shutdown actually ran.
    assert code in (0, -signal.SIGTERM), log
    assert took < GRACE_S / 2, f"shutdown took {took:.1f}s of a {GRACE_S}s grace period"
    assert "Application shutdown complete" in log, log
    _wait_for(lambda: not _alive(backend_pid), 5, "the application backend to exit")
    # The last connection closed cleanly: SQLite checkpoints and removes the WAL.
    wal = data / "octopus.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0, "the WAL was left un-checkpointed"


def test_sigterm_with_a_confirm_long_poll_open_exits_at_once(tmp_path):
    """The 2026-12-08 stop, replayed: a question asked, its answer long-polled
    for a minute, SIGTERM while the poll is parked."""
    server, base, _data = _start(tmp_path)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    got: dict = {}
    try:
        agents = httpx.get(f"{base}/api/agents", headers=auth, timeout=10).json()
        agent = next(a for a in agents if a.get("is_system"))
        sid = httpx.post(
            f"{base}/api/sessions", headers=auth, json={"agent_id": agent["id"], "name": "release"},
            timeout=10,
        ).json()["id"]
        qid = httpx.post(
            f"{base}/api/v1/questions", headers=auth, timeout=10,
            json={"session": sid, "questions": [{
                "question": "Switch?", "header": "Switch",
                "options": [{"label": "Confirm"}, {"label": "Cancel"}]}]},
        ).json()["question_id"]

        def poll() -> None:
            try:
                r = httpx.get(
                    f"{base}/api/sessions/{sid}/questions/{qid}/answer",
                    params={"timeout": 60}, headers=auth, timeout=90,
                )
                got["status"], got["body"] = r.status_code, r.text
            except httpx.HTTPError as e:
                got["error"] = repr(e)
            got["at"] = time.monotonic()

        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
        time.sleep(1.0)
        assert poller.is_alive(), got  # parked in the server

        started = time.monotonic()
        server.send_signal(signal.SIGTERM)
        code = server.wait(timeout=GRACE_S)
        took = time.monotonic() - started
        poller.join(timeout=5)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
    log = server.stdout.read().decode(errors="replace") if server.stdout else ""

    # The poll was answered at once — "restarting", so its caller stops and
    # says so — instead of holding the exit for the rest of its minute.
    assert got.get("status") == 503 and "restarting" in got.get("body", ""), got
    assert got["at"] - started < 3, got
    assert code in (0, -signal.SIGTERM), log
    assert took < 5, f"shutdown took {took:.1f}s with a long-poll open"
    assert "Application shutdown complete" in log, log
