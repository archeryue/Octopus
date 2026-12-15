"""`octox notify` — an Agent telling its person on their devices
(docs/plans/agent-notify.md).

Pinned here: what reaches the device (decrypted as the device would), the
record and the Schedules page's "last told you" read from it, every rule of
whether a turn may — a conversation's may, a schedule's fire only while its
switch is on (including a later turn of its run, and a run whose schedule is
gone), a delegate's, a Channel's and an app's never — the hourly cap, the
scope, the fire telling its turn which schedule it is, the switch on create
and update through the API and `octox`, and the guide.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server import agent_notify
from server.agent_manager import AgentManager
from server.api_v1 import PREFIX
from server.harness.octo_guide import render_octo_guide
from server.mcp_identity import mint
from server.notifiers import NotifierManager
from server.notifiers.webhook import WebhookNotifier
from server.octo import cli
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from tests.test_api_v1 import world  # noqa: F401  (fixture)
from tests.test_browser_notifications import (  # noqa: F401  (fixture)
    _subscribed,
    devices,
)
from tests.test_octo_cli import octo

URL = f"{PREFIX}/notifications"


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def phone(world, devices, monkeypatch):  # noqa: F811
    """Vera's phone, subscribed, behind a real notifier manager; Archer has
    one too, which must never hear about Vera's work."""
    mgr = NotifierManager()
    mgr.set_db(world["db"])
    monkeypatch.setattr(session_manager, "_notifier_manager", mgr)
    hers, his = devices(), devices()
    await _subscribed(world["db"], mgr, hers, world["vera"]["user"]["id"])
    await _subscribed(world["db"], mgr, his, world["archer"]["user"]["id"])
    return {"hers": hers, "his": his}


async def _schedule(world, *, notify: bool, name: str = "Pick-up day") -> dict:  # noqa: F811
    r = await world["c"].post(
        f"{PREFIX}/schedules",
        headers=_as(world["vera"]["session_token"]),
        json={"prompt": "remind me", "name": name, "cron": "0 9 * * *", "notify": notify, "in_session": False},
    )
    assert r.status_code == 201, r.text
    return r.json()


# --------------------------------------------------------------- telling


async def test_a_conversation_tells_its_persons_devices_and_no_one_elses(world, phone):  # noqa: F811
    vera = world["vera"]
    r = await world["c"].post(
        URL,
        headers=_as(vera["session_token"]),
        json={"title": "The training run finished", "body": "Loss 1.92, best so far."},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sent"] is True and body["devices"] == 1 and body["schedule_id"] is None
    assert body["session_id"] == vera["session"].id
    assert "Sent to 1" in body["note"]
    assert phone["hers"].got == [
        {
            "type": "agent_notify",
            "title": "vera-agent · The training run finished",
            "body": "Loss 1.92, best so far.",
            "session_id": vera["session"].id,
            "question_id": None,
            # One per conversation: a later one replaces it on the screen.
            "tag": f"n:{vera['session'].id}",
            "quiet": False,
        }
    ]
    assert phone["his"].got == []
    rows = await (await world["db"].conn.execute(
        "SELECT user_id, agent_id, session_id, title, devices FROM agent_notifications"
    )).fetchall()
    assert [tuple(r) for r in rows] == [
        (vera["user"]["id"], vera["agent"]["id"], vera["session"].id, "The training run finished", 1)
    ]


async def test_quiet_and_no_device(world, phone, monkeypatch):  # noqa: F811
    vera = world["vera"]
    r = await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "FYI", "quiet": True})
    assert r.json()["sent"] is True
    assert phone["hers"].got[-1]["quiet"] is True
    # Nobody's device on: still recorded, and the Agent is told nothing rang.
    monkeypatch.setattr(session_manager, "_notifier_manager", NotifierManager())
    r = await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "Again"})
    body = r.json()
    assert body["sent"] is True and body["devices"] == 0
    assert "no device" in body["note"]


@pytest.mark.parametrize("origin", ["delegation", "channel", "app"])
async def test_a_delegate_a_channel_and_an_app_never_reach_the_persons_devices(world, phone, origin):  # noqa: F811
    vera = world["vera"]
    vera["session"].origin = origin
    try:
        r = await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "Hello"})
    finally:
        vera["session"].origin = "user"
    body = r.json()
    assert r.status_code == 201 and body["sent"] is False
    assert body["note"].startswith("Not sent.")
    assert phone["hers"].got == []


