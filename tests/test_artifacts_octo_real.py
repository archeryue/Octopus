"""Real-CLI tests for `octox artifacts publish` (apps-in-the-conversation.md
§6.3, octo-cli.md §8).

The claim is that a *model*, having made something for the user to look at,
publishes it — with nothing but the `octox` guide in its system prompt to go
on — and that what it publishes is the file it wrote, as the conversation's
card will read it: the stored call's `octox` (the harness's reading of the shell
command) and the JSON object line the command printed, carrying the artifact
and a link into the account's Artifacts app.

A real FastAPI is served on an ephemeral port carrying `/api/v1`, as in
`test_octo_real.py`. The install's bundled apps are synced first, so the
Artifacts app the link points into is the real one.
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from server import api_v1, bundled_apps, deps
from server.applications import application_manager
from server.config import settings
from server.database import Database
from server.routers import applications as applications_routes
from server.session_manager import session_manager
from tests.callback_api import start_callback_api

for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")

pytestmark = pytest.mark.real


async def _bootstrap(tmp_path, monkeypatch):
    # The turn must reach Octopus with what Octopus injects, not with a token
    # the test runner happens to carry.
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    deps.forget_accounts_exist()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_routes.set_manager(application_manager)
    await bundled_apps.sync(db)

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await session_manager.stop_all_held_processes()
        application_manager.shutdown()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


def _printed(content) -> dict | None:
    """The JSON object `octox` printed, out of a shell tool's result — the
    last line that is one, as the card reads it (`resultBody`,
    web/src/lib/octoCall.ts): the CLI may put an exit-code line or stderr
    around it."""
    text = content if isinstance(content, str) else json.dumps(content)
    if isinstance(content, list):  # a content-block list
        text = "".join(b.get("text", "") for b in content if isinstance(b, dict))
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                body = json.loads(line)
            except ValueError:
                continue
            if isinstance(body, dict):
                return body
    return None


async def _published(db, session_id: str) -> list[tuple[dict, dict]]:
    """Every `octox artifacts publish` in this session that published, as
    `(octo, answer)` — joined by tool_use_id, as the card reads it."""
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]: m["octo"]
        for m in messages
        if m.get("type") == "tool_use"
        and (m.get("octo") or {}).get("noun") == "artifacts"
        and m["octo"].get("verb") == "publish"
    }
    out = []
    for m in messages:
        if m.get("type") != "tool_result" or m.get("tool_use_id") not in calls:
            continue
        body = _printed(m.get("content"))
        if body and isinstance(body.get("artifact"), dict):
            out.append((calls[m["tool_use_id"]], body))
    return out


async def _check(db, session_id: str, wd: str, name: str) -> None:
    answers = await _published(db, session_id)
    if not answers:
        trail = [
            (m.get("type"), m.get("tool_input") or str(m.get("content"))[:400], m.get("octo"))
            for m in await db.load_messages(session_id)
            if m.get("type") in ("tool_use", "tool_result")
        ]
        raise AssertionError(f"the model never published with `octox artifacts publish`: {trail}")
    call, answer = answers[-1]
    assert os.path.basename(call["args"]["path"]) == name, call
    assert answer["artifact"]["name"] == name, answer
    assert answer["artifact"]["exists"] is True
    assert os.path.isfile(os.path.join(wd, answer["artifact"]["path"]))

    apps = await db.load_applications(user_id=None)
    artifacts_app = next(a for a in apps if a.get("bundled") == "artifacts")
    assert answer["link"]["app"] == artifacts_app["id"]
    assert answer["link"]["target"] == f"#/a/{answer['artifact']['id']}"
    (row,) = await db.list_artifacts(user_id=None, session_id=session_id)
    assert row["origin"] == "agent"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_publishes_what_it_made(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="artifacts", working_dir=wd
        )
        await _turn(
            session.id,
            "Write a three-line markdown summary of why the sky is blue to "
            "sky.md, then publish it for me to read. Keep it short.",
        )
        await _check(db, session.id, wd, "sky.md")
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_publishes_what_it_made(tmp_path, monkeypatch):
    """The same on the other harness, learned from the same guide."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="artifacts", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            "Write a three-line markdown summary of why the sky is blue to "
            "sky.md, then publish it for me to read. Keep it short.",
        )
        await _check(db, session.id, wd, "sky.md")
    finally:
        await teardown()
