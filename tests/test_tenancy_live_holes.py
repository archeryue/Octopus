"""The live cross-account holes, closed (multi-tenancy-gaps.md §9 step 1).

One attack in three parts, so one file: S2 broadcast another account's session
ids to every browser, X1 let any signed-in socket act on a session it was told
about, and S1 let a schedule fire into it. Plus the rule underneath all three:
once accounts exist, a bearer that names no owner is refused rather than read
as "everyone's".

Every refusal is checked twice — the answer, and that the other account's
session was not touched — because a 404 on the read and a 200 on the write is
the popular way to get this half right.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from server import deps
from server.config import settings
from server.mcp_identity import mint
from server.routers import schedules as schedules_routes
from server.routers.ws import handle_client_message
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from server.workspace import paths_for
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)

# --------------------------------------------------------------- X1: the socket

_ACTIONS: list[dict[str, Any]] = [
    {"type": "send_message", "content": "hello"},
    {"type": "interrupt"},
    {"type": "approve_tool", "tool_use_id": "t1"},
    {"type": "deny_tool", "tool_use_id": "t1", "reason": "no"},
    {"type": "answer_question", "question_id": "q1", "answers": ["yes"]},
]

_MANAGER_METHODS = ("start_message", "interrupt", "approve_tool", "deny_tool", "answer_question")


@pytest.fixture
def manager_calls(monkeypatch):
    """Record every call a socket message makes into the session manager."""
    calls: list[tuple[str, str]] = []

    def recorder(name: str):
        async def record(session_id, *args, **kwargs):
            calls.append((name, session_id))
            return True
        return record

    for name in _MANAGER_METHODS:
        monkeypatch.setattr(session_manager, name, recorder(name))
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("action", _ACTIONS, ids=[a["type"] for a in _ACTIONS])
async def test_a_socket_cannot_act_on_another_accounts_session(
    two_accounts, manager_calls, action  # noqa: F811
):
    ctx = two_accounts
    archer_session = ctx["archer"]["session"]
    sent: list[dict] = []

    async def send(frame):
        sent.append(frame)

    await handle_client_message(
        session_manager,
        ctx["vera"]["user"]["id"],
        {**action, "session_id": archer_session.id},
        send,
    )

    assert manager_calls == [], f"Vera's socket reached Archer's session: {manager_calls}"
    assert sent == [
        {"type": "error", "session_id": archer_session.id, "message": "Session not found"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", _ACTIONS, ids=[a["type"] for a in _ACTIONS])
async def test_a_socket_acts_on_its_own_accounts_session(
    two_accounts, manager_calls, action  # noqa: F811
):
    ctx = two_accounts
    vera_session = ctx["vera"]["session"]

    async def send(frame):
        raise AssertionError(f"unexpected error frame: {frame}")

    await handle_client_message(
        session_manager,
        ctx["vera"]["user"]["id"],
        {**action, "session_id": vera_session.id},
        send,
    )
    assert [sid for _, sid in manager_calls] == [vera_session.id]


@pytest.mark.asyncio
async def test_a_foreign_session_is_indistinguishable_from_a_missing_one(
    two_accounts, manager_calls  # noqa: F811
):
    """The socket must not be a way to probe which ids exist."""
    ctx = two_accounts
    answers: list[list[dict]] = []
    for sid in (ctx["archer"]["session"].id, "no-such-session"):
        sent: list[dict] = []

        async def send(frame, sent=sent):
            sent.append(frame)

        await handle_client_message(
            session_manager, ctx["vera"]["user"]["id"],
            {"type": "interrupt", "session_id": sid}, send,
        )
        answers.append([{**f, "session_id": "-"} for f in sent])
    assert answers[0] == answers[1]


@pytest.mark.asyncio
async def test_only_a_persons_bearer_opens_the_socket(two_accounts):  # noqa: F811
    ctx = two_accounts
    vera = ctx["vera"]
    assert await deps.browser_user_for(vera["token"]) == (True, vera["user"]["id"])

    # An agent's MCP scope bearer, even its own owner's, does not open it.
    scope = mint(vera["session"].id, None, vera["user"]["id"])
    assert await deps.browser_user_for(scope) == (False, None)

    # Nor does the retired install token, nor nothing.
    assert await deps.browser_user_for(settings.auth_token) == (False, None)
    assert await deps.browser_user_for("") == (False, None)


@pytest.mark.asyncio
async def test_before_accounts_the_install_token_opens_the_socket(monkeypatch):
    monkeypatch.setattr(deps, "_user_manager", None)
    monkeypatch.setattr(deps, "_accounts_exist", None)
    assert await deps.browser_user_for(settings.auth_token) == (True, None)
    assert await deps.browser_user_for("wrong") == (False, None)


# ------------------------------------------- a bearer must name an owner

@pytest.mark.asyncio
async def test_a_scope_bearer_naming_no_owner_is_refused_once_accounts_exist(
    two_accounts,  # noqa: F811
):
    """`None` reads as "filter by nobody" — every account's rows. A scope
    minted for an unowned session must not become that skeleton key."""
    ctx = two_accounts
    c = ctx["client"]
    ownerless = mint(ctx["vera"]["session"].id, None, None)

    resp = await c.get("/api/sessions", headers=_as(ownerless))
    assert resp.status_code == 401, resp.text
    assert await deps.scope_user_id_for(ownerless) == (False, None)


@pytest.mark.asyncio
async def test_a_scope_bearer_naming_its_owner_still_works(two_accounts):  # noqa: F811
    ctx = two_accounts
    c = ctx["client"]
    vera = ctx["vera"]
    scoped = mint(vera["session"].id, None, vera["user"]["id"])

    resp = await c.get("/api/sessions", headers=_as(scoped))
    assert resp.status_code == 200, resp.text
    assert {s["name"] for s in resp.json()} == {"vera's work"}


# ------------------------------------------- S2: frames carry their owner

@pytest.fixture
def frames_by_account(two_accounts):  # noqa: F811
    """Subscribe one browser per account, as the socket does."""
    ctx = two_accounts
    received: dict[str, list[dict]] = {"archer": [], "vera": []}
    for who in received:
        async def cb(msg, who=who):
            received[who].append(msg)
        session_manager.on_broadcast(f"test-{who}", cb, ctx[who]["user"]["id"])
    yield received
    for who in received:
        session_manager.remove_broadcast(f"test-{who}")


def _archived(frames: list[dict]) -> list[dict]:
    return [f for f in frames if f.get("type") == "session_archived"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True], ids=["archive", "archive-and-replace"])
async def test_archiving_tells_only_the_owner(two_accounts, frames_by_account, replace):  # noqa: F811
    ctx = two_accounts
    await session_manager.archive_session(ctx["archer"]["session"].id, replace=replace)

    assert _archived(frames_by_account["vera"]) == [], (
        "Vera's browser was told Archer's session ids"
    )
    assert len(_archived(frames_by_account["archer"])) == 1


@pytest.mark.asyncio
async def test_a_replacement_stays_in_its_owners_account(two_accounts):  # noqa: F811
    """With no agent on the archived session, the successor goes to its
    owner's Default Agent — not to the first account's."""
    ctx = two_accounts
    db = ctx["db"]
    vera = ctx["vera"]
    await db.save_agent(
        agent_id="vera-default", name="Octo", created_at="t", updated_at="t",
        is_system=True, user_id=vera["user"]["id"],
    )
    await db.save_agent(
        agent_id="archer-default", name="Octo", created_at="t", updated_at="t",
        is_system=True, user_id=ctx["archer"]["user"]["id"],
    )
    vera["session"].agent_id = None

    new = await session_manager.archive_session(vera["session"].id, replace=True)

    assert new is not None
    assert new.agent_id == "vera-default"
    assert new.user_id == vera["user"]["id"]


@pytest.mark.asyncio
async def test_a_finished_schedule_session_is_announced_only_to_its_owner(
    two_accounts, frames_by_account  # noqa: F811
):
    ctx = two_accounts
    fired = await session_manager.create_session(
        ctx["archer"]["agent"]["id"], origin="schedule"
    )
    assert await session_manager.auto_archive_scheduled_session(fired.id)
    assert _archived(frames_by_account["vera"]) == []
    assert len(_archived(frames_by_account["archer"])) == 1


@pytest.mark.asyncio
async def test_evicting_an_agents_sessions_tells_only_the_owner(
    two_accounts, frames_by_account  # noqa: F811
):
    ctx = two_accounts
    await session_manager.evict_agent_sessions(ctx["archer"]["agent"]["id"])
    assert _archived(frames_by_account["vera"]) == []
    assert len(_archived(frames_by_account["archer"])) == 1


# ----------------------------- sessions rebuilt without their owner

async def _seed_turn(session) -> None:
    await session_manager.db.append_message(
        session_id=session.id, seq=0, role="user", type="text", content="q0",
    )
    await session_manager.db.flush()
    session._message_count = 1


async def _stored_owner(session_id: str) -> str | None:
    rows = await session_manager.db.load_sessions(include_archived=True, user_id=None)
    return next(r["user_id"] for r in rows if r["id"] == session_id)


@pytest.mark.asyncio
async def test_a_rewind_fork_takes_its_parents_place_in_the_same_account(
    two_accounts, frames_by_account  # noqa: F811
):
    """`/rewind` archives the parent and puts the fork in its place. The fork
    was built without an owner — in memory and in its row — so with accounts
    the conversation vanished from its own account the moment it was rewound;
    and the swap is announced with the fifth `session_archived` sender."""
    ctx = two_accounts
    archer = ctx["archer"]["user"]["id"]
    parent = ctx["archer"]["session"]
    await _seed_turn(parent)

    fork = await session_manager.fork_session(parent.id, 0, user_id=archer)

    assert fork.user_id == archer
    assert await _stored_owner(fork.id) == archer
    assert session_manager.get_session(fork.id, archer) is fork
    assert _archived(frames_by_account["vera"]) == []
    assert [f["new_session_id"] for f in _archived(frames_by_account["archer"])] == [fork.id]


@pytest.mark.asyncio
async def test_a_full_copy_fork_is_its_owners_and_so_is_its_copy(
    two_accounts, frames_by_account  # noqa: F811
):
    """`/fork` copies the working directory: the copy is the owner's files, so
    it goes under the owner's directory, and the new session is announced to
    the owner alone."""
    ctx = two_accounts
    archer = ctx["archer"]["user"]["id"]
    parent = ctx["archer"]["session"]
    await _seed_turn(parent)

    fork = await session_manager.duplicate_session(parent.id, user_id=archer)

    assert fork.user_id == archer
    assert await _stored_owner(fork.id) == archer
    assert session_manager.get_session(fork.id, archer) is fork
    forks_dir = paths_for(archer).forks.resolve()
    assert Path(fork.working_dir).resolve().parent == forks_dir
    assert session_manager._is_fork_copy_dir(fork.working_dir, archer)
    assert not session_manager._is_fork_copy_dir(
        str(paths_for(ctx["vera"]["user"]["id"]).forks / "x"), archer
    )

    def forked(frames):
        return [f for f in frames if f.get("type") == "session_forked"]

    assert forked(frames_by_account["vera"]) == []
    assert [f["fork_session_id"] for f in forked(frames_by_account["archer"])] == [fork.id]


@pytest.mark.asyncio
async def test_an_unarchived_session_comes_back_whole_and_to_its_owner(
    two_accounts, frames_by_account  # noqa: F811
):
    """Unarchive rebuilt the session by hand and had lost `user_id`, `model`
    and `app_id`: a restored conversation belonged to nobody."""
    ctx = two_accounts
    archer = ctx["archer"]["user"]["id"]
    session = ctx["archer"]["session"]
    resp = await ctx["client"].patch(
        f"/api/sessions/{session.id}", json={"model": "claude-sonnet-5-5"},
        headers=_as(ctx["archer"]["token"]),
    )
    assert resp.status_code == 200, resp.text
    await session_manager.archive_session(session.id, replace=False)

    restored = await session_manager.unarchive_session(session.id, archer)

    assert restored.user_id == archer
    assert restored.model == "claude-sonnet-5-5"
    assert session_manager.get_session(session.id, archer) is restored

    def unarchived(frames):
        return [f for f in frames if f.get("type") == "session_unarchived"]

    assert unarchived(frames_by_account["vera"]) == []
    assert len(unarchived(frames_by_account["archer"])) == 1


# ------------------------------------------- the bus fails closed

@pytest.mark.asyncio
async def test_a_frame_with_no_owner_reaches_no_accounts_browser(
    two_accounts, frames_by_account  # noqa: F811
):
    """Every leak in this file was one frame that forgot its owner, delivered
    to everyone. Now a frame nobody can be named for goes to the internal
    subscribers only."""
    internal: list[dict] = []

    async def cb(msg):
        internal.append(msg)

    session_manager.on_broadcast("test-internal", cb)
    try:
        await session_manager._broadcast({"type": "mystery"})
        await session_manager._broadcast({"type": "mystery", "session_id": "no-such-session"})
    finally:
        session_manager.remove_broadcast("test-internal")

    assert frames_by_account["archer"] == []
    assert frames_by_account["vera"] == []
    assert len(internal) == 2


@pytest.mark.asyncio
async def test_before_accounts_every_browser_still_gets_every_frame():
    """The pre-accounts install: a browser subscribes with no account and
    sees everything, exactly as before."""
    received: list[dict] = []

    async def cb(msg):
        received.append(msg)

    session_manager.on_broadcast("test-browser", cb, None)
    try:
        await session_manager._broadcast({"type": "schedules_changed"})
    finally:
        session_manager.remove_broadcast("test-browser")
    assert received == [{"type": "schedules_changed"}]


def _broadcast_calls_without_an_owner() -> list[str]:
    """Every `_broadcast(...)` under server/ that neither passes `user_id=` nor
    sends a dict literal with a `session_id` key (which `_audience` resolves).
    Calls forwarding an event built elsewhere are listed by function, below,
    each one reviewed: the event it forwards carries `session_id`."""
    found = []
    for path in sorted(Path("server").rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "_broadcast"):
                    continue
                if any(k.arg == "user_id" for k in node.keywords):
                    continue
                arg = node.args[0] if node.args else None
                if isinstance(arg, ast.Dict) and any(
                    isinstance(k, ast.Constant) and k.value == "session_id" for k in arg.keys
                ):
                    continue
                found.append(f"{path}:{fn.name}")
    return sorted(set(found))


# Forwarders, each checked by hand. The turn and question senders forward an
# event built with "session_id" (`_event_to_ws_message`'s every shape, and the
# dicts a few lines above each call); the research manager's `_broadcast` is a
# shim whose every caller passes a dict literal with "session_id";
# `auth_token_rotated` is an install frame meant only for pre-accounts browsers
# (once accounts exist the install token opens nothing), which is exactly what
# the fail-closed rule gives it.
_REVIEWED_FORWARDERS = {
    "server/research/manager.py:_broadcast",
    "server/routers/auth.py:rotate_token",
    "server/sessions/questions.py:_deliver_question_answer",
    "server/sessions/questions.py:create_pending_question",
    "server/sessions/turns.py:_handle_idle_event",
    "server/sessions/turns.py:interrupt",
    "server/sessions/turns.py:send_message",
}


def test_every_frame_names_its_owner():
    """multi-tenancy-gaps.md §7.5: every frame resolves an owner, or is on a
    reviewed list. A new sender that names neither fails here — before it
    ships a frame that, with the bus failing closed, would reach nobody."""
    assert set(_broadcast_calls_without_an_owner()) <= _REVIEWED_FORWARDERS, (
        sorted(set(_broadcast_calls_without_an_owner()) - _REVIEWED_FORWARDERS)
    )


# ------------------------------------------- S1: schedules into another's session

@pytest.fixture
async def schedule_runner(two_accounts, monkeypatch):  # noqa: F811
    ctx = two_accounts
    runner = ScheduleRunner(session_manager, ctx["db"])
    await runner.initialize()
    monkeypatch.setattr(schedules_routes, "_db", ctx["db"])
    monkeypatch.setattr(schedules_routes, "_runner", runner)
    yield runner
    await runner.shutdown()


async def _schedules_pointing_at(db, session_id: str) -> list[dict]:
    return [r for r in await db.load_schedules(user_id=None) if r.get("origin_session_id") == session_id]


def _schedule_routes(ctx) -> list[tuple[str, dict]]:
    archer_agent = ctx["archer"]["agent"]["id"]
    vera_sid = ctx["vera"]["session"].id
    body = {"name": "poll", "prompt": "check the queue", "interval_seconds": 900}
    return [
        ("/api/schedules", {**body, "agent_id": archer_agent, "session_id": vera_sid}),
        (f"/api/agents/{archer_agent}/schedules", {**body, "session_id": vera_sid}),
        (f"/api/agents/{archer_agent}/schedules/from_text",
         {"text": "30m check the queue", "session_id": vera_sid}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [0, 1, 2], ids=["schedules", "agent-schedules", "from-text"])
async def test_a_schedule_cannot_point_at_another_accounts_session(
    two_accounts, schedule_runner, route  # noqa: F811
):
    ctx = two_accounts
    c = ctx["client"]
    path, body = _schedule_routes(ctx)[route]

    resp = await c.post(path, json=body, headers=_as(ctx["archer"]["token"]))

    assert resp.status_code == 404, resp.text
    assert await _schedules_pointing_at(ctx["db"], ctx["vera"]["session"].id) == []


@pytest.mark.asyncio
async def test_a_schedule_cannot_point_at_another_agents_session_of_the_same_owner(
    two_accounts, schedule_runner  # noqa: F811
):
    """The origin must be the schedule's own agent's session, not merely the
    same account's: a fire runs with the session's agent, credential and
    workspace, which would not be the agent the schedule belongs to."""
    ctx = two_accounts
    archer = ctx["archer"]
    from server.agent_manager import AgentManager

    other = await AgentManager(ctx["db"]).create_agent(name="Archer's other", user_id=archer["user"]["id"])
    resp = await ctx["client"].post(
        f"/api/agents/{other['id']}/schedules",
        json={"name": "poll", "prompt": "p", "interval_seconds": 900,
              "session_id": archer["session"].id},
        headers=_as(archer["token"]),
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_a_schedule_may_point_at_its_own_agents_session(two_accounts, schedule_runner):  # noqa: F811
    ctx = two_accounts
    archer = ctx["archer"]
    resp = await ctx["client"].post(
        f"/api/agents/{archer['agent']['id']}/schedules",
        json={"name": "poll", "prompt": "p", "interval_seconds": 900,
              "session_id": archer["session"].id},
        headers=_as(archer["token"]),
    )
    assert resp.status_code == 201, resp.text
    assert len(await _schedules_pointing_at(ctx["db"], archer["session"].id)) == 1


@pytest.mark.asyncio
async def test_a_stored_foreign_origin_fires_into_a_fresh_session(
    two_accounts, schedule_runner, monkeypatch  # noqa: F811
):
    """A row that already points at another account's session — written
    before the check existed — is checked again when it fires, and runs in a
    fresh session of its own agent instead."""
    ctx = two_accounts
    archer_agent = ctx["archer"]["agent"]["id"]
    vera_session = ctx["vera"]["session"]

    appended: list[str] = []
    created: list[str | None] = []

    async def start_message(session_id, *a, **k):
        appended.append(session_id)

    real_create = session_manager.create_session

    async def create_session(agent_id=None, *a, **k):
        created.append(agent_id)
        return await real_create(agent_id, *a, **k)

    async def send_message(session_id, *a, **k):
        if False:
            yield None

    monkeypatch.setattr(session_manager, "start_message", start_message)
    monkeypatch.setattr(session_manager, "create_session", create_session)
    monkeypatch.setattr(session_manager, "send_message", send_message)

    await schedule_runner._fire("s-legacy", archer_agent, "check", origin_session_id=vera_session.id)

    assert appended == [], "the fire appended into Vera's session"
    assert created == [archer_agent]


# ------------------------------------------- S8: schedules_changed

@pytest.mark.asyncio
async def test_a_schedule_change_is_announced_only_to_its_agents_owner(
    two_accounts, schedule_runner, frames_by_account  # noqa: F811
):
    ctx = two_accounts
    archer = ctx["archer"]
    headers = _as(archer["token"])

    def changed(frames):
        return [f for f in frames if f.get("type") == "schedules_changed"]

    created = await ctx["client"].post(
        f"/api/agents/{archer['agent']['id']}/schedules",
        json={"name": "poll", "prompt": "p", "interval_seconds": 900}, headers=headers,
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert (await ctx["client"].patch(
        f"/api/schedules/{sid}", json={"enabled": False}, headers=headers
    )).status_code == 200
    assert (await ctx["client"].delete(f"/api/schedules/{sid}", headers=headers)).status_code == 204

    assert changed(frames_by_account["vera"]) == []
    assert len(changed(frames_by_account["archer"])) == 3
