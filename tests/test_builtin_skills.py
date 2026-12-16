"""The skills Octopus gives every Agent (docs/plans/platform-skills.md).

Pinned here: the shipped `skills/browser` is a skill; every Agent of every
account has it from the start, on, with nothing installed; its person switches
it off for one Agent and on again; it is given only where the runtime has what
it needs, and what is lacking is said; an own copy stands in for it until
archived; an upgrade that changes its files rewrites the layout; `octox
skills` lists and shows it as built in, never the Agent's to change; and the
Chromium check reads the runtime, not the server.
"""

from __future__ import annotations

import posixpath
from pathlib import Path

import pytest

from server import bundled_skills
from server.agent_manager import AgentManager
from server.session_manager import session_manager
from server.skills import SKILL_FILE, check
from tests.test_app_links import _octo_capture, run_octo  # noqa: F401  (fixture)
from tests.test_skills import (  # noqa: F401  (fixture)
    HEADERS,
    client,
    md,
    skill_md,
    skills_of,
)
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

pytestmark = [pytest.mark.builtin_skills, pytest.mark.asyncio]


@pytest.fixture
def chromium(monkeypatch):
    """Whether "the runtime" has a Chromium, set by the test."""
    state = {"has": True}

    async def check(tenant):
        return state["has"]

    monkeypatch.setitem(bundled_skills._CHECKS, "chromium", check)
    return state


def _browser(listing: dict) -> dict:
    return next(b for b in listing["builtin"] if b["name"] == "browser")


async def test_the_shipped_browser_skill_is_a_skill():
    found = await bundled_skills.files("browser")
    parsed, clean = check(found)
    assert parsed.name == "browser" and "browser" in parsed.description.lower()
    assert {"SKILL.md", "scripts/ensure.sh", "scripts/shot.mjs"} <= set(clean)
    assert [b.name for b in bundled_skills.BUNDLED_SKILLS] == ["browser"]
    assert bundled_skills.shipped("browser").requires == ("chromium",)


async def test_every_agent_has_it_on_from_the_start(client, chromium):  # noqa: F811
    c = client
    for agent in (c.writer, c.reader):
        b = _browser((await c.get(skills_of(agent), headers=HEADERS)).json())
        assert b == {
            "name": "browser",
            "description": b["description"],
            "enabled": True,
            "available": True,
            "needs": [],
            "replaced_by": None,
        }
    # And it is laid out for its turn though the Agent has no skill of its own.
    root, listed = await session_manager.skill_library.lay_out(c.reader["id"], None)
    assert listed == [{
        "name": "browser",
        "description": b["description"],
        "path": posixpath.join(root, "skills", "browser", SKILL_FILE),
        "version": "built in",
    }]
    laid = Path(root) / "skills" / "browser"
    assert (laid / SKILL_FILE).read_bytes() == (await bundled_skills.files("browser"))[SKILL_FILE]
    assert (laid / "scripts" / "shot.mjs").exists()


async def test_every_account_and_a_new_agent_too(two_accounts, chromium):  # noqa: F811
    w = two_accounts
    c = w["client"]
    for who in ("archer", "vera"):
        r = await c.get(skills_of(w[who]["agent"]), headers={"Authorization": f"Bearer {w[who]['token']}"})
        assert _browser(r.json())["enabled"] is True
    later = await AgentManager(w["db"]).create_agent(name="Made later", user_id=w["vera"]["user"]["id"])
    _, listed = await session_manager.skill_library.lay_out(later["id"], w["vera"]["user"]["id"])
    assert [s["name"] for s in listed] == ["browser"]


async def test_its_person_switches_it_off_for_one_agent(client, chromium):  # noqa: F811
    c = client
    library = session_manager.skill_library
    off = await c.patch(f"{skills_of(c.reader)}/builtin/browser", json={"enabled": False}, headers=HEADERS)
    assert off.status_code == 200
    assert _browser(off.json())["enabled"] is False
    assert _browser((await c.get(skills_of(c.reader), headers=HEADERS)).json())["enabled"] is False
    assert await library.lay_out(c.reader["id"], None) == (None, [])
    # Only that Agent.
    assert [s["name"] for s in (await library.lay_out(c.writer["id"], None))[1]] == ["browser"]
    # On again.
    await c.patch(f"{skills_of(c.reader)}/builtin/browser", json={"enabled": True}, headers=HEADERS)
    assert [s["name"] for s in (await library.lay_out(c.reader["id"], None))[1]] == ["browser"]
    # A name Octopus does not ship.
    nope = await c.patch(f"{skills_of(c.reader)}/builtin/nothing", json={"enabled": False}, headers=HEADERS)
    assert nope.status_code == 404


async def test_not_given_where_the_runtime_lacks_what_it_needs(client, chromium):  # noqa: F811
    c = client
    chromium["has"] = False
    b = _browser((await c.get(skills_of(c.reader), headers=HEADERS)).json())
    assert b["available"] is False and b["enabled"] is True
    assert b["needs"] == [bundled_skills.REQUIREMENT_SAID["chromium"]]
    assert await session_manager.skill_library.lay_out(c.reader["id"], None) == (None, [])


