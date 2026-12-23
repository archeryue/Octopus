"""A person's time zone, and whose clock a schedule runs on
(docs/plans/schedule-tool.md §10).

The first schedule an agent set through `octox` without `--tz` was recorded in
`Etc/UTC` — the server's zone inside its container — and would have fired eight
hours off. What has to hold: the browser's report is kept per person (and per
install before accounts, adopted by the first account); an unnamed zone on
create, or on giving an interval schedule a clock time, is the person's; a
named one wins; and with no report the server's own zone is still the answer.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from server.api_v1 import PREFIX
from server.database import Database
from server.routers import preferences as preferences_router
from tests.test_api_v1 import _as, world  # noqa: F401  (fixture)


@pytest.fixture
def prefs(world):  # noqa: F811
    preferences_router.set_db(world["db"])
    yield world
    preferences_router.set_db(None)  # type: ignore[arg-type]


# --------------------------------------------------------------- storage


async def test_each_person_has_one_zone_and_the_install_its_own(tmp_path):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    try:
        assert await db.get_timezone("u1") is None
        await db.set_timezone("u1", "America/Los_Angeles")
        await db.set_timezone("u1", "Asia/Shanghai")
        await db.set_timezone("u2", "Europe/Berlin")
        await db.set_timezone(None, "Asia/Tokyo")
        await db.set_timezone(None, "Asia/Seoul")
        assert await db.get_timezone("u1") == "Asia/Shanghai"
        assert await db.get_timezone("u2") == "Europe/Berlin"
        assert await db.get_timezone(None) == "Asia/Seoul"
        cur = await db.conn.execute("SELECT COUNT(*) FROM preferences")
        assert (await cur.fetchone())[0] == 3
    finally:
        await db.close()


async def test_two_reports_at_once_both_land(tmp_path):
    """A sign-in and the tab coming back to the front report together: as an
    UPDATE then an INSERT, both found no row and the second insert failed on
    `preferences_owner_unique` (seen in the e2e server's log, 2026-12-23)."""
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    try:
        for owner in ("u1", None):
            await asyncio.gather(
                *(db.set_timezone(owner, zone) for zone in ("Asia/Tokyo", "Asia/Seoul", "Asia/Shanghai"))
            )
            assert await db.get_timezone(owner) in {"Asia/Tokyo", "Asia/Seoul", "Asia/Shanghai"}
        cur = await db.conn.execute("SELECT COUNT(*) FROM preferences")
        assert (await cur.fetchone())[0] == 2
    finally:
        await db.close()


async def test_the_first_account_adopts_the_installs_zone(tmp_path):
    db = Database(str(tmp_path / "o.db"))
    await db.initialize()
    try:
        assert "preferences" in db.OWNED_TABLES
        await db.set_timezone(None, "America/Los_Angeles")
        moved = await db.adopt_orphan_rows("first")
        assert moved.get("preferences") == 1
        assert await db.get_timezone("first") == "America/Los_Angeles"
        assert await db.get_timezone(None) is None
    finally:
        await db.close()


# --------------------------------------------------------------- the route


async def test_the_browser_reports_a_zone_for_its_own_account(prefs):
    c, archer, vera = prefs["c"], prefs["archer"], prefs["vera"]
    assert (await c.get("/api/preferences", headers=_as(vera["token"]))).json() == {"timezone": None}
    r = await c.put("/api/preferences", headers=_as(vera["token"]), json={"timezone": "Asia/Shanghai"})
    assert r.status_code == 200 and r.json() == {"timezone": "Asia/Shanghai"}
    assert (await c.get("/api/preferences", headers=_as(vera["token"]))).json() == {"timezone": "Asia/Shanghai"}
    # Another account's is its own.
    assert (await c.get("/api/preferences", headers=_as(archer["token"]))).json() == {"timezone": None}
    assert await prefs["db"].get_timezone(archer["user"]["id"]) is None


@pytest.mark.parametrize("zone", ["", "  ", "Mars/Olympus", "PST8PDT-ish"])
async def test_a_zone_that_is_not_one_is_refused(prefs, zone):
    r = await prefs["c"].put(
        "/api/preferences", headers=_as(prefs["vera"]["token"]), json={"timezone": zone}
    )
    assert r.status_code == 422
    assert await prefs["db"].get_timezone(prefs["vera"]["user"]["id"]) is None


async def test_no_bearer_no_preferences(prefs):
    assert (await prefs["c"].get("/api/preferences")).status_code == 401
    assert (await prefs["c"].put("/api/preferences", json={"timezone": "UTC"})).status_code == 401


# --------------------------------------------------------------- the default


async def test_an_unnamed_zone_is_the_persons_not_the_servers(prefs, monkeypatch):
    """The incident: a container's zone is UTC."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    c, vera = prefs["c"], prefs["vera"]
    await prefs["db"].set_timezone(vera["user"]["id"], "America/Los_Angeles")
    r = await c.post(
        f"{PREFIX}/schedules", headers=_as(vera["session_token"]),
        json={"prompt": "plan", "cron": "0 9 * * *"},
    )
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["timezone"] == "America/Los_Angeles"
    # It fires at 09:00 on the person's clock, not 09:00 UTC.
    fires = datetime.fromisoformat(row["next_run_at"])
    assert fires.astimezone(ZoneInfo("America/Los_Angeles")).hour == 9


async def test_a_named_zone_wins(prefs):
    c, vera = prefs["c"], prefs["vera"]
    await prefs["db"].set_timezone(vera["user"]["id"], "America/Los_Angeles")
    r = await c.post(
        f"{PREFIX}/schedules", headers=_as(vera["session_token"]),
        json={"prompt": "p", "cron": "0 9 * * *", "timezone": "Asia/Shanghai"},
    )
    assert r.status_code == 201 and r.json()["timezone"] == "Asia/Shanghai"


async def test_with_no_report_the_servers_zone_is_still_the_answer(prefs, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    r = await prefs["c"].post(
        f"{PREFIX}/schedules", headers=_as(prefs["vera"]["session_token"]),
        json={"prompt": "p", "cron": "0 9 * * *"},
    )
    assert r.status_code == 201 and r.json()["timezone"] == "Asia/Tokyo"


async def test_one_persons_zone_is_not_anothers_default(prefs, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    await prefs["db"].set_timezone(prefs["archer"]["user"]["id"], "Asia/Shanghai")
    r = await prefs["c"].post(
        f"{PREFIX}/schedules", headers=_as(prefs["vera"]["session_token"]),
        json={"prompt": "p", "cron": "0 9 * * *"},
    )
    assert r.json()["timezone"] == "Etc/UTC"


@pytest.mark.parametrize("via", ["v1", "rest"])
async def test_an_interval_schedule_given_a_clock_time_takes_the_persons_zone(prefs, monkeypatch, via):
    monkeypatch.setenv("TZ", "Etc/UTC")
    c, vera = prefs["c"], prefs["vera"]
    await prefs["db"].set_timezone(vera["user"]["id"], "America/Los_Angeles")
    made = await c.post(
        f"{PREFIX}/schedules", headers=_as(vera["session_token"]),
        json={"prompt": "p", "interval_seconds": 600},
    )
    assert made.status_code == 201 and made.json()["timezone"] is None
    sid = made.json()["id"]
    if via == "v1":
        r = await c.patch(f"{PREFIX}/schedules/{sid}", headers=_as(vera["session_token"]), json={"cron": "0 8 * * *"})
    else:
        r = await c.patch(f"/api/schedules/{sid}", headers=_as(vera["token"]), json={"cron": "0 8 * * *"})
    assert r.status_code == 200, r.text
    assert r.json()["timezone"] == "America/Los_Angeles"
    # A cron schedule keeps its own zone when only its time changes.
    await prefs["db"].set_timezone(vera["user"]["id"], "Asia/Shanghai")
    again = await c.patch(f"{PREFIX}/schedules/{sid}", headers=_as(vera["session_token"]), json={"cron": "0 6 * * *"})
    assert again.json()["timezone"] == "America/Los_Angeles"