async def test_only_its_own_person_and_only_with_the_capability(world, phone):  # noqa: F811
    c, vera = world["c"], world["vera"]
    other = await c.post(
        URL, headers=_as(vera["session_token"]), json={"title": "x", "session": vera["bare_session"].id}
    )
    assert other.status_code == 404
    mute = await AgentManager(world["db"]).create_agent(name="mute", user_id=vera["user"]["id"], capabilities=["bg"])
    s = await session_manager.create_session(mute["id"], "mute's", vera["session"].working_dir)
    refused = await c.post(URL, headers=_as(mint(s.id, None, vera["user"]["id"])), json={"title": "x"})
    assert refused.status_code == 403 and "questions:write" in refused.json()["detail"]
    cross = await c.post(
        URL, headers=_as(world["archer"]["session_token"]), json={"title": "x", "session": vera["session"].id}
    )
    assert cross.status_code == 404
    assert phone["hers"].got == []


async def test_an_agent_is_held_to_its_hourly_cap(world, phone):  # noqa: F811
    vera = world["vera"]
    for _ in range(agent_notify.HOURLY_CAP):
        assert (await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "t"})).json()["sent"]
    over = (await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "t"})).json()
    assert over["sent"] is False and "last hour" in over["note"]
    assert len(phone["hers"].got) == agent_notify.HOURLY_CAP
    # An hour on, it may again.
    later = await agent_notify.notify(
        db=world["db"],
        notifier_manager=session_manager._notifier_manager,
        session=vera["session"],
        title="t",
        now=datetime.now(UTC) + timedelta(hours=1, minutes=1),
    )
    assert later.sent


# --------------------------------------------------------------- a schedule's run


async def test_a_fire_tells_only_while_its_schedule_may(world, phone):  # noqa: F811
    vera = world["vera"]
    sched = await _schedule(world, notify=False)
    session = vera["session"]
    session._turn_schedule_id = sched["id"]
    try:
        off = (await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "Bring the scope"})).json()
        assert off["sent"] is False and off["schedule_id"] == sched["id"]
        assert "notifications are off" in off["note"] and "Pick-up day" in off["note"]
        assert phone["hers"].got == []

        # The person flips the switch on the Schedules page.
        r = await world["c"].patch(
            f"/api/schedules/{sched['id']}", headers=_as(vera["token"]), json={"notify": True}
        )
        assert r.status_code == 200 and r.json()["notify"] is True
        on = (await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "Bring the scope"})).json()
        assert on["sent"] is True and on["schedule_id"] == sched["id"]
        assert phone["hers"].got[-1]["title"].endswith("Bring the scope")
    finally:
        session._turn_schedule_id = None

    # The Schedules page reads when it last told the person, and from which run.
    listed = (await world["c"].get("/api/schedules", headers=_as(vera["token"]))).json()
    row = next(s for s in listed if s["id"] == sched["id"])
    assert row["last_notified_title"] == "Bring the scope"
    assert row["last_notified_session_id"] == session.id and row["last_notified_at"]

    # Outside the fire, the same conversation's own turns may.
    own = (await world["c"].post(URL, headers=_as(vera["session_token"]), json={"title": "Done"})).json()
    assert own["sent"] is True and own["schedule_id"] is None


async def test_a_later_turn_of_a_fresh_run_and_a_run_whose_schedule_is_gone(world, phone):  # noqa: F811
    vera = world["vera"]
    sched = await _schedule(world, notify=True)
    run = await session_manager.create_session(vera["agent"]["id"], "run", vera["session"].working_dir, origin="schedule")
    await world["db"].update_schedule(sched["id"], last_run_session_id=run.id)
    token = mint(run.id, None, vera["user"]["id"])
    # A bg task's result, say: no schedule on the turn, but the run is the schedule's.
    told = (await world["c"].post(URL, headers=_as(token), json={"title": "It dropped 20%"})).json()
    assert told["sent"] is True and told["schedule_id"] == sched["id"]

    await world["c"].patch(f"/api/schedules/{sched['id']}", headers=_as(vera["token"]), json={"notify": False})
    held = (await world["c"].post(URL, headers=_as(token), json={"title": "again"})).json()
    assert held["sent"] is False and "off" in held["note"]

    await world["c"].delete(f"/api/schedules/{sched['id']}", headers=_as(vera["token"]))
    gone = (await world["c"].post(URL, headers=_as(token), json={"title": "again"})).json()
    assert gone["sent"] is False and "no longer exists" in gone["note"]
    assert len(phone["hers"].got) == 1


