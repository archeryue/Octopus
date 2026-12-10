"""Addresses that open one thing without signing in (channels.md §7): an app's
built-in browser is signed in to nothing.

A file's is signed rather than stored, and names the connection it was given
to, so Disconnect ends it. The secret travels as `?token=`, which the access log
leaves out (log_redaction.py).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass

from ..config import settings
from ..crypto import master_key

FILE_SECONDS = 24 * 3600

DROP_PATH = "/channels/drop"
FILE_PATH = "/channels/file"


def public(path: str) -> str:
    return f"{settings.resolved_public_base_url.rstrip('/')}{path}"


def session_link(session_id: str) -> str:
    return public(f"/?session={session_id}")


def drop_link(token: str) -> str:
    return public(f"{DROP_PATH}?token={token}")


@dataclass(frozen=True)
class FileGrant:
    artifact_id: str
    connection_id: str


def _sign(payload: str) -> str:
    key = master_key().encode()
    return hmac.new(key, f"channel-file:{payload}".encode(), hashlib.sha256).hexdigest()


def file_link(artifact_id: str, connection_id: str) -> str:
    payload = f"{artifact_id}.{connection_id}.{int(time.time()) + FILE_SECONDS}"
    return public(f"{FILE_PATH}?token={payload}.{_sign(payload)}")


def file_grant(token: str) -> FileGrant | None:
    payload, _, signature = token.rpartition(".")
    if not hmac.compare_digest(signature.encode(), _sign(payload).encode()):
        return None
    artifact_id, connection_id, until = payload.split(".")
    return FileGrant(artifact_id, connection_id) if int(until) > time.time() else None
