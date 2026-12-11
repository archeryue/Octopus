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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config import settings
from ..crypto import master_key

FILE_SECONDS = 24 * 3600

DROP_PATH = "/channels/drop"
FILE_PATH = "/channels/file"


def _public(connection: Mapping[str, Any], path: str) -> str:
    """A link is often made with no request to read an address from, so it
    starts where the connection was made (public_url.py)."""
    return f"{(settings.public_base_url or connection['origin']).rstrip('/')}{path}"


def session_link(connection: Mapping[str, Any], session_id: str) -> str:
    return _public(connection, f"/?session={session_id}")


def drop_link(connection: Mapping[str, Any], token: str) -> str:
    return _public(connection, f"{DROP_PATH}?token={token}")


@dataclass(frozen=True)
class FileGrant:
    artifact_id: str
    connection_id: str


def _sign(payload: str) -> str:
    key = master_key().encode()
    return hmac.new(key, f"channel-file:{payload}".encode(), hashlib.sha256).hexdigest()


def file_link(connection: Mapping[str, Any], artifact_id: str) -> str:
    payload = f"{artifact_id}.{connection['id']}.{int(time.time()) + FILE_SECONDS}"
    return _public(connection, f"{FILE_PATH}?token={payload}.{_sign(payload)}")


def file_grant(token: str) -> FileGrant | None:
    payload, _, signature = token.rpartition(".")
    if not hmac.compare_digest(signature.encode(), _sign(payload).encode()):
        return None
    artifact_id, connection_id, until = payload.split(".")
    return FileGrant(artifact_id, connection_id) if int(until) > time.time() else None