async def test_a_fire_says_whether_it_may_and_names_itself_to_its_turn(world, monkeypatch):  # noqa: F811
    vera = world["vera"]
    on = await _schedule(world, notify=True, name="watch")
    off = await _schedule(world, notify=False, name="report")
    body_on = ScheduleRunner._compose_prompt({**on, "recurrence_label": "daily"}, "p")
    body_off = ScheduleRunner._compose_prompt({**off, "recurrence_label": "daily"}, "p")
    assert "may notify the user" in body_on and "`octox notify`" in body_on
    assert "Notifications are off for this schedule" in body_off

    sent: list[dict] = []

    async def send_message(session_id, prompt, *a, **kw):
        sent.append({"session_id": session_id, **kw})
        if False:
            yield

    async def start_message(session_id, prompt, *a, **kw):
        sent.append({"session_id": session_id, **kw})

    monkeypatch.setattr(session_manager, "send_message", send_message)
    monkeypatch.setattr(session_manager, "start_message", start_message)
    runner: ScheduleRunner = world["runner"]
    await runner._fire(on["id"], vera["agent"]["id"], "p")
    assert sent[-1]["schedule_id"] == on["id"]
    # And a fire appended into a conversation names itself the same way.
    await world["db"].conn.execute(
        "UPDATE schedules SET origin_session_id = ? WHERE id = ?", (vera["session"].id, off["id"])
    )
    await runner._fire(off["id"], vera["agent"]["id"], "p", origin_session_id=vera["session"].id)
    assert sent[-1] == {"session_id": vera["session"].id, "schedule_id": off["id"]}


async def test_a_turn_carries_its_schedule_only_while_it_runs(world, monkeypatch):  # noqa: F811
    """`send_message` sets the turn's schedule for its whole length and clears
    it after, so a conversation's next turn is its own again."""
    vera = world["vera"]
    session = vera["session"]
    seen: list[str | None] = []

    async def no_runtime(*a, **kw):
        seen.append(session._turn_schedule_id)
        raise RuntimeError("stop here")

    monkeypatch.setattr(session_manager.turn_gate, "slot", lambda *a, **kw: _Slot(no_runtime))
    with pytest.raises(RuntimeError):
        async for _ in session_manager.send_message(session.id, "hi", schedule_id="sched-1"):
            pass
    assert seen == ["sched-1"]
    assert session._turn_schedule_id is None


class _Slot:
    def __init__(self, on_enter):
        self._on_enter = on_enter

    async def __aenter__(self):
        await self._on_enter()

    async def __aexit__(self, *exc):
        return False


# --------------------------------------------------------------- the switch


async def test_the_switch_through_octox(world, capsys):  # noqa: F811
    token = world["vera"]["session_token"]
    code, made, _ = await octo(
        world, capsys, "schedule", "create", "--prompt", "remind me", "--at", "2099-01-01T09:00", "--notify",
        "--new-session-each-fire", token=token,
    )
    assert code == cli.EXIT_OK and made["notify"] is True
    code, changed, _ = await octo(world, capsys, "schedule", "update", made["id"], "--no-notify", token=token)
    assert code == cli.EXIT_OK and changed["notify"] is False
    code, plain, _ = await octo(
        world, capsys, "schedule", "create", "--prompt", "report", "--every", "1h", "--new-session-each-fire",
        token=token,
    )
    assert plain["notify"] is False


async def test_octox_notify(world, phone, capsys):  # noqa: F811
    code, body, _ = await octo(
        world, capsys, "notify", "Pick-up day", "--body", "Bring the scope and rings.", "--quiet",
        token=world["vera"]["session_token"],
    )
    assert code == cli.EXIT_OK and body["sent"] is True
    got = phone["hers"].got[-1]
    assert got["body"] == "Bring the scope and rings." and got["quiet"] is True


def test_octox_notify_is_read_as_a_card():
    from server.harness.octo_call import recognize

    call = recognize('octox notify "Pick-up day" --body "Bring the scope"')
    assert call is not None and call["noun"] == "notify" and call["verb"] is None
    assert call["args"]["title"] == "Pick-up day"


def test_the_guide_says_when_to_tell_and_only_to_an_agent_that_may():
    guide = render_octo_guide(["ask", "schedule"])
    assert "octox notify" in guide and "Most results need no" in guide
    assert "--notify" in guide
    assert "octox notify \"<title>\"" not in render_octo_guide(["bg"])


def test_a_webhook_is_told_too():
    hook = WebhookNotifier(id="w", label="w", config={"url": "https://example.com"})
    assert hook.accepts("agent_notify") and hook.accepts("session_idle")
    assert not hook.accepts("question_pending")