async def test_an_own_copy_stands_in_until_archived(client, chromium):  # noqa: F811
    c = client
    base = skills_of(c.reader)
    made = await c.post(f"{base}/builtin/browser/copy", headers=HEADERS)
    assert made.status_code == 201
    own = made.json()
    assert own["name"] == "browser" and own["origin"] == "import"
    assert own["origin_detail"] == "Octopus's built-in browser"
    assert _browser((await c.get(base, headers=HEADERS)).json())["replaced_by"] == own["id"]
    # Changed, the copy is what the Agent gets.
    await c.put(f"{base}/{own['id']}", json=skill_md("browser", body="MY OWN BROWSER"), headers=HEADERS)
    root, listed = await session_manager.skill_library.lay_out(c.reader["id"], None)
    assert [(s["name"], s["version"]) for s in listed] == [("browser", "2")]
    assert b"MY OWN BROWSER" in (Path(root) / "skills" / "browser" / SKILL_FILE).read_bytes()
    # A second copy would be a second skill of the same name.
    again = await c.post(f"{base}/builtin/browser/copy", headers=HEADERS)
    assert again.status_code == 409
    # Archived, the built-in one is back.
    await c.post(f"{base}/{own['id']}/archive", headers=HEADERS)
    _, listed = await session_manager.skill_library.lay_out(c.reader["id"], None)
    assert [(s["name"], s["version"]) for s in listed] == [("browser", "built in")]


async def test_an_upgrade_that_changes_it_rewrites_the_layout(client, chromium, monkeypatch):  # noqa: F811
    c = client
    library = session_manager.skill_library
    root, _ = await library.lay_out(c.reader["id"], None)
    shipped = dict(await bundled_skills.files("browser"))
    shipped[SKILL_FILE] = md("browser", description="Use a browser.", body="NEW RELEASE")
    monkeypatch.setitem(bundled_skills._files, "browser", shipped)
    root, listed = await library.lay_out(c.reader["id"], None)
    assert listed[0]["description"] == "Use a browser."
    assert b"NEW RELEASE" in (Path(root) / "skills" / "browser" / SKILL_FILE).read_bytes()


async def test_it_is_read_here_and_never_changed(client, chromium):  # noqa: F811
    c = client
    r = await c.get(f"{skills_of(c.reader)}/builtin/browser", headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "browser" and body["skill_md"].startswith("---\nname: browser")
    assert body["files"][0]["path"] == SKILL_FILE
    assert {"path": "scripts/ensure.sh", "script": True} == {
        k: v for k, v in next(f for f in body["files"] if f["path"] == "scripts/ensure.sh").items()
        if k in ("path", "script")
    }
    assert (await c.get(f"{skills_of(c.reader)}/builtin/nothing", headers=HEADERS)).status_code == 404


async def test_octox_lists_and_shows_it_as_built_in(client, chromium, _octo_capture):  # noqa: F811
    c = client
    code, rows, _ = await run_octo(c, c.writer_bearer, "skills", "list")
    assert code == 0
    browser = next(r for r in rows if r["name"] == "browser")
    assert browser["origin"] == "built in" and browser["on"] is True and browser["you_may_change"] is False
    code, shown, _ = await run_octo(c, c.writer_bearer, "skills", "show", "browser")
    assert code == 0 and shown["origin"] == "built in" and "Playwright" in shown["skill_md"]
    # Switched off, it is listed as off; an own one of its name is listed instead of it.
    await c.patch(f"{skills_of(c.writer)}/builtin/browser", json={"enabled": False}, headers=HEADERS)
    code, rows, _ = await run_octo(c, c.writer_bearer, "skills", "list")
    assert next(r for r in rows if r["name"] == "browser")["on"] is False
    await c.post(f"{skills_of(c.writer)}/builtin/browser/copy", headers=HEADERS)
    code, rows, _ = await run_octo(c, c.writer_bearer, "skills", "list")
    assert [r["origin"] for r in rows if r["name"] == "browser"] == ["import"]


async def test_chromium_is_looked_for_on_the_runtime(tmp_path, monkeypatch):
    from server.runtime import get_runtime

    rt = get_runtime()
    browsers = tmp_path / "pw"
    browsers.mkdir()

    async def getenv(tenant, name):
        return str(browsers) if name == "PLAYWRIGHT_BROWSERS_PATH" else None

    monkeypatch.setattr(rt, "getenv", getenv)
    assert await bundled_skills._has_chromium(None) is False
    (browsers / "ffmpeg-1011").mkdir()
    assert await bundled_skills._has_chromium(None) is False
    (browsers / "chromium-1208").mkdir()
    assert await bundled_skills._has_chromium(None) is True

    # Unset, Playwright's own default under the runtime's home.
    home = tmp_path / "home"
    (home / ".cache" / "ms-playwright" / "chromium-1208").mkdir(parents=True)

    async def no_env(tenant, name):
        return None

    async def home_of(tenant):
        return str(home)

    monkeypatch.setattr(rt, "getenv", no_env)
    monkeypatch.setattr(rt, "home", home_of)
    assert await bundled_skills._has_chromium(None) is True

    # A runtime that cannot be asked has nothing.
    async def broken(tenant, name):
        raise OSError("offline")

    monkeypatch.setattr(rt, "getenv", broken)
    bundled_skills.forget()
    assert await bundled_skills.has(None, "chromium") is False
