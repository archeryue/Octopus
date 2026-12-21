"""Sign-ins that last (docs/plans/durable-sign-ins.md).

Pinned here:
- A Claude sign-in asks for the year-long token `claude setup-token` makes, and
  is stored as long-lived. It is used until it expires, flagged then, and never
  refreshed.
- A refreshable credential is refreshed once even when turns ask together, and
  a refresh that lost a race to another rotation uses that one.
- A turn whose named sign-in cannot be used says which and stops before
  anything is started, instead of running on the CLI's own sign-in.
- The person is told on their devices, once, the moment an engine's sign-in or
  a Connector flips to needing them, and two weeks before a year-long one ends.
- A tap opens the page it is renewed on.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from server import oauth_providers as op
from server.config import settings
from server.crypto import encrypt
from server.harness import get_harness
from server.notifiers import NotifierEvent
from server.notifiers.browser_push import BrowserPushNotifier
from server.oauth_providers import OAuthTokenSet
from server.reconnect_notice import RECONNECT_NEEDED, target
from tests.test_session_manager import _new, manager  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


class _Told:
    """A notifier manager that records what it was asked to tell."""

    def __init__(self, devices: int = 1) -> None:
        self.events: list[tuple[NotifierEvent, str | None]] = []
        self.devices = devices

    async def fire(self, event, user_id):
        self.events.append((event, user_id))
        return self.devices


async def _credential(manager, cid: str, bundle: dict, *, long_lived: bool = False, label: str = "Main"):  # noqa: F811
    await manager.db.save_credential(
        credential_id=cid,
        backend="claude-code",
        label=label,
        auth_type="oauth",
        secret_encrypted=encrypt(json.dumps(bundle), settings.auth_token),
        created_at=datetime.now(UTC).isoformat(),
        user_id=None,
    )
    ends = datetime.fromtimestamp(bundle["expires_at_epoch"], tz=UTC).isoformat()
    await manager.db.update_credential(cid, token_expires_at=ends, long_lived=long_lived)


def _bundle(access: str, refresh: str | None, ttl: float) -> dict:
    return {"access_token": access, "refresh_token": refresh, "expires_at_epoch": time.time() + ttl,
            "scopes": ["user:inference"], "token_type": "Bearer"}


# --------------------------------------------------------------- the year-long token


async def test_a_claude_sign_in_asks_for_the_year_long_token():
    provider = op.get_provider("claude-code")
    assert provider.mints_api_key is False
    assert provider.SCOPES == ["user:inference"]
    assert provider.LONG_LIVED_SECONDS == 31536000
    url = provider.build_authorize_url(code_challenge="c", state="s")
    assert "scope=user%3Ainference" in url
    ts = provider._parse_token_response({"access_token": "a", "expires_in": 31536000})
    assert ts.long_lived and ts.refresh_token is None
    assert time.time() + 31536000 - 60 < ts.expires_at_epoch


async def test_a_long_lived_token_is_used_to_its_end_and_never_refreshed(manager, monkeypatch):  # noqa: F811
    told = _Told()
    manager.set_notifier_manager(told)
    refreshed: list[str] = []

    async def refresh(token):
        refreshed.append(token)
        raise AssertionError("a long-lived token is never refreshed")

    monkeypatch.setattr(op.get_provider("claude-code"), "refresh_access_token", refresh)
    # Two minutes left: inside the refresh leeway, still usable.
    await _credential(manager, "c-year", _bundle("oat-year", None, 120), long_lived=True)
    session = await _new(manager, "S", credential_id="c-year")
    cred, problem = await manager.resolve_session_credential_or_problem(session, None, get_harness("claude-code"))
    assert cred is not None and cred.secret == "oat-year" and problem is None
    assert refreshed == [] and told.events == []

    # Its end reached: flagged, the person told once, and a turn told why.
    await _credential(manager, "c-ended", _bundle("oat-old", None, -5), long_lived=True, label="Year")
    ended = await _new(manager, "E", credential_id="c-ended")
    cred, problem = await manager.resolve_session_credential_or_problem(ended, None, get_harness("claude-code"))
    assert cred is None and "year-long sign-in has ended" in problem and "Engines page" in problem
    row = await manager.db.get_credential("c-ended", None)
    assert row["needs_reconnect"] and row["last_refresh_error_code"] == "token_expired"
    assert [(e.type, e.extra["url"]) for e, _ in told.events] == [(RECONNECT_NEEDED, "/?view=engines")]
    await manager.resolve_session_credential_or_problem(ended, None, get_harness("claude-code"))
    assert len(told.events) == 1


# --------------------------------------------------------------- refreshing safely


async def test_turns_refreshing_together_refresh_once(manager, monkeypatch):  # noqa: F811
    calls: list[str] = []

    async def refresh(token):
        calls.append(token)
        await asyncio.sleep(0.05)
        if token != "ort-1":
            raise RuntimeError("refresh endpoint returned 400: invalid_grant — refresh token invalidated")
        return OAuthTokenSet(access_token="oat-2", refresh_token="ort-2", expires_at_epoch=time.time() + 3600)

    monkeypatch.setattr(op.get_provider("claude-code"), "refresh_access_token", refresh)
    await _credential(manager, "c-rot", _bundle("oat-1", "ort-1", -10))
    a = await _new(manager, "A", credential_id="c-rot")
    b = await _new(manager, "B", credential_id="c-rot")
    h = get_harness("claude-code")
    (ca, pa), (cb, pb) = await asyncio.gather(
        manager.resolve_session_credential_or_problem(a, None, h),
        manager.resolve_session_credential_or_problem(b, None, h),
    )
    assert calls == ["ort-1"], "the second turn used the first one's refresh"
    assert ca.secret == cb.secret == "oat-2" and pa is pb is None
    assert (await manager.db.get_credential("c-rot", None))["needs_reconnect"] is False


async def test_a_refresh_that_lost_a_race_uses_the_winner(manager, monkeypatch):  # noqa: F811
    async def refresh(token):
        # Meanwhile another process rotated it and stored the result.
        await manager.db.update_credential(
            "c-race",
            secret_encrypted=encrypt(json.dumps(_bundle("oat-won", "ort-won", 3600)), settings.auth_token),
        )
        raise RuntimeError("refresh endpoint returned 400: invalid_grant — refresh token invalidated")

    monkeypatch.setattr(op.get_provider("claude-code"), "refresh_access_token", refresh)
    await _credential(manager, "c-race", _bundle("oat-old", "ort-old", -10))
    s = await _new(manager, "R", credential_id="c-race")
    cred, problem = await manager.resolve_session_credential_or_problem(s, None, get_harness("claude-code"))
    assert cred.secret == "oat-won" and problem is None
    assert (await manager.db.get_credential("c-race", None))["needs_reconnect"] is False


async def test_a_refresh_that_really_failed_flags_it_and_tells_once(manager, monkeypatch):  # noqa: F811
    told = _Told()
    manager.set_notifier_manager(told)

    async def refresh(token):
        raise RuntimeError("refresh endpoint returned 400: refresh token expired")

    monkeypatch.setattr(op.get_provider("claude-code"), "refresh_access_token", refresh)
    await _credential(manager, "c-dead", _bundle("oat", "ort", -10), label="Old")
    s = await _new(manager, "D", credential_id="c-dead")
    cred, problem = await manager.resolve_session_credential_or_problem(s, None, get_harness("claude-code"))
    assert cred is None and "“Old”" in problem and "end of its life" in problem
    event, _ = told.events[0]
    assert event.title == "Reconnect your Claude Code sign-in" and "Old" in event.message
    assert len(told.events) == 1


# --------------------------------------------------------------- a turn says which


@pytest.mark.parametrize("case", ["missing", "needs_reconnect", "other_engine"])
async def test_a_turn_on_an_unusable_sign_in_says_which_and_starts_nothing(manager, monkeypatch, case):  # noqa: F811
    if case == "missing":
        s = await _new(manager, "M", credential_id="gone")
        expect = "was removed"
    elif case == "needs_reconnect":
        await _credential(manager, "c-flag", _bundle("oat", "ort", 3600), label="Flagged")
        await manager.db.update_credential("c-flag", needs_reconnect=True, last_refresh_error_code="invalid_credentials")
        s = await _new(manager, "N", credential_id="c-flag")
        expect = "“Flagged” needs signing in again: the engine rejected it"
    else:
        await manager.db.save_credential(
            credential_id="c-codex", backend="codex", label="GPT", auth_type="oauth",
            secret_encrypted=encrypt("x", settings.auth_token), created_at="t", user_id=None,
        )
        s = await _new(manager, "O", credential_id="c-codex")
        expect = "for another engine"

    async def no_spawn(*a, **k):
        raise AssertionError("nothing is started on an unusable sign-in")

    monkeypatch.setattr(manager, "_acquire_backend", no_spawn)
    frames = [f async for f in manager._run_backend(s, "hi")]
    assert len(frames) == 1
    assert frames[0]["type"] == "error" and frames[0]["code"] == "auth_expired"
    assert expect in frames[0]["message"] and frames[0]["message"].endswith("Then resend your message.")
    rows = await manager.db.load_messages(s.id)
    assert rows[-1]["type"] == "error" and expect in rows[-1]["content"]


async def test_no_named_sign_in_is_no_problem(manager):  # noqa: F811
    s = await _new(manager, "Plain")
    assert await manager.resolve_session_credential_or_problem(s, None, get_harness("claude-code")) == (None, None)


# --------------------------------------------------------------- told ahead of time


async def test_two_weeks_before_a_year_long_sign_in_ends_its_person_is_told_once(manager):  # noqa: F811
    told = _Told()
    manager.set_notifier_manager(told)
    now = datetime.now(UTC)
    await _credential(manager, "c-soon", _bundle("a", None, 10 * 86400), long_lived=True, label="Max")
    await _credential(manager, "c-later", _bundle("b", None, 200 * 86400), long_lived=True)
    await _credential(manager, "c-refresh", _bundle("c", "r", 3600))  # refreshes itself: never told
    assert await manager.tell_expiring_sign_ins(now) == 1
    event, _ = told.events[0]
    assert event.type == RECONNECT_NEEDED and event.title.startswith("Your Claude Code sign-in ends in")
    assert "“Max”" in event.message and event.extra["url"] == "/?view=engines"
    assert await manager.tell_expiring_sign_ins(now + timedelta(hours=24)) == 0
    # Renewed (re-authorized: the notice cleared), it is told again near its next end.
    await manager.db.update_credential("c-soon", expiry_notice_at=None)
    assert await manager.tell_expiring_sign_ins(now) == 1


# --------------------------------------------------------------- what a device gets


async def test_the_push_names_the_page_a_tap_opens():
    sent: list[dict] = []

    async def keys():
        from server import webpush

        return webpush.VapidKeys.generate()

    async def gone(_):
        return None

    device = BrowserPushNotifier(id="d", label="Phone", config={}, keys=keys, on_gone=gone)
    assert device.accepts(RECONNECT_NEEDED)

    import server.notifiers.browser_push as bp

    async def fake_send(subscription, payload, keys, *, subject, topic):
        sent.append({**payload, "_topic": topic})

        class R:
            gone = False

        return R()

    orig_parse, orig_send = bp.webpush.Subscription.parse, bp.webpush.send
    bp.webpush.Subscription.parse = staticmethod(lambda cfg: object())  # type: ignore[method-assign]
    bp.webpush.send = fake_send  # type: ignore[assignment]
    try:
        await device.send(NotifierEvent(
            type=RECONNECT_NEEDED, title="Reconnect Gmail", message="m",
            extra={"url": target("connector"), "key": "connector:g1"},
        ))
    finally:
        bp.webpush.Subscription.parse = orig_parse  # type: ignore[method-assign]
        bp.webpush.send = orig_send  # type: ignore[assignment]
    assert sent[0]["url"] == "/?view=connectors" and sent[0]["tag"] == "r:connector:g1"
    assert sent[0]["_topic"] == "r:connector:g1"


async def test_a_connector_that_flips_tells_its_person_once(monkeypatch):
    from server.connector_manager import ConnectorManager
    from server.database import Database
    from server.notifiers import manager as notifier_module

    told = _Told()
    monkeypatch.setattr(notifier_module, "notifier_manager", told)
    import server.notifiers as notifiers_pkg

    monkeypatch.setattr(notifiers_pkg, "notifier_manager", told)
    db = Database(":memory:")
    await db.initialize()
    try:
        await db.save_connector_installation(
            installation_id="g1", kind="gmail", label="me@gmail.com", auth_type="oauth",
            secret_encrypted="x", external_account_id="me", scopes="s", created_at="t", user_id=None,
        )
        mgr = ConnectorManager(db)
        await mgr.mark_needs_reconnect("g1", "invalid_grant", user_id=None)
        await mgr.mark_needs_reconnect("g1", "invalid_grant", user_id=None)
        assert len(told.events) == 1
        event, _ = told.events[0]
        assert event.title == "Reconnect Gmail" and "me@gmail.com" in event.message
        assert event.extra["url"] == "/?view=connectors"
    finally:
        await db.close()
