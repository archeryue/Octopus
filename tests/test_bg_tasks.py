"""Tests for the cross-turn background task feature.

Covers:
  * `BgTaskManager` lifecycle — spawn/cancel/timeout/cap/persist
  * `mark_in_flight_bg_tasks_interrupted` on startup
  * `render_delivery_prompt` shape (the synthesized text we inject)
  * The way in: `POST /api/v1/bg` with a session's bearer, which `octox bg
    run` sends (octo-cli.md §8), and the SPA's session-scoped reads and
    cancel, which stay
  * `SessionManager.deliver_bg_result` glue — verifies the synthesized
    prompt flows through `start_message` and broadcasts a user_message
  * `octox bg` from the CLI end to end, and what a turn is given to reach it:
    the `octox` identity in its env and the guide in its system prompt — no
    `bg` MCP server any more
"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from server.api_v1 import PREFIX
from server.bg_tasks import (
    MAX_STREAM_BYTES,
    BgTaskError,
    BgTaskManager,
    BgTaskRecord,
    bg_task_manager,
    render_delivery_prompt,
)
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.session_manager import session_manager
from tests.test_api_v1 import world  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


# ---------------------------------------------------------------------------
# BgTaskManager unit tests
# ---------------------------------------------------------------------------


@pytest.fixture
async def db(tmp_path):
    """Per-test in-memory DB with bg_tasks schema applied."""
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


@pytest.fixture
async def manager(db):
    """Fresh manager bound to a per-test DB, with capture-only callbacks."""
    mgr = BgTaskManager()
    delivered: list[BgTaskRecord] = []
    broadcasts: list[dict] = []

    async def deliver(rec: BgTaskRecord) -> None:
        delivered.append(rec)

    async def broadcast(msg: dict) -> None:
        broadcasts.append(msg)

    mgr.bind(db=db, deliver_cb=deliver, broadcast_cb=broadcast)
    await mgr.start()
    # Stash the lists on the manager for test access.
    mgr._delivered_ = delivered  # type: ignore[attr-defined]
    mgr._broadcasts_ = broadcasts  # type: ignore[attr-defined]
    yield mgr
    await mgr.shutdown()


async def _wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    """Poll predicate() until True or timeout. Fails the test on timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if predicate():
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for: {predicate}")
        await asyncio.sleep(interval)


async def _make_session_row(db, session_id: str, working_dir: str) -> None:
    """Insert a sessions row so the FK on bg_tasks is satisfied."""
    await db.save_session(
        session_id=session_id,
        name="t",
        working_dir=working_dir,
        created_at="2026-05-18T00:00:00Z", user_id=None,
    )


