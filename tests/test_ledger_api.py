"""Reading the Ledger, and who may read whose work
(docs/plans/ledger-and-agentboard.md §4, §5, §8).

`/api/v1/ledger` lists, shows and pages; `octo ledger` is its client; and the
two per-agent settings decide, for every `/api/v1` read and not only the
Ledger, whether a session of one agent may see the work of another. The sweep
at the end walks every v1 read route, so a route added later without the
check fails here.
"""

from __future__ import annotations

import asyncio
import json
import re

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
async def board(world):  # noqa: F811
    """`world` with the Ledger running and some work in it: Vera's two
    sessions have each had a turn, her bare agent has a schedule and its
    session a finished background task."""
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
    await ledger.drain()
    world["ledger"] = ledger
    world["bare_schedule"] = made.json()["id"]
    world["bare_task"] = task.json()["id"]
    yield world
    await ledger.stop()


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
    hidden = {
        vera["bare_session"].id, vera["bare"]["id"], board["bare_schedule"], board["bare_task"],
    }
    for path in _v1_reads():
        has_params = "{" in path
        url = _fill(board, path)
        params = {}
        if path == f"{PREFIX}/bg":
            params = {"session": vera["bare_session"].id}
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
    for route in ("sessions", "schedules", "ledger"):
        r = await c.get(f"{PREFIX}/{route}", headers=h, params={"agent": "vera-bare"})
        assert r.status_code == 404, route


# ------------------------------------------------------------------- octo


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
def test_the_tools_prompt_gains_one_sentence_and_nothing_else_changes(backend):
    """The only thing the Ledger adds to a turn is the sentence naming `octo
    ledger`; argv and env are built without it."""
    prompt = get_harness(backend).profile.tools_prompt
    flat = " ".join(prompt.split())
    assert flat.count("`octo ledger list` is the Ledger") == 1
    assert "octo ledger show <session>" in flat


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
