"""The browser every Agent is given, with a live model, on every engine
(docs/plans/platform-skills.md).

A new Agent, told nothing about a browser, is asked to look at a page whose
words only exist once its JavaScript runs, and to keep a screenshot of it. It
has to find the built-in `browser` skill by itself — through Claude Code's
plugin directory, or the skills listed in Codex's and Antigravity's
instructions — and drive the machine's Chromium with it.

Needs a signed-in CLI and a Chromium for Playwright (the image has both).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server import bundled_skills
from server.agent_manager import AgentManager
from server.session_manager import session_manager
from tests.test_skills_real import _bootstrap, _said

pytestmark = pytest.mark.real

# Written by the page's script, so it is nowhere in the file as one word.
PAGE = """<!doctype html><html><body><h1 id="w"></h1>
<script>document.getElementById("w").textContent = ["SAFFRON", 40 + 3].join("-");</script>
</body></html>"""
WORD = "SAFFRON-43"


async def _looks(tmp_path, monkeypatch, make_agent) -> None:
    if not await bundled_skills.has(None, "chromium"):
        pytest.fail("no Chromium for Playwright on this machine: the built-in browser skill is not given here")
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        page = Path(wd) / "page.html"
        page.write_text(PAGE)
        agent = await make_agent(db)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="look", working_dir=wd, backend=agent["backend"]
        )
        said = await _said(
            session.id,
            f"Open file://{page} in a real web browser, save a screenshot of it as shot.png in the working "
            "directory, look at the screenshot, and tell me the word in its heading. Answer with the word only.",
        )
        assert WORD in said, said
        assert (Path(wd) / "shot.png").stat().st_size > 1000
        calls = json.dumps(
            [m.get("tool_input") for m in await db.load_messages(session.id) if m.get("type") == "tool_use"]
        )
        assert "shot.mjs" in calls or "ensure.sh" in calls, calls[:2000]
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_uses_the_built_in_browser(tmp_path, monkeypatch):
    async def make(db):
        return await AgentManager(db).create_agent(name="Looker", backend="claude-code", user_id=None)

    await _looks(tmp_path, monkeypatch, make)


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_uses_the_built_in_browser(tmp_path, monkeypatch):
    async def make(db):
        return await AgentManager(db).create_agent(name="Looker", backend="codex", user_id=None)

    await _looks(tmp_path, monkeypatch, make)


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_uses_the_built_in_browser(tmp_path, monkeypatch):
    async def make(db):
        from tests.test_backend_antigravity_real import agy_agent

        return await agy_agent(db, monkeypatch)

    await _looks(tmp_path, monkeypatch, make)
