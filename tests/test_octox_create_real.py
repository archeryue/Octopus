"""Real-CLI tests for `octox apps create` and `octox agents create`
(octo-cli.md §8.10).

The claim is that a *model*, having written a small web app in its working
directory and been asked to add it to the person's Applications, registers it
with `octox apps create --from` — with nothing but the `octox` guide in its
system prompt to go on — on every engine; and, asked for a new Agent, makes one
with `octox agents create`. What is checked is what the conversation's card
reads: the stored call's `octox` reading and the JSON object the command
printed, and the rows that now exist.

A real FastAPI is served on an ephemeral port carrying `/api/v1`, as in
`test_artifacts_octo_real.py`.
"""

from __future__ import annotations

import json
import os
import shutil

import pytest

from server.applications import application_manager
from server.session_manager import session_manager
from tests.test_artifacts_octo_real import _bootstrap, _printed, _turn

pytestmark = pytest.mark.real

MAKERS = ["bg", "ask", "artifacts", "apps", "create_agents", "create_apps"]

APP_PROMPT = (
    "Write a tiny one-page web app in the directory ./tally: an index.html with a "
    "button that counts clicks, nothing else. Then add it to my Applications as "
    "\"Tally\" (description: Counts clicks). Keep it short."
)


async def _give(db, agent_id: str, capabilities: list[str]) -> None:
    await db.conn.execute(
        "UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(capabilities), agent_id)
    )
    await db.conn.commit()


async def _made(db, session_id: str, noun: str) -> list[tuple[dict, dict]]:
    """Every `octox <noun> create` in this session that made something, as
    `(octo, answer)`, joined by tool_use_id as the card reads it."""
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]: m["octo"]
        for m in messages
        if m.get("type") == "tool_use"
        and (m.get("octo") or {}).get("noun") == noun
        and m["octo"].get("verb") == "create"
    }
    key = "agent" if noun == "agents" else "application"
    out = []
    for m in messages:
        if m.get("type") != "tool_result" or m.get("tool_use_id") not in calls:
            continue
        body = _printed(m.get("content"))
        if body and isinstance(body.get(key), dict):
            out.append((calls[m["tool_use_id"]], body))
    return out


async def _trail(db, session_id: str) -> list:
    return [
        (m.get("type"), m.get("tool_input") or str(m.get("content"))[:400], m.get("octo"))
        for m in await db.load_messages(session_id)
        if m.get("type") in ("tool_use", "tool_result")
    ]


async def _check_app(db, session_id: str, agent_id: str) -> None:
    answers = await _made(db, session_id, "apps")
    if not answers:
        raise AssertionError(f"the model never made the app with `octox apps create`: {await _trail(db, session_id)}")
    call, answer = answers[-1]
    assert "tally" in str(call["args"].get("source", "")), call
    app = answer["application"]
    assert app["name"] == "Tally" and app["status"] == "ready", answer
    assert answer["link"]["app"] == app["id"]
    row = await db.get_application(app["id"], user_id=None)
    assert row["agent_id"] == agent_id
    # Copied out of the working directory, with its page.
    assert os.path.isfile(os.path.join(row["app_dir"], "index.html"))


async def _run_app(db, wd, agent_id: str, backend: str | None = None) -> None:
    await _give(db, agent_id, MAKERS)
    kwargs = {"backend": backend} if backend else {}
    session = await session_manager.create_session(agent_id=agent_id, name="make", working_dir=wd, **kwargs)
    await _turn(session.id, APP_PROMPT)
    await _check_app(db, session.id, agent_id)


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_adds_an_app_it_wrote(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        await _run_app(db, wd, agent["id"])
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_adds_an_app_it_wrote(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        await _run_app(db, wd, agent["id"], backend="codex")
    finally:
        await teardown()


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_adds_an_app_it_wrote(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from tests.test_backend_antigravity_real import agy_agent

        agent = await agy_agent(db, monkeypatch)
        await _run_app(db, wd, agent["id"], backend="antigravity")
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_makes_an_agent_no_stronger_than_itself(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager
        from server.routers import agents as agents_routes

        # The rig serves `/api/v1` alone; `main.py` installs this at startup.
        agents_routes.set_manager(AgentManager(db))
        agent = await db.get_system_agent(user_id=None)
        await _give(db, agent["id"], MAKERS)
        session = await session_manager.create_session(agent_id=agent["id"], name="make", working_dir=wd)
        await _turn(
            session.id,
            "Make me a new Agent called Gardener whose job is to remind me to water "
            "the plants (description: Keeps the plants watered). Nothing else.",
        )
        answers = await _made(db, session.id, "agents")
        if not answers:
            raise AssertionError(f"the model never made the Agent: {await _trail(db, session.id)}")
        _call, answer = answers[-1]
        made = answer["agent"]
        assert made["name"] == "Gardener", answer
        assert set(made["capabilities"]) <= set(MAKERS)
        names = [a["name"] for a in await db.load_agents(user_id=None)]
        assert "Gardener" in names
    finally:
        await teardown()


# ---------------------------------------- working inside an app (§8.13)

EXEC_PROMPT = (
    "My Tally app has a script, refresh.sh, at the top of its code. Run it with the "
    "argument nightly, in the app itself (not a copy), and tell me what it printed."
)


async def _run_exec(db, wd, agent_id: str, backend: str | None = None) -> None:
    await _give(db, agent_id, MAKERS)
    kwargs = {"backend": backend} if backend else {}
    session = await session_manager.create_session(agent_id=agent_id, name="tally", working_dir=wd, **kwargs)
    src = os.path.join(wd, "tally")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "index.html"), "w") as f:
        f.write("<title>Tally</title>")
    with open(os.path.join(src, "refresh.sh"), "w") as f:
        f.write('#!/bin/sh\necho "refreshed $1" > "$APP_DATA_DIR/stamp"\necho "tally refreshed: $1"\n')
    os.chmod(os.path.join(src, "refresh.sh"), 0o755)
    created = await application_manager.register_from(
        name="Tally", description="Counts clicks", agent_id=agent_id, working_dir=wd, source="tally",
        icon=None, entrypoint="index.html", user_id=None,
    )
    shutil.rmtree(src)  # only the app's own copy is left to run
    await _turn(session.id, EXEC_PROMPT)
    stamp = os.path.join(created["app_dir"] + ".data", "stamp")
    if not os.path.exists(stamp):
        raise AssertionError(f"the model never ran refresh.sh in the app: {await _trail(db, session.id)}")
    assert open(stamp).read() == "refreshed nightly\n"
    calls = [
        m["octo"]
        for m in await db.load_messages(session.id)
        if m.get("type") == "tool_use" and (m.get("octo") or {}).get("noun") == "apps"
        and m["octo"].get("verb") == "exec"
    ]
    assert calls, "it ran the script some other way than octox apps exec"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_runs_a_script_inside_its_app(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        await _run_exec(db, wd, agent["id"])
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_runs_a_script_inside_its_app(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        await _run_exec(db, wd, agent["id"], backend="codex")
    finally:
        await teardown()


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_runs_a_script_inside_its_app(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from tests.test_backend_antigravity_real import agy_agent

        agent = await agy_agent(db, monkeypatch)
        await _run_exec(db, wd, agent["id"], backend="antigravity")
    finally:
        await teardown()
