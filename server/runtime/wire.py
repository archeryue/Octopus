"""The runtime-2.0 wire protocol: what a `Runtime` looks like over HTTP
(runtime-providers.md §15).

Both ends import this module — `remote.RemoteRuntime`, the client the server
runs, and `remote_server`, the reference server that puts any `Runtime` on the
network — so the vocabulary is written once:

* **Errors** cross as `{"error": <kind>, "message": ..., "errno": ...}` and are
  raised again on the client as the same builtin class (`raise_for`), which
  is what the protocol promises a caller (§12): `FileNotFoundError` is
  `FileNotFoundError` whether the disk is here or across a network.
* **An execution's output** is one HTTP stream of frames: one byte of kind,
  an eight-byte sequence number, a four-byte length (big-endian), then the
  payload. The sequence number is what lets a client whose stream dropped
  reattach after the last frame it read. Data frames carry bytes
  of stdout or stderr; an EOF frame says a stream closed; the exit frame
  carries the return code as JSON. One stream rather than two keeps stdout and
  stderr in the order they were read, and lets TCP carry the backpressure: a
  caller that stops reading stops the child, as a full pipe always did.
"""

from __future__ import annotations

import errno as errno_mod
import json
import struct
from dataclasses import asdict
from typing import Any

from ..workspace import UserPaths, WorkspaceError
from .base import DirEntry, FileStat, HistoryRow, RuntimeOffline

PROTOCOL_VERSION = "runtime-2.0"

# Frame kinds on an execution's output stream.
STDOUT = 0x01
STDERR = 0x02
STDOUT_EOF = 0x11
STDERR_EOF = 0x12
EXIT = 0x20

_HEADER = struct.Struct(">BQI")
HEADER_SIZE = _HEADER.size

# The fields of `UserPaths`, in order — what `/v1/info` sends per tenant.
PATH_FIELDS = tuple(UserPaths.__dataclass_fields__)

# The placeholder `/v1/info` puts where an account id goes in a path template.
TENANT_PLACEHOLDER = "{tenant}"


def frame(kind: int, seq: int, payload: bytes = b"") -> bytes:
    return _HEADER.pack(kind, seq, len(payload)) + payload


def unpack_header(header: bytes) -> tuple[int, int, int]:
    """`(kind, seq, length)`."""
    kind, seq, length = _HEADER.unpack(header)
    return kind, seq, length


# ------------------------------------------------------------------ errors

# Every error a caller may meet, by the name that crosses the wire. Order
# matters for `kind_of`: a subclass before the class it specialises.
_ERRORS: dict[str, type[BaseException]] = {
    "FileNotFoundError": FileNotFoundError,
    "FileExistsError": FileExistsError,
    "IsADirectoryError": IsADirectoryError,
    "NotADirectoryError": NotADirectoryError,
    "PermissionError": PermissionError,
    "OSError": OSError,
    "ValueError": ValueError,
    "WorkspaceError": WorkspaceError,
}

STATUS = {
    "FileNotFoundError": 404,
    "FileExistsError": 409,
    "IsADirectoryError": 409,
    "NotADirectoryError": 409,
    "PermissionError": 403,
    "OSError": 500,
    "ValueError": 400,
    "WorkspaceError": 403,
    "RuntimeOffline": 503,
}


def error_body(exc: BaseException) -> dict[str, Any] | None:
    """The wire form of `exc`, or None if it is not one the protocol names (a
    bug in the provider — the server answers 500 and the client raises
    `RuntimeError`, not a builtin a caller might handle as expected)."""
    if isinstance(exc, RuntimeOffline):
        return {"error": "RuntimeOffline", "message": exc.reason}
    for kind, cls in _ERRORS.items():
        if isinstance(exc, cls):
            body: dict[str, Any] = {"error": kind, "message": str(exc)}
            if isinstance(exc, OSError):
                body["errno"] = exc.errno
                body["filename"] = exc.filename
                body["message"] = exc.strerror or str(exc)
            elif isinstance(exc, WorkspaceError):
                body["message"] = exc.message
            return body
    return None


def raise_for(body: Any, status: int) -> None:
    """Raise what an error response body names."""
    if not isinstance(body, dict) or "error" not in body:
        raise RuntimeError(f"runtime answered {status} without an error body: {body!r}")
    kind, message = str(body["error"]), str(body.get("message") or "")
    if kind == "RuntimeOffline":
        raise RuntimeOffline(message)
    cls = _ERRORS.get(kind)
    if cls is None:
        raise RuntimeError(f"runtime error ({status}): {kind}: {message}")
    if issubclass(cls, OSError):
        code = body.get("errno")
        if code is None:
            code = {
                FileNotFoundError: errno_mod.ENOENT,
                FileExistsError: errno_mod.EEXIST,
                IsADirectoryError: errno_mod.EISDIR,
                NotADirectoryError: errno_mod.ENOTDIR,
                PermissionError: errno_mod.EACCES,
            }.get(cls, errno_mod.EIO)
        filename = body.get("filename")
        if filename is not None:
            raise cls(code, message, filename)
        raise cls(code, message)
    raise cls(message)


# ------------------------------------------------------------- the values


def stat_to_wire(st: FileStat | None) -> dict[str, Any] | None:
    return None if st is None else asdict(st)


def stat_from_wire(d: dict[str, Any] | None) -> FileStat | None:
    return None if d is None else FileStat(**d)


def entry_from_wire(d: dict[str, Any]) -> DirEntry:
    return DirEntry(**d)


def row_to_wire(row: HistoryRow) -> dict[str, Any]:
    return asdict(row)


def row_from_wire(d: dict[str, Any]) -> HistoryRow:
    return HistoryRow(**{**d, "attachments": list(d.get("attachments") or [])})


def paths_to_wire(paths: UserPaths) -> dict[str, str]:
    return {f: str(getattr(paths, f)) for f in PATH_FIELDS}


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()
