"""Web Push: a notification on the person's devices when an Agent asks them
something (docs/plans/browser-notifications.md).

The person is rarely looking at the conversation when an Agent stops to ask:
they are in another tab, another app, or the phone is in their pocket. A page
cannot reach them there — on iOS a home-screen app's JavaScript is suspended
the moment it is not in front — so the notification is a *push*: Octopus sends
it to the browser vendor's push service, which wakes the device's service
worker (`web/public/sw.js`), which shows it.

Three standards, implemented here on `cryptography` alone (no new dependency):

* **VAPID** (RFC 8292): Octopus identifies itself to the push service with an
  ES256 JWT signed by an install-wide key pair. The public half is what a
  browser subscribes with; the private half is stored encrypted under the
  master key, made once, kept for good (a new key would orphan every
  subscription).
* **Message encryption** (RFC 8291 over RFC 8188 `aes128gcm`): the payload is
  encrypted to the subscription's own keys, so the push service carries it
  without being able to read it.
* **The push itself** (RFC 8030): one POST to the subscription's endpoint.

A subscription is an endpoint on a push service. Only the push services
browsers actually use are reachable (`PUSH_HOSTS`): an endpoint is supplied by
the browser, but it arrives in a request, and Octopus must not be made to POST
to an address of the requester's choosing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import struct
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

# The push services of the browsers in use, by host suffix: Chrome, Edge and
# every Chromium (FCM), Firefox (Mozilla autopush), Safari on macOS and iOS
# (Apple), and Edge's own on Windows (WNS).
PUSH_HOSTS: tuple[str, ...] = (
    "fcm.googleapis.com",
    "android.googleapis.com",
    "push.services.mozilla.com",
    "push.apple.com",
    "notify.windows.com",
)

RECORD_SIZE = 4096
TTL_SECONDS = 24 * 3600
TIMEOUT_SECONDS = 10.0


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class InvalidSubscription(ValueError):
    """A subscription Octopus will not push to, and why."""


@dataclass(frozen=True)
class Subscription:
    endpoint: str
    p256dh: str  # the browser's public key, base64url, uncompressed P-256
    auth: str  # its 16-byte authentication secret, base64url

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Subscription:
        """A browser's `PushSubscription.toJSON()`, checked."""
        endpoint = str(raw.get("endpoint") or "")
        keys = raw.get("keys") or {}
        sub = cls(endpoint=endpoint, p256dh=str(keys.get("p256dh") or ""), auth=str(keys.get("auth") or ""))
        sub.check()
        return sub

    def check(self) -> None:
        parts = urlsplit(self.endpoint)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not host:
            raise InvalidSubscription("A push endpoint is an https address.")
        if not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
            raise InvalidSubscription(f"{host} is not a browser's push service.")
        try:
            key = b64url_decode(self.p256dh)
            secret = b64url_decode(self.auth)
        except ValueError as e:
            raise InvalidSubscription("The subscription's keys are not base64url.") from e
        if len(key) != 65 or key[0] != 4:
            raise InvalidSubscription("The subscription's key is not an uncompressed P-256 point.")
        if len(secret) < 16:
            raise InvalidSubscription("The subscription's authentication secret is too short.")

    def to_config(self) -> dict[str, Any]:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


# ---------------------------------------------------------------- VAPID keys


@dataclass(frozen=True)
class VapidKeys:
    private: ec.EllipticCurvePrivateKey

    @classmethod
    def generate(cls) -> VapidKeys:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_pem(cls, pem: str) -> VapidKeys:
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError("The VAPID key is not an EC key.")
        return cls(key)

    def to_pem(self) -> str:
        return self.private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")

    @property
    def public_key(self) -> str:
        """The application server key a browser subscribes with (base64url)."""
        raw = self.private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return b64url(raw)

    def authorization(self, endpoint: str, subject: str, now: float | None = None) -> str:
        """`Authorization: vapid t=<jwt>, k=<key>` for a push to `endpoint`
        (RFC 8292 §3)."""
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int((now if now is not None else time.time()) + 12 * 3600),
            "sub": subject,
        }
        header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        body = b64url(json.dumps(claims, separators=(",", ":")).encode())
        signing_input = f"{header}.{body}".encode("ascii")
        der = self.private.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        signature = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={header}.{body}.{signature}, k={self.public_key}"


# ---------------------------------------------------------------- encryption


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt(
    plaintext: bytes,
    subscription: Subscription,
    *,
    salt: bytes | None = None,
    server_key: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """The `aes128gcm` body of a push carrying `plaintext` to `subscription`
    (RFC 8291 §3.4, one record). `salt` and `server_key` are fixed only by the
    RFC's own test vector; otherwise each message has fresh ones."""
    salt = salt if salt is not None else os.urandom(16)
    server_key = server_key if server_key is not None else ec.generate_private_key(ec.SECP256R1())
    ua_public = b64url_decode(subscription.p256dh)
    auth_secret = b64url_decode(subscription.auth)
    as_public = server_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = server_key.exchange(ec.ECDH(), ua_key)

    # RFC 8291 §3.4: combine the ECDH secret with the authentication secret…
    prk_key = _hmac(auth_secret, ecdh_secret)
    key_info = b"WebPush: info\x00" + ua_public + as_public
    ikm = _hmac(prk_key, key_info + b"\x01")
    # …then RFC 8188's key and nonce derivation under a fresh salt.
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]

    if len(plaintext) + 1 + 16 > RECORD_SIZE:
        raise ValueError("A push message must fit in one record.")
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!I", RECORD_SIZE) + bytes([len(as_public)]) + as_public
    return header + ciphertext


# ---------------------------------------------------------------- the push


@dataclass(frozen=True)
class PushResult:
    status: int

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def gone(self) -> bool:
        """The subscription no longer exists (unsubscribed, expired, the
        site's permission revoked): it is dropped rather than tried again."""
        return self.status in (404, 410)


async def send(
    subscription: Subscription,
    payload: dict[str, Any],
    keys: VapidKeys,
    *,
    subject: str,
    topic: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> PushResult:
    """Push `payload` (JSON) to one subscription. `topic` collapses pushes
    not yet delivered: a later one with the same topic replaces it."""
    subscription.check()
    body = encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8"), subscription)
    headers = {
        "Authorization": keys.authorization(subscription.endpoint, subject),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_SECONDS),
        "Urgency": "high",
    }
    if topic:
        # RFC 8030 §5.4: at most 32 base64url characters.
        headers["Topic"] = b64url(hashlib.sha256(topic.encode()).digest())[:32]
    own = client is None
    http = client or httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        resp = await http.post(subscription.endpoint, content=body, headers=headers)
    finally:
        if own:
            await http.aclose()
    if resp.status_code >= 400 and resp.status_code not in (404, 410):
        logger.warning("Web push to %s answered %s: %s", urlsplit(subscription.endpoint).hostname, resp.status_code, resp.text[:200])
    return PushResult(resp.status_code)
