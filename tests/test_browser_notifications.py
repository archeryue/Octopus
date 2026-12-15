"""A notification on the person's devices when an Agent asks them
(docs/plans/browser-notifications.md, `server/webpush.py`).

Archer, 2026-12-14: when an Agent asks, "很大概率我切到别的地方去做别的事儿了".
The push is held to the standards byte for byte — RFC 8291's own test vector,
a VAPID token a push service can verify — and to who it reaches: the asking
session's person, on the devices they turned on, and nobody for a delegate's,
a Channel's or an app's question.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from httpx import ASGITransport, AsyncClient

from server import webpush
from server.database import Database
from server.notifiers import NotifierEvent, notifier_manager
from server.notifiers.manager import NotifierManager
from server.webpush import Subscription, VapidKeys, b64url, b64url_decode, encrypt

# ---------------------------------------------------------------- the standards

# RFC 8291 Appendix A / §5.
RFC_UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
RFC_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
RFC_AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
RFC_SALT = "DGv6ra1nlYgDCS1FRnbzlw"
RFC_BODY = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
    "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
    "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
)


def _sub(endpoint: str = "https://fcm.googleapis.com/fcm/send/abc", p256dh: str = RFC_UA_PUBLIC) -> Subscription:
    return Subscription.parse({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": RFC_AUTH}})


def test_the_message_is_encrypted_exactly_as_rfc_8291_says():
    server_key = ec.derive_private_key(int.from_bytes(b64url_decode(RFC_AS_PRIVATE), "big"), ec.SECP256R1())
    body = encrypt(
        b"When I grow up, I want to be a watermelon",
        _sub(),
        salt=b64url_decode(RFC_SALT),
        server_key=server_key,
    )
    assert b64url(body) == RFC_BODY
    # And each real message has its own salt and key.
    assert encrypt(b"x", _sub()) != encrypt(b"x", _sub())


def test_octopus_identifies_itself_with_a_token_a_push_service_can_verify():
    keys = VapidKeys.generate()
    header = keys.authorization("https://fcm.googleapis.com/fcm/send/abc", "https://octo.example", now=1_000)
    assert header.startswith("vapid t=") and header.endswith(f", k={keys.public_key}")
    token = header[len("vapid t="):].split(",")[0]
    head, claims, sig = token.split(".")
    assert json.loads(b64url_decode(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(b64url_decode(claims)) == {
        "aud": "https://fcm.googleapis.com",
        "exp": 1_000 + 12 * 3600,
        "sub": "https://octo.example",
    }
    raw = b64url_decode(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(keys.public_key))
    public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    # The key survives being stored.
    assert VapidKeys.from_pem(keys.to_pem()).public_key == keys.public_key


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/x",
        "https://updates.push.services.mozilla.com/wpush/v2/x",
        "https://web.push.apple.com/QGz",
        "https://wns2-by3p.notify.windows.com/w/?token=x",
    ],
)
def test_the_browsers_push_services_are_reachable(endpoint):
    _sub(endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/x",  # not https
        "https://127.0.0.1/hook",  # anywhere else is not a push service
        "https://evil.example/fcm.googleapis.com",
        "https://fcm.googleapis.com.evil.example/x",
    ],
)
def test_nothing_else_is(endpoint):
    with pytest.raises(webpush.InvalidSubscription):
        _sub(endpoint)


def test_a_subscription_needs_real_keys():
    with pytest.raises(webpush.InvalidSubscription):
        _sub(p256dh=b64url(b"\x04" + b"\x00" * 10))
    with pytest.raises(webpush.InvalidSubscription):
        Subscription.parse({"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": RFC_UA_PUBLIC, "auth": "c2hvcnQ"}})


# ---------------------------------------------------------------- whom it reaches


class _Device:
    """A push service for one browser, recording what it was sent, decrypted
    with the browser's own key as the device would."""

    def __init__(self, answer: int = 201) -> None:
        self.private = ec.generate_private_key(ec.SECP256R1())
        public = self.private.public_key().public_bytes(
            webpush.serialization.Encoding.X962, webpush.serialization.PublicFormat.UncompressedPoint
        )
        self.auth = b"0123456789abcdef"
        self.endpoint = f"https://fcm.googleapis.com/fcm/send/{id(self)}"
        self.subscription = {"endpoint": self.endpoint, "keys": {"p256dh": b64url(public), "auth": b64url(self.auth)}}
        self.answer = answer
        self.got: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []

    def receive(self, body: bytes, headers: dict[str, str]) -> int:
        self.headers.append(headers)
        self.got.append(json.loads(self._decrypt(body)))
        return self.answer

    def _decrypt(self, body: bytes) -> bytes:
        import hashlib
        import hmac

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt, idlen = body[:16], body[20]
        as_public = body[21 : 21 + idlen]
        ciphertext = body[21 + idlen :]
        ua_public = self.private.public_key().public_bytes(
            webpush.serialization.Encoding.X962, webpush.serialization.PublicFormat.UncompressedPoint
        )
        shared = self.private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
        h = lambda k, d: hmac.new(k, d, hashlib.sha256).digest()  # noqa: E731
        ikm = h(h(self.auth, shared), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
        prk = h(salt, ikm)
        cek = h(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
        nonce = h(prk, b"Content-Encoding: nonce\x00\x01")[:12]
        plain = AESGCM(cek).decrypt(nonce, ciphertext, None)
        assert plain.endswith(b"\x02")
        return plain[:-1]


@pytest.fixture
def devices(monkeypatch):
    """Every push goes to the `_Device` whose endpoint it names."""
    known: dict[str, _Device] = {}

    class _Resp:
        def __init__(self, status: int) -> None:
            self.status_code = status
            self.text = ""

    class _Client:
        def __init__(self, *a: Any, **k: Any) -> None: ...

        async def post(self, url: str, *, content: bytes, headers: dict[str, str]) -> _Resp:
            return _Resp(known[url].receive(content, headers))

        async def aclose(self) -> None: ...

    monkeypatch.setattr(webpush.httpx, "AsyncClient", _Client)

    def make(answer: int = 201) -> _Device:
        d = _Device(answer)
        known[d.endpoint] = d
        return d

    return make


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


async def _subscribed(db: Database, mgr: NotifierManager, device: _Device, user_id: str | None) -> None:
    await db.save_notifier(
        notifier_id=f"n{id(device)}",
        type="browser_push",
        label="Phone",
        config={**device.subscription, "origin": "https://octo.example"},
        created_at=datetime.now(UTC).isoformat(),
        user_id=user_id,
    )
    await mgr.load()


@pytest.mark.asyncio
async def test_the_install_keeps_one_key_for_good(db):
    first = NotifierManager()
    first.set_db(db)
    second = NotifierManager()
    second.set_db(db)
    assert (await first.vapid_keys()).public_key == (await second.vapid_keys()).public_key
    stored = (await (await db.conn.execute("SELECT private_key FROM web_push_keys")).fetchone())[0]
    assert "PRIVATE KEY" not in stored  # encrypted at rest


@pytest.mark.asyncio
async def test_a_question_reaches_its_persons_devices_and_no_one_elses(db, devices):
    mgr = NotifierManager()
    mgr.set_db(db)
    mine, theirs = devices(), devices()
    await _subscribed(db, mgr, mine, "u-1")
    await _subscribed(db, mgr, theirs, "u-2")
    await mgr.fire(
        NotifierEvent(
            type="question_pending",
            title="Octo is asking you",
            message="Deploy to production?",
            session_id="s1",
            extra={"question_id": "q1"},
        ),
        "u-1",
    )
    assert mine.got == [
        {
            "type": "question_pending",
            "title": "Octo is asking you",
            "body": "Deploy to production?",
            "session_id": "s1",
            "question_id": "q1",
            "tag": "q:q1",
            "quiet": False,
        }
    ]
    assert theirs.got == []
    head = mine.headers[0]
    assert head["Content-Encoding"] == "aes128gcm" and head["Urgency"] == "high"
    assert head["Authorization"].startswith("vapid t=") and len(head["Topic"]) <= 32
    # A session going idle is a webhook's business, not a device's.
    await mgr.fire(NotifierEvent(type="session_idle", title="t", message="m"), "u-1")
    assert len(mine.got) == 1


@pytest.mark.asyncio
async def test_a_device_whose_subscription_is_gone_is_dropped(db, devices):
    mgr = NotifierManager()
    mgr.set_db(db)
    gone = devices(answer=410)
    await _subscribed(db, mgr, gone, None)
    await mgr.fire(NotifierEvent(type="question_pending", title="t", message="m", extra={"question_id": "q"}), None)
    assert await db.load_notifiers(None) == []
    assert mgr.list(None) == []


# ---------------------------------------------------------------- the trigger


@pytest.mark.asyncio
async def test_an_agent_asking_tells_the_devices_and_only_that(db, devices):
    from server.agent_manager import AgentManager
    from server.session_manager import SessionManager

    sm = SessionManager()
    await sm.initialize(db)
    mgr = NotifierManager()
    mgr.set_db(db)
    sm.set_notifier_manager(mgr)
    phone = devices()
    await _subscribed(db, mgr, phone, None)
    agent = await AgentManager(db).create_agent(name="Weber", user_id=None)

    session = await sm.create_session(agent_id=agent["id"], name="vault", working_dir="/tmp")
    qid = await sm.create_pending_question(
        session.id, [{"question": "File it under Projects?", "options": []}, {"question": "And tag it?"}], answer_as_turn=False
    )
    await _drain(sm)
    assert phone.got[-1]["title"] == "Weber is asking you"
    assert phone.got[-1]["body"] == "File it under Projects? (+1 more)"
    assert phone.got[-1]["session_id"] == session.id and phone.got[-1]["question_id"] == qid

    # Answered or withdrawn, nothing more is pushed: every push must show a
    # notification, so the page closes this one (`closeQuestionNotifications`).
    await sm.answer_question(session.id, qid, [{"answer": "yes"}], by_person=True)
    qid2 = await sm.create_pending_question(session.id, [{"question": "Now?"}])
    await _drain(sm)
    await sm._withdraw_questions(sm.sessions[session.id], "The turn ended.")
    await _drain(sm)
    assert [(g["type"], g["question_id"]) for g in phone.got] == [("question_pending", qid), ("question_pending", qid2)]

    # A delegate's question goes to the Agent that asked it, a Channel's to the
    # outside app, a running app's to the app: none to the person's devices.
    for origin in ("delegation", "channel", "app"):
        other = await sm.create_session(agent_id=agent["id"], name=origin, working_dir="/tmp")
        other.origin = origin
        before = len(phone.got)
        await sm.create_pending_question(other.id, [{"question": "?"}])
        await _drain(sm)
        assert len(phone.got) == before, origin
    sm.sessions.clear()


async def _drain(sm: Any) -> None:
    import asyncio

    while sm._notify_tasks:
        await asyncio.gather(*list(sm._notify_tasks))


# ---------------------------------------------------------------- the routes


@pytest.fixture
async def client(db, monkeypatch):
    from server.main import app
    from server.routers import notifiers as notifiers_router

    notifiers_router.set_db(db)
    notifier_manager.set_db(db)
    monkeypatch.setattr(notifier_manager, "_vapid", None)
    await notifier_manager.load()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://octo.example") as c:
        yield c
    notifier_manager._notifiers = {}
    notifier_manager._owner = {}


H = {"Authorization": "Bearer changeme"}


@pytest.mark.asyncio
async def test_a_browser_turns_notifications_on_and_off(client, db, devices):
    key = (await client.get("/api/notifiers/push/key", headers=H)).json()["public_key"]
    assert len(b64url_decode(key)) == 65
    assert (await client.get("/api/notifiers/push/key", headers=H)).json()["public_key"] == key

    phone = devices()
    resp = await client.post("/api/notifiers/push", json={"subscription": phone.subscription, "label": "iPhone"}, headers=H)
    assert resp.status_code == 201, resp.text
    info = resp.json()
    assert info["type"] == "browser_push" and info["config"]["origin"] == "https://octo.example"
    # Subscribing again is the same device, not a second one.
    again = await client.post("/api/notifiers/push", json={"subscription": phone.subscription, "label": "iPhone 16"}, headers=H)
    assert again.json()["id"] == info["id"]
    rows = await db.load_notifiers(None)
    assert [(r["type"], r["label"]) for r in rows] == [("browser_push", "iPhone 16")]

    await notifier_manager.fire(NotifierEvent(type="question_pending", title="t", message="m", extra={"question_id": "q"}), None)
    assert len(phone.got) == 1

    off = await client.post("/api/notifiers/push/unsubscribe", json={"endpoint": phone.endpoint}, headers=H)
    assert off.status_code == 204
    assert await db.load_notifiers(None) == []


@pytest.mark.asyncio
async def test_only_a_browsers_push_service_and_only_from_that_browser(client):
    bad = {"endpoint": "https://169.254.169.254/latest", "keys": {"p256dh": RFC_UA_PUBLIC, "auth": RFC_AUTH}}
    resp = await client.post("/api/notifiers/push", json={"subscription": bad}, headers=H)
    assert resp.status_code == 422 and "push service" in resp.text
    generic = await client.post(
        "/api/notifiers", json={"type": "browser_push", "label": "x", "config": {"endpoint": "https://fcm.googleapis.com/x"}}, headers=H
    )
    assert generic.status_code == 422


def test_b64url_round_trip():
    for n in range(0, 40):
        raw = bytes(range(n))
        assert b64url_decode(b64url(raw)) == raw
        assert "=" not in b64url(raw)
    assert base64.urlsafe_b64decode(b64url(b"ab") + "==") == b"ab"
