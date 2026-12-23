"""Reading the Ledger, and who may read whose work
(docs/plans/ledger-and-agentboard.md §4, §5, §8).

`/api/v1/ledger` lists, shows and pages; `octox ledger` is its client; and the
two per-agent settings decide, for every `/api/v1` read and not only the
Ledger, whether a session of one agent may see the work of another. The sweep
at the end walks every v1 read route, so a route added later without the
check fails here.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime

import pytest
from fastapi.routing import APIRoute

from server.api_v1 import PREFIX
from server.harness.registry import get_harness
from server.ledger import LedgerManager
from server.main import app
from server.octo import cli
from server.session_manager import session_manager
from tests.test_api_v1 import _as, world  # noqa: F401  (fixture)
from tests.test_octo_cli import _no_ambient_octo, octo  # noqa: F401  (fixture)


@pytest.fixture
async def board(world, monkeypatch):  # noqa: F811
    """`world` with the Ledger running and some work in it: Vera's two
    sessions have each had a turn, her bare agent has a schedule, and its
    session a finished background task, a delegation it started and an
    artifact it published."""
    from server.delegations import delegation_manager

    db = world["db"]
    ledger = LedgerManager()
    ledger.bind(session_manager, db)
    await ledger.start(backfill=False)
    c, vera = world["c"], world["vera"]
    for who in ("archer", "vera"):
        for key in ("session", "bare_session"):
            s = world[who][key]
            await session_manager._broadcast(
                {"type": "user_message", "session_id": s.id, "content": f"{who} {key} prompt"}
            )
            await session_manager._broadcast(
                {"type": "assistant_text", "session_id": s.id, "content": f"{who} {key} reply"}
            )
    made = await c.post(
        f"{PREFIX}/schedules", headers=_as(vera["token"]),
        json={"agent": "vera-bare", "prompt": "p", "interval_seconds": 3600},
    )
    assert made.status_code == 201
    task = await c.post(
        f"{PREFIX}/bg", headers=_as(vera["token"]),
        json={"command": "true", "session": vera["bare_session"].id},
    )
    assert task.status_code == 201
    for _ in range(100):
        if (await c.get(f"{PREFIX}/bg/{task.json()['id']}", headers=_as(vera["token"]))).json()["status"] != "running":
            break
        await asyncio.sleep(0.05)
    # The delegation's child turn is recorded, not run.
    async def start_message(sid, prompt, attachment_ids=None, **kw):
        return None

    monkeypatch.setattr(session_manager, "start_message", start_message)
    delegation_manager.bind(session_mgr=session_manager, db=db)
    asked = await c.post(
        f"{PREFIX}/delegations", headers=_as(vera["token"]),
        json={"agent": "vera-agent", "request": "bare's request", "session": vera["bare_session"].id},
    )
    assert asked.status_code == 201, asked.text
    report = f"{vera['bare_session'].working_dir}/bare-report.md"
    with open(report, "w") as f:
        f.write("# bare\n")
    published = await c.post(
        f"{PREFIX}/artifacts", headers=_as(vera["token"]),
        json={"path": "bare-report.md", "session": vera["bare_session"].id},
    )
    assert published.status_code == 201, published.text
    await db.create_channel(
        channel_id="bare-channel", user_id=vera["user"]["id"], name="Outside",
        agents=[vera["bare"]["id"]], kind="mcp", label="Outside", config={}, pairing_link=None,
        origin="http://here.test", secret_encrypted=None, now="2026-12-10T00:00:00+00:00",
    )
    # A skill of the bare agent's, which it wrote (skills.md §4, §6): its work.
    skill = await session_manager.skill_library.agent_write(
        vera["bare"]["id"], vera["user"]["id"],
        {"SKILL.md": b"---\nname: bare-word\ndescription: The bare agent's own.\n---\n\nHi.\n"},
    )
    await ledger.drain()
    world["ledger"] = ledger
    world["bare_skill"] = skill["skill"]["name"]
    world["bare_schedule"] = made.json()["id"]
    world["bare_task"] = task.json()["id"]
    world["bare_delegation"] = asked.json()["delegation_id"]
    world["bare_artifact"] = published.json()["artifact"]["id"]
    # And what its turn spent (usage.md §7), so the usage reads have its work.
    await world["db"].insert_usage([{
        "user_id": vera["user"]["id"], "session_id": vera["bare_session"].id,
        "agent_id": vera["bare"]["id"], "backend": "claude-code", "model": "claude-opus-5-5",
        "at": datetime.now(UTC).isoformat(), "output_tokens": 10, "cost_usd": 0.01,
        "cost_basis": "list", "source": "turn", "source_key": "bare-turn",
    }])
    yield world
    await ledger.stop()
    delegation_manager.shutdown()
    delegation_manager._records.clear()


async def _set(world, agent_key: str, **fields):  # noqa: F811
    vera = world["vera"]
    r = await world["c"].patch(
        f"/api/agents/{vera[agent_key]['id']}", headers=_as(vera["token"]), json=fields
    )
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------- the routes


async def test_a_person_lists_every_agents_work_most_recent_first(board):
    c, vera = board["c"], board["vera"]
    page = (await c.get(f"{PREFIX}/ledger", headers=_as(vera["token"]))).json()
    ids = [i["session_id"] for i in page["items"]]
    assert set(ids) == {vera["session"].id, vera["bare_session"].id}
    assert page["as_of"]
    stamps = [i["last_activity_at"] for i in page["items"]]
    assert stamps == sorted(stamps, reverse=True)
    item = next(i for i in page["items"] if i["session_id"] == vera["session"].id)
    assert item["agent_name"] == "vera-agent"
    assert item["summary"] == "vera session reply" and item["last_prompt"] == "vera session prompt"
    assert item["state"] == "idle" and item["turns"] == 1


async def test_filters_state_active_origin_q_agent_and_window(board):
    c, vera = board["c"], board["vera"]
    h = _as(vera["token"])

    async def ids(**params):
        r = await c.get(f"{PREFIX}/ledger", headers=h, params=params)
        assert r.status_code == 200, r.text
        return {i["session_id"] for i in r.json()["items"]}

    sid, bare = vera["session"].id, vera["bare_session"].id
    await session_manager._broadcast({"type": "status", "session_id": sid, "status": "running"})
    await board["ledger"].drain()
    assert await ids(active="true") == {sid}
    assert await ids(state=["working", "idle"]) == {sid, bare}
    assert await ids(state="idle") == {bare}
    assert await ids(agent="vera-bare") == {bare}
    assert await ids(q="bare_session reply") == {bare}
    assert await ids(q="100%_off") == set()
    assert await ids(origin="schedule") == set()
    assert await ids(origin=["user", "schedule"]) == {sid, bare}
    assert await ids(window="1h") == {sid, bare}
    for bad in ({"state": "busy"}, {"origin": "space"}, {"window": "1 h"}, {"changed_since": "soon"}):
        assert (await c.get(f"{PREFIX}/ledger", headers=h, params=bad)).status_code == 422
    assert (await c.get(f"{PREFIX}/ledger", headers=h, params={"agent": "nobody"})).status_code == 404


async def test_changed_since_answers_only_what_changed(board):
    c, vera = board["c"], board["vera"]
    h = _as(vera["token"])
    first = (await c.get(f"{PREFIX}/ledger", headers=h)).json()
    # `as_of` sits a margin before the read, so a write committing during it
    # is not missed; step past the margin to see a quiet answer.
    later = (await c.get(f"{PREFIX}/ledger", headers=h, params={"changed_since": first["items"][0]["updated_at"]})).json()
    assert later["items"] == []
    await session_manager._broadcast(
        {"type": "user_message", "session_id": vera["bare_session"].id, "content": "again"}
    )
    await board["ledger"].drain()
    changed = (await c.get(f"{PREFIX}/ledger", headers=h, params={"changed_since": first["as_of"]})).json()
    assert vera["bare_session"].id in {i["session_id"] for i in changed["items"]}


async def test_pages_without_skipping_or_repeating(board):
    c, vera = board["c"], board["vera"]
    for i in range(5):
        s = await session_manager.create_session(vera["agent"]["id"], f"extra {i}", vera["session"].working_dir)
        await session_manager._broadcast({"type": "user_message", "session_id": s.id, "content": "x"})
    await board["ledger"].drain()
    seen, cursor = [], None
    while True:
        page = (await c.get(
            f"{PREFIX}/ledger", headers=_as(vera["token"]),
            params={"limit": 2, **({"cursor": cursor} if cursor else {})},
        )).json()
        seen += [i["session_id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 7


async def test_an_item_and_its_timeline(board):
    c, vera = board["c"], board["vera"]
    h = _as(vera["token"])
    sid = vera["bare_session"].id
    item = (await c.get(f"{PREFIX}/ledger/{sid}", headers=h)).json()
    assert item["agent_name"] == "vera-bare" and item["files_touched"] == []
    events = (await c.get(f"{PREFIX}/ledger/{sid}/events", headers=h, params={"limit": 1})).json()
    assert len(events["items"]) == 1 and events["next_cursor"]
    rest = (await c.get(
        f"{PREFIX}/ledger/{sid}/events", headers=h, params={"cursor": events["next_cursor"]}
    )).json()
    kinds = [e["kind"] for e in events["items"] + rest["items"]]
    # Newest first: the task ended after it started, after the turn began.
    assert kinds == ["bg_completed", "bg_started", "turn_started"]
    assert (await c.get(f"{PREFIX}/ledger/nope", headers=h)).status_code == 404


async def test_no_account_sees_anothers_ledger(board):
    c, archer, vera = board["c"], board["archer"], board["vera"]
    h = _as(vera["token"])
    listed = (await c.get(f"{PREFIX}/ledger", headers=h)).json()
    assert archer["session"].id not in {i["session_id"] for i in listed["items"]}
    assert (await c.get(f"{PREFIX}/ledger/{archer['session'].id}", headers=h)).status_code == 404
    assert (await c.get(f"{PREFIX}/ledger/{archer['session'].id}/events", headers=h)).status_code == 404
    as_session = _as(vera["session_token"])
    assert (await c.get(f"{PREFIX}/ledger/{archer['session'].id}", headers=as_session)).status_code == 404


async def test_renaming_a_session_is_followed(board):
    c, vera = board["c"], board["vera"]
    sid = vera["session"].id
    r = await c.patch(f"/api/sessions/{sid}", headers=_as(vera["token"]), json={"name": "Release notes"})
    assert r.status_code == 200
    await board["ledger"].drain()
    item = (await c.get(f"{PREFIX}/ledger/{sid}", headers=_as(vera["token"]))).json()
    assert item["title"] == "Release notes"
    events = (await c.get(f"{PREFIX}/ledger/{sid}/events", headers=_as(vera["token"]))).json()
    assert events["items"][0]["kind"] == "renamed"
    assert events["items"][0]["text"] == "vera's work → Release notes"
    # The same name again is no rename.
    same = await c.patch(f"/api/sessions/{sid}", headers=_as(vera["token"]), json={"name": "Release notes"})
    assert same.status_code == 200
    await board["ledger"].drain()
    again = (await c.get(f"{PREFIX}/ledger/{sid}/events", headers=_as(vera["token"]))).json()
    assert len(again["items"]) == len(events["items"])


# --------------------------------------------------------------- visibility


async def test_the_settings_are_on_by_default_and_persist(board):
    c, vera = board["c"], board["vera"]
    got = (await c.get(f"/api/agents/{vera['bare']['id']}", headers=_as(vera["token"]))).json()
    assert got["ledger_sees_others"] is True and got["ledger_shared"] is True
    after = await _set(board, "bare", ledger_shared=False)
    assert after["ledger_shared"] is False and after["ledger_sees_others"] is True
    again = (await c.get(f"/api/agents/{vera['bare']['id']}", headers=_as(vera["token"]))).json()
    assert again["ledger_shared"] is False
    assert got["channels_may_read"] is True
    assert (await _set(board, "bare", channels_may_read=False))["channels_may_read"] is False
    made = await c.post(
        "/api/agents", headers=_as(vera["token"]),
        json={"name": "private one", "ledger_shared": False, "ledger_sees_others": False},
    )
    assert made.status_code == 201
    assert made.json()["ledger_shared"] is False and made.json()["ledger_sees_others"] is False


@pytest.mark.parametrize(
    ("sees_others", "shared", "visible"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
async def test_the_four_combinations(board, sees_others, shared, visible):
    """Vera's main agent reading her bare agent's work, from inside a session."""
    c, vera = board["c"], board["vera"]
    await _set(board, "agent", ledger_sees_others=sees_others)
    await _set(board, "bare", ledger_shared=shared)
    h = _as(vera["session_token"])
    bare = vera["bare_session"].id
    listed = (await c.get(f"{PREFIX}/ledger", headers=h)).json()
    assert (bare in {i["session_id"] for i in listed["items"]}) is visible
    # Its own work, always.
    assert vera["session"].id in {i["session_id"] for i in listed["items"]}
    assert ((await c.get(f"{PREFIX}/ledger/{bare}", headers=h)).status_code == 200) is visible
    # And a person sees everything, whatever the settings.
    person = (await c.get(f"{PREFIX}/ledger", headers=_as(vera["token"]))).json()
    assert bare in {i["session_id"] for i in person["items"]}


async def test_the_owning_agent_always_reads_its_own_work(board):
    c, vera = board["c"], board["vera"]
    await _set(board, "bare", ledger_shared=False, ledger_sees_others=False)
    h = _as(vera["bare_token"])
    assert (await c.get(f"{PREFIX}/ledger/{vera['bare_session'].id}", headers=h)).status_code == 200
    assert (await c.get(f"{PREFIX}/sessions/{vera['bare_session'].id}", headers=h)).status_code == 200
    assert (await c.get(f"{PREFIX}/bg/{board['bare_task']}", headers=h)).status_code == 200
    assert (await c.get(f"{PREFIX}/schedules/{board['bare_schedule']}", headers=h)).status_code == 200


# The path parameters of every v1 read, filled with the hidden agent's ids.
def _fill(world, path: str) -> str:  # noqa: F811
    vera = world["vera"]
    values = {
        "session_id": vera["bare_session"].id,
        "agent": vera["bare"]["id"],
        "schedule_id": world["bare_schedule"],
        "task_id": world["bare_task"],
        "delegation_id": world["bare_delegation"],
        "artifact_id": world["bare_artifact"],
        "name": world["bare_skill"],
    }
    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        assert name in values, (
            f"{path}: a v1 read with a new path parameter {{{name}}} — say here how to "
            "fill it with a private agent's data, so the visibility sweep covers it"
        )
        return values[name]
    return re.sub(r"\{(\w+)\}", sub, path)


# Reads that are not another agent's work, and why.
_NOT_AGENT_WORK = {
    f"{PREFIX}/whoami": "the caller itself",
    # Install telemetry, an admin's alone (multi-tenancy.md §8); it carries
    # counts, timings and error codes, never a transcript.
    f"{PREFIX}/monitor/": "install telemetry",
    # The account's Applications: the person's, not any agent's work.
    f"{PREFIX}/apps": "the account's apps",
    f"{PREFIX}/apps/": "the account's apps",
    # Which of the person's own routes there are (octo-cli.md §8.11): the
    # app's shape, nobody's work.
    f"{PREFIX}/routes": "the person's own routes",
}


def _v1_reads() -> list[str]:
    paths = []
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith(PREFIX) or "GET" not in r.methods:
            continue
        if any(r.path == k or (k.endswith("/") and r.path.startswith(k)) for k in _NOT_AGENT_WORK):
            continue
        paths.append(r.path)
    return paths


def test_the_sweep_covers_every_v1_read():
    reads = set(_v1_reads())
    assert {
        f"{PREFIX}/agents", f"{PREFIX}/agents/{{agent}}",
        f"{PREFIX}/sessions", f"{PREFIX}/sessions/{{session_id}}",
        f"{PREFIX}/sessions/{{session_id}}/messages",
        f"{PREFIX}/bg", f"{PREFIX}/bg/{{task_id}}",
        f"{PREFIX}/schedules", f"{PREFIX}/schedules/{{schedule_id}}",
        f"{PREFIX}/ledger", f"{PREFIX}/ledger/{{session_id}}",
        f"{PREFIX}/ledger/{{session_id}}/events",
        f"{PREFIX}/delegations", f"{PREFIX}/delegations/{{delegation_id}}",
        f"{PREFIX}/artifacts", f"{PREFIX}/artifacts/{{artifact_id}}",
        f"{PREFIX}/skills", f"{PREFIX}/skills/{{name}}",
    } <= reads


@pytest.mark.parametrize("private", [False, True])
async def test_no_v1_read_returns_a_private_agents_work(board, private):
    """Every GET under /api/v1, as a session of Vera's main agent, aimed at
    her bare agent's work. Shared: every read answers it (the sweep is not
    vacuous). Private: every one-thing read is a 404 and no list names it."""
    c, vera = board["c"], board["vera"]
    if private:
        await _set(board, "bare", ledger_shared=False)
    h = _as(vera["session_token"])
    # Not the delegation's id: it names the child session, which is the
    # asked agent's (Vera's main one) and so hers to see. What the bare agent
    # asked is its own work, and the sweep checks the delegation is hidden
    # through the session it was asked from.
    hidden = {
        vera["bare_session"].id, vera["bare"]["id"], board["bare_schedule"], board["bare_task"],
        board["bare_artifact"],
    }
    for path in _v1_reads():
        has_params = "{" in path
        url = _fill(board, path)
        params = {}
        if path in (f"{PREFIX}/bg", f"{PREFIX}/delegations", f"{PREFIX}/artifacts"):
            params = {"session": vera["bare_session"].id}
        # A skill is its Agent's (skills.md §4): read by naming the Agent.
        if path in (f"{PREFIX}/skills", f"{PREFIX}/skills/{{name}}"):
            params = {"agent": vera["bare"]["id"]}
        # Usage is a total: by Agent, a private one is folded into the rest.
        if path == f"{PREFIX}/usage/summary":
            r = await c.get(url, headers=h, params={"by": "agent", "since": "1d"})
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:200]}"
            leaked = [x for x in hidden if x in r.text]
            if private:
                assert not leaked and "~other" in r.text, f"{path} named a private agent's {leaked}"
            else:
                assert leaked, f"{path} listed none of the shared agent's work"
            continue
        r = await c.get(url, headers=h, params=params)
        if private and (has_params or params):
            assert r.status_code == 404, f"{path} answered {r.status_code} for a private agent"
            continue
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:200]}"
        body = r.text
        if private:
            leaked = [x for x in hidden if x in body]
            assert not leaked, f"{path} named a private agent's {leaked}"
        elif not has_params:
            assert any(x in body for x in hidden), f"{path} listed none of the shared agent's work"


async def test_an_agent_filter_naming_a_private_agent_is_a_404(board):
    c, vera = board["c"], board["vera"]
    await _set(board, "bare", ledger_shared=False)
    h = _as(vera["session_token"])
    for route in ("sessions", "schedules", "ledger", "skills"):
        r = await c.get(f"{PREFIX}/{route}", headers=h, params={"agent": "vera-bare"})
        assert r.status_code == 404, route


# ------------------------------------------------------------------- octox


async def test_octo_ledger_inside_a_session_starts_at_its_own_agent(board, capsys):
    vera = board["vera"]
    code, own, _ = await octo(board, capsys, "ledger", "list", token=vera["session_token"])
    assert code == cli.EXIT_OK
    assert [i["session_id"] for i in own["items"]] == [vera["session"].id]
    code, every, _ = await octo(board, capsys, "ledger", "list", "--all-agents", token=vera["session_token"])
    assert {i["session_id"] for i in every["items"]} == {vera["session"].id, vera["bare_session"].id}
    code, person, _ = await octo(board, capsys, "ledger", "list", token=vera["token"])
    assert len(person["items"]) == 2


async def test_octo_ledger_filters_show_and_events(board, capsys):
    vera = board["vera"]
    t = vera["token"]
    code, got, _ = await octo(
        board, capsys, "ledger", "list", "--state", "idle", "--state", "working",
        "--agent", "vera-bare", "--window", "7d", token=t,
    )
    assert code == cli.EXIT_OK and [i["session_id"] for i in got["items"]] == [vera["bare_session"].id]
    code, shown, _ = await octo(board, capsys, "ledger", "show", vera["bare_session"].id, token=t)
    assert shown["title"] == vera["bare_session"].name and "files_touched" in shown
    code, events, _ = await octo(board, capsys, "ledger", "events", vera["bare_session"].id, "--all", token=t)
    assert [e["kind"] for e in events["items"]][-1] == "turn_started"
    code, _, err = await octo(board, capsys, "ledger", "show", "nope", token=t)
    assert code == cli.EXIT_NOT_FOUND and json.loads(err)["error"]["status"] == 404
    with pytest.raises(SystemExit):
        cli.main(["ledger", "list", "--agent", "a", "--all-agents"])


async def test_octo_ledger_human_table(board, capsys):
    code, text, _ = await octo(board, capsys, "ledger", "list", "--human", token=board["vera"]["token"])
    assert code == cli.EXIT_OK
    assert text.splitlines()[0].split() == ["session_id", "agent_name", "state", "title", "last_activity_at", "summary"]


# ------------------------------------------------------- the direct path (§8)


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
@pytest.mark.parametrize("capabilities", [(), ("bg",), ("bg", "schedule", "delegate", "ask", "artifacts", "apps")])
def test_the_octo_guide_gains_one_sentence_and_nothing_else_changes(backend, capabilities):
    """The only thing the Ledger adds to a turn is the sentence naming `octox
    ledger` in the `octox` guide — once, whatever the agent may do, since a read
    needs no capability; argv and env are built without it."""
    from server.harness.octo_guide import render_octo_guide

    prompt = render_octo_guide(capabilities, shell_note=get_harness(backend).profile.shell_note)
    flat = " ".join(prompt.split())
    assert flat.count("`octox ledger list` is the Ledger") == 1
    assert "octox ledger show <session>" in flat


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
async def test_a_turns_argv_and_env_are_the_same_with_the_ledger_running(backend, monkeypatch):
    from server import crypto
    from server.config import settings
    from server.database import Database
    from server.harness import RunConfig
    from server.session_manager import SessionManager

    monkeypatch.setattr(settings, "master_key", "test-master-key")
    crypto._MASTER_CACHE.clear()

    def render():
        run = get_harness(backend).create_run(RunConfig(session_id="s1", user_id="u1"))
        argv, kwargs = run.build_argv("hi", "/tmp", None)
        env = {k: v for k, v in kwargs["env"].items() if k != "OCTO_TOKEN"}  # minted per call
        return argv, env

    without = render()
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    ledger = LedgerManager()
    ledger.bind(mgr, db)
    await ledger.start()
    try:
        assert render() == without
    finally:
        await ledger.stop()
        await db.close()


async def test_a_delegations_child_names_its_asking_session_only_to_who_may_read_it(board):
    """The child of a delegation is the asked agent's session, so a session
    of that agent reads it; the session that asked is named on it only while
    its own agent is readable too."""
    c, vera = board["c"], board["vera"]
    h = _as(vera["session_token"])
    child = board["bare_delegation"]
    bare_sid = vera["bare_session"].id
    # The child's turn was recorded, not run; give the Ledger one to see.
    await session_manager._broadcast({"type": "user_message", "session_id": child, "content": "go"})
    await board["ledger"].drain()

    async def pointers() -> tuple:
        shown = (await c.get(f"{PREFIX}/sessions/{child}", headers=h)).json()
        listed = next(
            s for s in (await c.get(f"{PREFIX}/sessions", headers=h)).json()["items"] if s["id"] == child
        )
        item = (await c.get(f"{PREFIX}/ledger/{child}", headers=h)).json()
        return shown["parent_session_id"], listed["parent_session_id"], item["parent_session_id"]

    assert await pointers() == (bare_sid, bare_sid, bare_sid)
    await _set(board, "bare", ledger_shared=False)
    assert await pointers() == (None, None, None)
    # The person sees everything of their own.
    person = (await c.get(f"{PREFIX}/sessions/{child}", headers=_as(vera["token"]))).json()
    assert person["parent_session_id"] == bare_sid
