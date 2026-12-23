"""An application telling its person on their devices (docs/plans/agent-notify.md §8).

Pinned here: off until the person allows it, for an app made before this and
one made now; allowed, the push its person's device decrypts (titled as the
app, one per app on the screen, a tap opening the app) and no one else's;
the scoped token of that app and no other; the limits `octox notify` keeps;
the hourly cap per app; the record; the status read; the grant through the
person's own route and never an Agent's; and the address a backend is given.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from server import app_notify
from server.app_backends import script_env
from server.applications import app_scope_token
from server.applications import application_manager as singleton_application_manager
from server.mcp_identity import mint
from server.notifiers import NotifierManager
from server.routers import applications as applications_mod
from server.session_manager import session_manager
from tests.test_api_v1 import world  # noqa: F401  (fixture)
from tests.test_browser_notifications import (  # noqa: F401  (fixture)
    _subscribed,
    devices,
)


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _app_token(app_id: str) -> dict[str, str]:
    return {"X-Octopus-App-Token": app_scope_token(app_id)}


async def _app(db, user_id: str, name: str) -> dict:
    app_id = uuid.uuid4().hex[:12]
    now = datetime.now(UTC).isoformat()
    await db.save_application(
        app_id=app_id, name=name, app_dir=f"/tmp/apps/{app_id}", created_at=now,
        updated_at=now, user_id=user_id, status="ready",
    )
    row = await db.get_application(app_id, user_id=user_id)
    assert row is not None
    return row


@pytest.fixture
async def apps(world, devices, monkeypatch):  # noqa: F811
    """Vera's app and Archer's, a phone each behind a real notifier manager."""
    db = world["db"]
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(singleton_application_manager)
    mgr = NotifierManager()
    mgr.set_db(db)
    monkeypatch.setattr(session_manager, "_notifier_manager", mgr)
    hers, his = devices(), devices()
    await _subscribed(db, mgr, hers, world["vera"]["user"]["id"])
    await _subscribed(db, mgr, his, world["archer"]["user"]["id"])
    shape = await _app(db, world["vera"]["user"]["id"], "Shape")
    vault = await _app(db, world["archer"]["user"]["id"], "Sapphire")
    yield {"shape": shape, "vault": vault, "hers": hers, "his": his}
    singleton_application_manager.shutdown()


async def _allow(world, row: dict, allowed: bool = True, who: str = "vera"):  # noqa: F811
    return await world["c"].put(
        f"/api/applications/{row['id']}/notifications",
        headers=_as(world[who]["token"]),
        json={"allowed": allowed},
    )


def _notify_url(row: dict) -> str:
    return f"/apps/{row['id']}/octopus/notify"


# --------------------------------------------------------------- the grant


async def test_off_until_the_person_allows_it(world, apps):  # noqa: F811
    shape = apps["shape"]
    assert shape["allow_notifications"] is False
    listed = (await world["c"].get("/api/applications", headers=_as(world["vera"]["token"]))).json()
    assert next(a for a in listed if a["id"] == shape["id"])["allow_notifications"] is False

    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "Weighed in"})
    assert r.status_code == 403, r.text
    assert "Notifications page" in r.json()["detail"]
    assert apps["hers"].got == []
    count = (await (await world["db"].conn.execute("SELECT COUNT(*) FROM app_notifications")).fetchone())[0]
    assert count == 0


async def test_allowed_it_tells_its_person_as_the_app_and_a_tap_opens_it(world, apps):  # noqa: F811
    shape = apps["shape"]
    r = await _allow(world, shape)
    assert r.status_code == 200 and r.json()["allow_notifications"] is True

    r = await world["c"].post(
        _notify_url(shape),
        headers=_app_token(shape["id"]),
        json={"title": "  New low:\n 71.2 kg  ", "body": "Down 0.4 this week."},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sent"] is True and body["delivered_count"] == 1
    assert body["remaining_this_hour"] == app_notify.HOURLY_CAP - 1
    assert "Sent to 1" in body["note"]
    assert apps["hers"].got == [
        {
            "type": "app_notify",
            "title": "Shape · New low: 71.2 kg",
            "body": "Down 0.4 this week.",
            "session_id": None,
            "question_id": None,
            # One per app on the screen.
            "tag": f"a:{shape['id']}",
            "quiet": False,
            "url": f"/?app={shape['id']}",
        }
    ]
    # Another person's device never hears of it.
    assert apps["his"].got == []
    rows = await (await world["db"].conn.execute(
        "SELECT user_id, app_id, title, body, devices, quiet FROM app_notifications"
    )).fetchall()
    assert [tuple(x) for x in rows] == [
        (world["vera"]["user"]["id"], shape["id"], "New low: 71.2 kg", "Down 0.4 this week.", 1, 0)
    ]


async def test_quiet_the_limits_and_no_device(world, apps, monkeypatch):  # noqa: F811
    shape = apps["shape"]
    await _allow(world, shape)
    r = await world["c"].post(
        _notify_url(shape), headers=_app_token(shape["id"]),
        json={"title": "T" * 300, "body": "B" * 900, "quiet": True},
    )
    assert r.status_code == 201
    got = apps["hers"].got[-1]
    assert got["quiet"] is True
    assert got["title"] == "Shape · " + "T" * app_notify.TITLE_MAX
    assert got["body"] == "B" * app_notify.BODY_MAX
    # The same bounds as `octox notify` at the door.
    for bad in ({"title": ""}, {"title": "x" * 501}, {"title": "x", "body": "y" * 4001}, {}):
        r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json=bad)
        assert r.status_code == 422, (bad, r.text)
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": " \n "})
    assert r.status_code == 422
    # Nobody's device on: still recorded, and the app is told nothing rang.
    monkeypatch.setattr(session_manager, "_notifier_manager", NotifierManager())
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "Again"})
    assert r.status_code == 201
    assert r.json()["delivered_count"] == 0 and "nothing rang" in r.json()["note"]


async def test_taking_the_grant_back_stops_it(world, apps):  # noqa: F811
    shape = apps["shape"]
    await _allow(world, shape)
    await _allow(world, shape, False)
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "x"})
    assert r.status_code == 403
    # Archived, it may not, granted or not.
    await _allow(world, shape)
    await world["db"].update_application(shape["id"], archived=True)
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "x"})
    assert r.status_code == 403 and "archived" in r.json()["detail"]
    # And the person may still take it back from an archived app.
    assert (await _allow(world, shape, False)).status_code == 200


# --------------------------------------------------------------- the cap


async def test_at_most_the_cap_an_hour_per_app(world, apps):  # noqa: F811
    shape = apps["shape"]
    await _allow(world, shape)
    db = world["db"]
    # Nine sent within the hour, one just outside it.
    old = (datetime.now(UTC) - timedelta(minutes=61)).isoformat()
    await db.record_app_notification(
        notification_id="old", user_id=world["vera"]["user"]["id"], app_id=shape["id"],
        title="old", body="", quiet=False, devices=1, created_at=old,
    )
    for i in range(app_notify.HOURLY_CAP - 1):
        await db.record_app_notification(
            notification_id=f"n{i}", user_id=world["vera"]["user"]["id"], app_id=shape["id"],
            title="t", body="", quiet=False, devices=1, created_at=datetime.now(UTC).isoformat(),
        )
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "tenth"})
    assert r.status_code == 201 and r.json()["remaining_this_hour"] == 0
    r = await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "eleventh"})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "3600"
    assert str(app_notify.HOURLY_CAP) in r.json()["detail"]
    # The cap is the app's own: another app of the same person is not held to it.
    other = await _app(db, world["vera"]["user"]["id"], "Garden")
    await _allow(world, other)
    r = await world["c"].post(_notify_url(other), headers=_app_token(other["id"]), json={"title": "Water"})
    assert r.status_code == 201


async def test_its_status_says_whether_it_may_without_sending(world, apps):  # noqa: F811
    shape = apps["shape"]
    r = await world["c"].get(_notify_url(shape), headers=_app_token(shape["id"]))
    assert r.json() == {"allowed": False, "remaining_this_hour": app_notify.HOURLY_CAP, "hourly_cap": app_notify.HOURLY_CAP}
    await _allow(world, shape)
    await world["c"].post(_notify_url(shape), headers=_app_token(shape["id"]), json={"title": "x"})
    r = await world["c"].get(_notify_url(shape), headers=_app_token(shape["id"]))
    assert r.json()["allowed"] is True and r.json()["remaining_this_hour"] == app_notify.HOURLY_CAP - 1
    assert len(apps["hers"].got) == 1


# --------------------------------------------------------------- who may


async def test_only_that_apps_token_or_its_person(world, apps):  # noqa: F811
    shape, vault = apps["shape"], apps["vault"]
    await _allow(world, shape)
    await _allow(world, vault, who="archer")
    # Another app's token opens nothing of this one's.
    r = await world["c"].post(_notify_url(shape), headers=_app_token(vault["id"]), json={"title": "x"})
    assert r.status_code == 401
    r = await world["c"].post(_notify_url(shape), json={"title": "x"})
    assert r.status_code == 401
    # Another person's account cannot reach it either.
    r = await world["c"].post(_notify_url(shape), headers=_as(world["archer"]["token"]), json={"title": "x"})
    assert r.status_code == 404
    # Its person's own page may (the app open in Octopus, with their bearer).
    r = await world["c"].post(_notify_url(shape), headers=_as(world["vera"]["token"]), json={"title": "From the page"})
    assert r.status_code == 201
    assert apps["his"].got == [] and len(apps["hers"].got) == 1


async def test_the_grant_is_the_persons_alone(world, apps):  # noqa: F811
    """An Agent acting for its person (`octox api`) may do nearly all they
    can — but letting an app ring their devices is their consent."""
    shape = apps["shape"]
    agent_bearer = mint(world["vera"]["session"].id, None, world["vera"]["user"]["id"])
    r = await world["c"].put(
        f"/api/applications/{shape['id']}/notifications", headers=_as(agent_bearer), json={"allowed": True}
    )
    assert r.status_code == 403, r.text
    assert "notify them" in r.json()["detail"]
    assert (await world["db"].get_application(shape["id"], user_id=None))["allow_notifications"] is False
    # Another person cannot grant it for them.
    r = await _allow(world, shape, who="archer")
    assert r.status_code == 404


async def test_the_grant_is_told_to_every_tab(world, apps):  # noqa: F811
    seen: list[dict] = []

    async def listen(m: dict) -> None:
        seen.append(m)

    session_manager.on_broadcast("test-app-notify", listen)
    try:
        await _allow(world, apps["shape"])
    finally:
        session_manager.remove_broadcast("test-app-notify")
    frame = next(m for m in seen if m["type"] == "application_updated")
    assert frame["application"]["allow_notifications"] is True


# --------------------------------------------------------------- the address


def test_a_backend_is_given_the_address():
    env = script_env("abc123def456", "/tmp/apps/x", port=9000)
    assert env["OCTOPUS_NOTIFY_API"].endswith("/apps/abc123def456/octopus/notify")
    assert env["OCTOPUS_NOTIFY_API"].startswith(env["OCTOPUS_AGENT_API"].rsplit("/apps/", 1)[0])


def test_its_build_guide_says_how_and_when():
    from server.applications import ApplicationManager

    guide = ApplicationManager.compose_build_prompt(name="Shape", description="weight", app_dir="/tmp/x")
    assert "$OCTOPUS_NOTIFY_API" in guide and "Notifications page" in guide and "403" in guide