async def test_start_task_returns_immediately_and_completes(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(
        session_id="s1",
        command="echo hello world",
        working_dir=str(tmp_path),
        description="say hi",
    )
    assert rec.id
    assert rec.status == "running"

    await _wait_for(lambda: rec.id in [d.id for d in manager._delivered_])
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "completed"
    assert delivered.exit_code == 0
    assert "hello world" in delivered.stdout
    # DB row mirrors the in-memory record.
    row = await db.get_bg_task(rec.id)
    assert row["status"] == "completed"
    assert "hello world" in row["stdout"]


async def test_failing_command_records_failure(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(
        session_id="s1",
        command="exit 7",
        working_dir=str(tmp_path),
    )
    await _wait_for(lambda: any(d.id == rec.id for d in manager._delivered_))
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "failed"
    assert delivered.exit_code == 7


async def test_idle_watchdog_terminates_proc_that_goes_silent(
    manager, db, tmp_path, monkeypatch
):
    """A command that produces output and then goes silent while
    still alive (the pytest-atexit hang we hit in the field) must
    be force-terminated by the idle watchdog rather than camp on
    the chip until the 30-min wall-clock timeout fires.

    Tightens IDLE_AFTER_OUTPUT_TIMEOUT_SECS so the test takes
    seconds instead of a minute.
    """
    import sys

    from server import bg_tasks as bgm

    monkeypatch.setattr(bgm, "IDLE_AFTER_OUTPUT_TIMEOUT_SECS", 2)
    monkeypatch.setattr(bgm, "IDLE_CHECK_INTERVAL_SECS", 1)

    await _make_session_row(db, "s1", str(tmp_path))
    # Print one line, then sleep — simulates the atexit-hang shape
    # (visible work done, process won't return).
    cmd = (
        f"{sys.executable} -c "
        "\"import sys, time; print('hello', flush=True); time.sleep(30)\""
    )
    start = asyncio.get_running_loop().time()
    rec = await manager.start_task(
        session_id="s1",
        command=cmd,
        working_dir=str(tmp_path),
    )
    await _wait_for(
        lambda: any(d.id == rec.id for d in manager._delivered_),
        timeout=20.0,
    )
    elapsed = asyncio.get_running_loop().time() - start
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "interrupted", (
        f"idle watchdog should label this 'interrupted', got {delivered.status!r} "
        f"(exit_code={delivered.exit_code})"
    )
    assert delivered.exit_code is not None and delivered.exit_code < 0
    # Should kill well before the 30s sleep completes.
    assert elapsed < 10.0, f"watchdog took too long: {elapsed:.1f}s"
    # The output we printed before going silent must be preserved.
    assert "hello" in delivered.stdout


async def test_idle_watchdog_does_not_fire_on_quiet_short_command(
    manager, db, tmp_path, monkeypatch
):
    """A command that never produces output (e.g. `sleep N`) must
    NOT be considered idle — the idle clock only starts after the
    first byte. Otherwise the watchdog would kill legitimate quiet
    tasks unfairly."""
    from server import bg_tasks as bgm

    monkeypatch.setattr(bgm, "IDLE_AFTER_OUTPUT_TIMEOUT_SECS", 1)
    monkeypatch.setattr(bgm, "IDLE_CHECK_INTERVAL_SECS", 1)

    await _make_session_row(db, "s1", str(tmp_path))
    # 3-second silent sleep — would be killed at ~1s if the watchdog
    # incorrectly treated "no output yet" as idle.
    rec = await manager.start_task(
        session_id="s1",
        command="sleep 3",
        working_dir=str(tmp_path),
    )
    await _wait_for(
        lambda: any(d.id == rec.id for d in manager._delivered_),
        timeout=10.0,
    )
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "completed", (
        f"quiet command should complete naturally, got {delivered.status!r} "
        f"(exit_code={delivered.exit_code})"
    )
    assert delivered.exit_code == 0


async def test_external_sigterm_yields_interrupted_status(manager, db, tmp_path):
    """Externally SIGTERMing the bg process group (i.e. not via
    cancel_task / shutdown / timeout — simulating uvicorn --reload,
    systemd KillMode=control-group, or an outside `pkill`) must be
    surfaced as `interrupted`, NOT `failed`. The latter mis-labels
    "something killed us" as "the command itself failed", which is
    what we hit on pytest runs that completed successfully and then
    got SIGTERMed.
    """
    import os
    import signal as _signal

    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(
        session_id="s1",
        command="sleep 30",
        working_dir=str(tmp_path),
    )
    # Wait until the manager actually has the proc tracked.
    await _wait_for(lambda: rec.id in manager._running)
    rt = manager._running[rec.id]
    pgid = os.getpgid(rt.proc.pid)
    # External signal — does NOT touch cancel_task / shutdown /
    # timeout. _run_task's flags stay False, so the new branch is the
    # only thing that can label this correctly.
    os.killpg(pgid, _signal.SIGTERM)

    await _wait_for(lambda: any(d.id == rec.id for d in manager._delivered_))
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "interrupted", (
        f"externally-signaled task should be 'interrupted', got {delivered.status!r} "
        f"(exit_code={delivered.exit_code})"
    )
    assert delivered.exit_code is not None and delivered.exit_code < 0


async def test_cancel_running_task(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(
        session_id="s1",
        command="sleep 30",
        working_dir=str(tmp_path),
    )
    # Give the proc a tick to be tracked.
    await asyncio.sleep(0.05)
    cancelled = await manager.cancel_task(rec.id)
    assert cancelled is True
    await _wait_for(lambda: any(d.id == rec.id for d in manager._delivered_))
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.status == "cancelled"


async def test_cancel_unknown_task_returns_false(manager):
    assert await manager.cancel_task("no-such-id") is False


async def test_output_truncation(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    # Generate >MAX_STREAM_BYTES (200 KB) of stdout. `yes` repeats
    # its arg + newline forever; `head -c` clips to the byte target.
    # Both are in coreutils on every Linux distro. (Avoid `python`
    # — this box has only `python3` on PATH — and avoid commands
    # that filter bytes since /dev/urandom + tr produces far less
    # than the raw input length.)
    target = MAX_STREAM_BYTES + 50_000
    rec = await manager.start_task(
        session_id="s1",
        command=f"yes 0123456789 | head -c {target}",
        working_dir=str(tmp_path),
    )
    await _wait_for(
        lambda: any(d.id == rec.id for d in manager._delivered_),
        timeout=10.0,
    )
    delivered = next(d for d in manager._delivered_ if d.id == rec.id)
    assert delivered.truncated is True, (
        f"expected truncated=True; got {delivered!r}"
    )
    # The marker prefix tells the model output was clipped.
    assert "truncated" in delivered.stdout
    assert len(delivered.stdout.encode("utf-8")) <= MAX_STREAM_BYTES


async def test_invalid_working_dir_raises(manager):
    with pytest.raises(BgTaskError):
        await manager.start_task(
            session_id="s1",
            command="echo hi",
            working_dir="/does/not/exist/anywhere",
        )


async def test_list_tasks_returns_most_recent_first(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    a = await manager.start_task(
        session_id="s1", command="true", working_dir=str(tmp_path)
    )
    await _wait_for(lambda: any(d.id == a.id for d in manager._delivered_))
    # Small sleep so started_at differs deterministically.
    await asyncio.sleep(0.01)
    b = await manager.start_task(
        session_id="s1", command="true", working_dir=str(tmp_path)
    )
    await _wait_for(lambda: any(d.id == b.id for d in manager._delivered_))
    rows = await manager.list_tasks("s1")
    assert [r.id for r in rows[:2]] == [b.id, a.id]


async def test_broadcasts_started_and_completed(manager, db, tmp_path):
    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(
        session_id="s1", command="true", working_dir=str(tmp_path)
    )
    await _wait_for(lambda: any(d.id == rec.id for d in manager._delivered_))
    types = [b["type"] for b in manager._broadcasts_]
    assert "bg_started" in types
    assert "bg_completed" in types
    started = next(b for b in manager._broadcasts_ if b["type"] == "bg_started")
    assert started["session_id"] == "s1"
    assert started["task_id"] == rec.id


async def test_in_flight_marked_interrupted_on_startup(db):
    """Simulate a row left in 'running' by a prior process; new
    manager.start() should flip it to 'interrupted' so the chip stops
    spinning forever."""
    await _make_session_row(db, "s1", "/tmp")
    await db.create_bg_task(
        task_id="orphan-1",
        session_id="s1",
        command="ls",
        description=None,
        working_dir="/tmp",
        started_at="2026-05-18T00:00:00Z",
    )
    mgr = BgTaskManager()
    mgr.bind(db=db, deliver_cb=_noop_deliver, broadcast_cb=_noop_broadcast)
    await mgr.start()
    row = await db.get_bg_task("orphan-1")
    assert row["status"] == "interrupted"
    assert row["completed_at"] is not None


async def _noop_deliver(_rec):
    pass


async def _noop_broadcast(_msg):
    pass


# ---------------------------------------------------------------------------
# render_delivery_prompt
# ---------------------------------------------------------------------------


def test_render_delivery_prompt_includes_marker_and_status():
    rec = BgTaskRecord(
        id="abc123",
        session_id="s1",
        command="pytest tests/",
        description="run tests",
        working_dir="/tmp",
        status="completed",
        exit_code=0,
        stdout="3 passed",
        stderr="",
        truncated=False,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:05Z",
    )
    text = render_delivery_prompt(rec)
    assert text.startswith("[bg-task-result]")
    assert "abc123" in text
    assert "completed" in text
    assert "3 passed" in text


def test_render_delivery_prompt_handles_truncation_and_stderr():
    rec = BgTaskRecord(
        id="x",
        session_id="s1",
        command="bad",
        description=None,
        working_dir="/tmp",
        status="failed",
        exit_code=1,
        stdout="",
        stderr="boom",
        truncated=True,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:05Z",
    )
    text = render_delivery_prompt(rec)
    assert "truncated" in text.lower()
    assert "boom" in text


# ---------------------------------------------------------------------------
# REST endpoints
# ---------------------------------------------------------------------------


@pytest.fixture
async def api_client(tmp_path, monkeypatch):
    """In-memory DB + ASGI client + a manager wired in the same shape
    as production's lifespan. Mirrors test_attachments.client.

    A task that ends hands its result to a turn, which has no model here."""

    async def no_backend(session, prompt):
        if False:
            yield {}

    monkeypatch.setattr(session_manager, "_run_backend", no_backend)
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    # Mirror main.py lifespan: bind manager to the singleton used by
    # the router and broadcast through session_manager._broadcast.
    bg_task_manager.__init__()  # reset singleton state between tests
    bg_task_manager.bind(
        db=db,
        deliver_cb=session_manager.deliver_bg_result,
        broadcast_cb=session_manager._broadcast,
    )
    await bg_task_manager.start()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, tmp_path

    await bg_task_manager.shutdown()
    await db.close()


async def _rest_session(wd):
    """A live session of the install's system agent (pre-accounts era) and the
    bearer its own `octox` would carry."""
    agent = await session_manager.db.get_system_agent(user_id=None)
    sess = await session_manager.create_session(agent["id"], name="rest", working_dir=str(wd))
    return sess, {"Authorization": f"Bearer {mint(sess.id, None, None)}"}


async def _start(client, octo_headers, **body):
    r = await client.post(f"{PREFIX}/bg", json=body, headers=octo_headers)
    return r


async def test_rest_start_and_get_bg_task(api_client):
    client, wd = api_client
    sess, octo = await _rest_session(wd)
    r = await _start(client, octo, command="echo hello", description="say hi")
    assert r.status_code == 201, r.text
    body = r.json()
    task_id = body["id"]
    assert body["status"] == "running"
    assert body["session_id"] == sess.id
    assert body["description"] == "say hi"

    # Wait for the task to finish — read through the SPA's route.
    for _ in range(100):
        g = await client.get(
            f"/api/sessions/{sess.id}/bg-tasks/{task_id}", headers=HEADERS
        )
        assert g.status_code == 200
        if g.json()["status"] != "running":
            break
        await asyncio.sleep(0.05)
    final = g.json()
    assert final["status"] == "completed"
    assert "hello" in final["stdout"]


async def test_rest_rejects_empty_command(api_client):
    client, wd = api_client
    _, octo = await _rest_session(wd)
    r = await _start(client, octo, command="  ")
    assert r.status_code == 422
    assert "non-empty" in r.json()["detail"]


async def test_rest_list(api_client):
    client, wd = api_client
    sess, octo = await _rest_session(wd)
    await _start(client, octo, command="true")
    r = await client.get(f"/api/sessions/{sess.id}/bg-tasks", headers=HEADERS)
    assert r.status_code == 200
    assert len(r.json()) == 1
    listed = (await client.get(f"{PREFIX}/bg", headers=octo)).json()["items"]
    assert len(listed) == 1


async def test_rest_cancel_running(api_client):
    client, wd = api_client
    sess, octo = await _rest_session(wd)
    task_id = (await _start(client, octo, command="sleep 30")).json()["id"]
    # Give it a moment to enter `running` state.
    await asyncio.sleep(0.05)
    r = await client.post(
        f"/api/sessions/{sess.id}/bg-tasks/{task_id}/cancel", headers=HEADERS
    )
    assert r.status_code == 200
    assert r.json()["cancelled"] is True


async def test_v1_cancel_running(api_client):
    """`octox bg cancel` — the session's own bearer cancels its own task."""
    client, wd = api_client
    _, octo = await _rest_session(wd)
    task_id = (await _start(client, octo, command="sleep 30")).json()["id"]
    await asyncio.sleep(0.05)
    r = await client.post(f"{PREFIX}/bg/{task_id}/cancel", headers=octo)
    assert r.status_code == 200
    assert r.json() == {"task_id": task_id, "cancelled": True}
    assert (await client.post(f"{PREFIX}/bg/nope/cancel", headers=octo)).status_code == 404


async def test_rest_cancel_already_finished(api_client):
    client, wd = api_client
    sess, octo = await _rest_session(wd)
    task_id = (await _start(client, octo, command="true")).json()["id"]
    # Let it complete.
    for _ in range(40):
        g = await client.get(
            f"/api/sessions/{sess.id}/bg-tasks/{task_id}", headers=HEADERS
        )
        if g.json()["status"] != "running":
            break
        await asyncio.sleep(0.05)
    r = await client.post(
        f"/api/sessions/{sess.id}/bg-tasks/{task_id}/cancel", headers=HEADERS
    )
    assert r.status_code == 200
    # Already finished → cancelled=False (no live handle).
    assert r.json()["cancelled"] is False


async def test_rest_session_required(api_client):
    client, _ = api_client
    # A bearer for a session that is not live: nothing to deliver the result to.
    r = await client.post(
        f"{PREFIX}/bg",
        json={"command": "true"},
        headers={"Authorization": f"Bearer {mint('no-such', None, None)}"},
    )
    assert r.status_code in (401, 404)
    # The SPA's start route is gone: an agent starts a task through `octox`.
    gone = await client.post(
        "/api/sessions/no-such/bg-tasks", json={"command": "true"}, headers=HEADERS
    )
    assert gone.status_code in (404, 405)


# ---------------------------------------------------------------------------
# Cross-turn delivery integration
# ---------------------------------------------------------------------------


async def test_deliver_bg_result_starts_a_new_session_turn(api_client):
    """End-to-end: a completed bg task's deliver_cb runs, calls
    session_manager.deliver_bg_result → start_message → broadcasts a
    user_message with the [bg-task-result] marker. The backend is the
    fixture's stub: this said "we don't run a real claude (no API key)", which stopped being
    true on any box where `claude` is installed and signed in — it made a
    real model call on every run. The user_message broadcast happens before
    the backend turn, which is what we're checking."""
    client, wd = api_client

    sess = await session_manager.create_session(
        (await session_manager.db.get_system_agent(user_id=None))["id"], name="delivery", working_dir=str(wd)
    )

    captured: list[dict] = []
    async def collect(msg):
        captured.append(msg)
    session_manager.on_broadcast("test", collect)

    try:
        rec = BgTaskRecord(
            id="bg-fake",
            session_id=sess.id,
            command="echo done",
            description="fake",
            working_dir=str(wd),
            status="completed",
            exit_code=0,
            stdout="done",
            stderr="",
            truncated=False,
            started_at="2026-01-01T00:00:00Z",
            completed_at="2026-01-01T00:00:05Z",
        )
        delivered = await session_manager.deliver_bg_result(rec)
        assert delivered is True

        # The user_message broadcast happens synchronously inside
        # send_message — before the backend spawn. Wait a tick for the
        # async task to push it through.
        for _ in range(50):
            if any(
                m.get("type") == "user_message"
                and isinstance(m.get("content"), str)
                and m["content"].startswith("[bg-task-result]")
                for m in captured
            ):
                break
            await asyncio.sleep(0.02)
        markers = [
            m for m in captured
            if m.get("type") == "user_message"
            and isinstance(m.get("content"), str)
            and m["content"].startswith("[bg-task-result]")
        ]
        assert len(markers) == 1
        assert "bg-fake" in markers[0]["content"]
    finally:
        session_manager.remove_broadcast("test")


async def test_deliver_bg_result_returns_false_for_missing_session():
    rec = BgTaskRecord(
        id="x",
        session_id="ghost",
        command="x",
        description=None,
        working_dir="/tmp",
        status="completed",
        exit_code=0,
        stdout="",
        stderr="",
        truncated=False,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:00Z",
    )
    assert await session_manager.deliver_bg_result(rec) is False


# ---------------------------------------------------------------------------
# `octox bg`, end to end
# ---------------------------------------------------------------------------


async def test_octo_bg_run_show_and_cancel(world, capsys):  # noqa: F811
    """What `mcp__bg__run` / `list` / `cancel` did, as `octox bg` does it: the
    command and its description reach the task, the answer is JSON with the
    task's id (which the chip reads), and a refusal is an exit code and the
    server's own words on stderr."""
    from tests.test_octo_cli import octo

    t = world["vera"]["session_token"]
    code, started, _ = await octo(
        world, capsys, "bg", "run", "sleep 30", "--description", "wait a while", token=t
    )
    assert code == 0, started
    assert started["status"] == "running" and started["description"] == "wait a while"
    assert started["session_id"] == world["vera"]["session"].id

    code, shown, _ = await octo(world, capsys, "bg", "show", started["id"], token=t)
    assert code == 0 and shown["command"] == "sleep 30"

    code, cancelled, _ = await octo(world, capsys, "bg", "cancel", started["id"], token=t)
    assert code == 0 and cancelled == {"task_id": started["id"], "cancelled": True}

    code, _, err = await octo(world, capsys, "bg", "cancel", "no-such-task", token=t)
    assert code == 3, err
    assert "not found" in err.lower()

    code, _, err = await octo(world, capsys, "bg", "run", "  ", token=t)
    assert code != 0
    assert "non-empty" in err


async def test_octo_bg_run_needs_the_bg_capability(world, capsys):  # noqa: F811
    from tests.test_octo_cli import octo

    code, _, err = await octo(
        world, capsys, "bg", "run", "true", token=world["vera"]["bare_token"]
    )
    assert code == 4, err
    assert "bg:write" in err
    # Reading stays open.
    code, listed, _ = await octo(world, capsys, "bg", "list", token=world["vera"]["bare_token"])
    assert code == 0 and listed["items"] == []


# ---------------------------------------------------------------------------
# What a turn is given
# ---------------------------------------------------------------------------


def test_a_turn_has_no_bg_mcp_server(tmp_path):
    """Background tasks are `octox bg run`, not an MCP namespace: a turn's MCP
    config holds its connectors and nothing of Octopus's own."""
    from server.harness import RunConfig, get_harness

    run = get_harness("claude-code").create_run(
        RunConfig(session_id="sess-xyz", capabilities=["bg"])
    )
    argv, _ = run.build_argv(
        prompt="hi", working_dir=str(tmp_path), resume_id=None, credential=None
    )
    cfg = json.loads(argv[argv.index("--mcp-config") + 1])
    assert cfg["mcpServers"] == {}


def test_a_turn_carries_its_sessions_octo_identity(tmp_path):
    """The identity the MCP entry used to carry in its header now rides in the
    turn's env, where every shell the CLI starts inherits it."""
    from server.harness import RunConfig, get_harness
    from server.mcp_identity import verify

    run = get_harness("claude-code").create_run(RunConfig(session_id="sess-xyz"))
    _, spawn = run.build_argv(
        prompt="hi", working_dir=str(tmp_path), resume_id=None, credential=None
    )
    scope = verify(spawn["env"]["OCTO_TOKEN"])
    assert scope is not None and scope.session_id == "sess-xyz"
    assert spawn["env"]["OCTO_API_BASE"].startswith("http://")


def test_a_turn_without_a_session_has_no_octo_identity(tmp_path):
    from server.harness import RunConfig, get_harness

    run = get_harness("claude-code").create_run(RunConfig())  # no session_id
    _, spawn = run.build_argv(
        prompt="hi", working_dir=str(tmp_path), resume_id=None, credential=None
    )
    assert "OCTO_TOKEN" not in (spawn.get("env") or {})


def test_the_system_prompt_teaches_bg_usage_only_with_the_capability(tmp_path):
    from server.harness import RunConfig, get_harness

    def prompt_of(capabilities):
        run = get_harness("claude-code").create_run(
            RunConfig(session_id="s", capabilities=capabilities)
        )
        argv, _ = run.build_argv(
            prompt="hi", working_dir=str(tmp_path), resume_id=None, credential=None
        )
        return argv[argv.index("--append-system-prompt") + 1]

    sp = prompt_of(["bg"])
    assert 'octox bg run <command> --description' in sp
    assert "[bg-task-result]" in sp
    # Bright-line rule (replaced the older "≥30s" heuristic): test suites,
    # builds and installs always go to the background, and Claude's own note
    # on its Bash tool says why.
    assert "test suites" in sp
    assert "Use `octox bg run` unconditionally" in sp
    assert "mcp__bg__run" not in sp

    without = prompt_of(["ask"])
    assert "octox bg run" not in without
    assert "octox bg list" in without, "reading is always open"


async def test_a_bg_command_does_not_see_the_servers_configuration(manager, db, tmp_path, monkeypatch):
    """An agent's shell command used to inherit the whole server environment —
    `OCTOPUS_AUTH_TOKEN`, the master-key path, the database (child_env)."""
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "the-install-token")
    monkeypatch.setenv("OCTOPUS_MASTER_KEY_FILE", "/srv/master.key")
    monkeypatch.setenv("SOME_TOOL_HOME", "/opt/tool")
    await _make_session_row(db, "s1", str(tmp_path))
    rec = await manager.start_task(session_id="s1", command="env", working_dir=str(tmp_path))
    await _wait_for(lambda: rec.id in [d.id for d in manager._delivered_])
    out = next(d for d in manager._delivered_ if d.id == rec.id).stdout
    assert "OCTOPUS_" not in out
    assert "SOME_TOOL_HOME=/opt/tool" in out, "the operator's own environment was withheld too"
