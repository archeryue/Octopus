"""The Agent Client Protocol, as a harness transport (antigravity-backend.md §2).

ACP is JSON-RPC 2.0 over newline-delimited JSON on the agent's stdio. Unlike
the other two transports it is a *conversation*, not a stream: Octopus sends
requests (`initialize`, `session/new` / `session/load`, `session/set_model`,
`session/prompt`), the agent answers them, sends `session/update`
notifications while it works, and sends requests of its own — chiefly
`session/request_permission` — that Octopus must answer before it continues.

This module is the protocol and nothing about any one agent: the connection
(ids, pending requests, answers), the two synthetic notifications the engine
hands an agent's parser when a prompt finishes or fails, and the tool policy
that answers a permission request. What an agent's updates *mean* is its
profile's parser; when to send what is the engine's (`run.py`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

# The protocol version this client speaks (ACP's `initialize`).
PROTOCOL_VERSION = 1

# JSON-RPC's own codes.
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
# Ours, for a request whose answer can no longer come: the agent's stdout
# closed (it exited, crashed, or was stopped) with the request outstanding.
CONNECTION_CLOSED = -32099

# What the engine hands an agent's parser when the session is open (so it can
# say `session_started`) and when a turn's `session/prompt` settles. They are notifications in the parser's input because that is the
# one stream the parser reads, and named outside ACP's namespace so nothing
# an agent sends can be taken for them.
SESSION_OPENED = "octopus/session_opened"
# The model the session runs after `session/set_model` chose another than
# the one `session/new` opened on — what a turn's usage is counted under
# (usage.md §4).
MODEL_SET = "octopus/model_set"
TURN_END = "octopus/turn_end"
TURN_FAILED = "octopus/turn_failed"

# Octopus serves an agent no files and no terminal: the agent works on its
# own machine with its own tools, as the other CLIs do, so it is told so.
CLIENT_CAPABILITIES: dict[str, Any] = {
    "fs": {"readTextFile": False, "writeTextFile": False},
    "terminal": False,
}

Kind = Literal["response", "request", "notification", "invalid"]


class AcpError(Exception):
    """A request the agent answered with an error, or one that never got an
    answer. `message` is the agent's own words: it is what the turn's error
    classifiers (auth, quota, stale session) read."""

    def __init__(self, method: str, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{method}: {message} ({code})")
        self.method = method
        self.code = code
        self.message = message
        self.data = data


def classify(obj: Mapping[str, Any]) -> Kind:
    """What one inbound JSON-RPC object is."""
    has_id = "id" in obj and obj["id"] is not None
    if "method" in obj:
        return "request" if has_id else "notification"
    if has_id and ("result" in obj or "error" in obj):
        return "response"
    return "invalid"


class AcpConnection:
    """The client end of one agent's JSON-RPC channel.

    Writing goes through `write` (the engine's stdin writer); reading is the
    engine's too, which hands each response here (`resolve`). Request ids are
    ours and numeric; the agent's own requests carry ids of its choosing
    (agy's are strings) and are answered with exactly the id they came with.
    """

    def __init__(self, write: Callable[[bytes], Awaitable[None]]) -> None:
        self._write = write
        self._next_id = 0
        self._pending: dict[int, tuple[str, asyncio.Future[Any]]] = {}
        self._closed: str | None = None

    async def _send(self, message: dict[str, Any]) -> None:
        await self._write((json.dumps(message) + "\n").encode())

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        """Send a request and wait for its result. Raises `AcpError` for an
        error answer, or once the channel closes with it unanswered."""
        return await (await self.start_request(method, params))

    async def start_request(self, method: str, params: dict[str, Any]) -> asyncio.Future[Any]:
        """Send a request; return the future its answer settles. Returns once
        the request is written, for a caller that must know it was delivered
        before it knows the answer (a steer)."""
        if self._closed is not None:
            raise AcpError(method, CONNECTION_CLOSED, self._closed)
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = (method, fut)
        fut.add_done_callback(lambda _f, rid=rid: self._pending.pop(rid, None))
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except BaseException:
            self._pending.pop(rid, None)
            fut.cancel()
            raise
        return fut

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(
        self,
        request_id: Any,
        *,
        result: Any = None,
        error: tuple[int, str] | None = None,
    ) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = {"code": error[0], "message": error[1]}
        else:
            message["result"] = result if result is not None else {}
        await self._send(message)

    def resolve(self, obj: Mapping[str, Any]) -> bool:
        """Settle the request a response answers. False for a response to
        nothing outstanding (late, or not ours) — dropped by the caller."""
        rid = obj.get("id")
        entry = self._pending.pop(rid, None) if isinstance(rid, int) else None
        if entry is None:
            return False
        method, fut = entry
        if fut.done():
            return True
        err = obj.get("error")
        if err is not None:
            err = err if isinstance(err, dict) else {"message": str(err)}
            fut.set_exception(
                AcpError(
                    method,
                    int(err.get("code") or 0),
                    str(err.get("message") or "error"),
                    err.get("data"),
                )
            )
        else:
            fut.set_result(obj.get("result"))
        return True

    def close(self, reason: str) -> None:
        """The channel is gone: every request still waiting fails now rather
        than hanging the turn that sent it."""
        self._closed = reason
        for method, fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(AcpError(method, CONNECTION_CLOSED, reason))
        self._pending.clear()

    @property
    def outstanding(self) -> int:
        return len(self._pending)


def session_opened(session_id: str, result: Mapping[str, Any] | None) -> dict[str, Any]:
    """The notification an opened (new, loaded or forked) session becomes."""
    return {
        "jsonrpc": "2.0",
        "method": SESSION_OPENED,
        "params": {"sessionId": session_id, "models": (result or {}).get("models") or {}},
    }


def model_set(session_id: str, model: str) -> dict[str, Any]:
    """The notification a `session/set_model` the agent accepted becomes."""
    return {
        "jsonrpc": "2.0",
        "method": MODEL_SET,
        "params": {"sessionId": session_id, "modelId": model},
    }


def current_model(result: Mapping[str, Any] | None) -> str | None:
    """The model a `session/new` / `session/load` answer says is selected."""
    models = (result or {}).get("models")
    if isinstance(models, Mapping):
        current = models.get("currentModelId")
        return current if isinstance(current, str) and current else None
    return None


def turn_end(session_id: str, result: Mapping[str, Any] | None) -> dict[str, Any]:
    """The notification a settled `session/prompt` becomes for the parser."""
    result = result or {}
    return {
        "jsonrpc": "2.0",
        "method": TURN_END,
        "params": {
            "sessionId": session_id,
            "stopReason": result.get("stopReason"),
            "usage": result.get("usage") or {},
        },
    }


def turn_failed(session_id: str | None, error: AcpError) -> dict[str, Any]:
    """The notification a failed request becomes for the parser: the turn's
    error, in the agent's own words."""
    return {
        "jsonrpc": "2.0",
        "method": TURN_FAILED,
        "params": {
            "sessionId": session_id,
            "method": error.method,
            "code": error.code,
            "message": error.message,
        },
    }


# ---------------------------------------------------------------- tool policy


@dataclass(frozen=True)
class ToolPolicy:
    """An agent's `tool_allow` / `tool_deny`, applied per call.

    The meaning is the one the agent form gives them (agent-refactor.md): an
    empty allow list allows everything, and deny always wins. Entries are in
    Octopus's tool vocabulary — the names the transcript shows (`Bash`,
    `Edit`, `mcp__github__get_issue`) — so the same agent means the same thing
    on every CLI. An entry may name a whole MCP namespace (`mcp__github`) or,
    Claude-style, a shell command prefix (`Bash(git push:*)`) or one exact
    argument (`Edit(/etc/hosts)`).

    The answer is computed per call, so it holds for a tool the agent learns
    after this was written as surely as for one it knew.
    """

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    @classmethod
    def of(cls, allow: Iterable[str] | None, deny: Iterable[str] | None) -> ToolPolicy:
        clean = lambda xs: tuple(x.strip() for x in (xs or ()) if x and x.strip())  # noqa: E731
        return cls(allow=clean(allow), deny=clean(deny))

    def permits(self, name: str, argument: str | None = None) -> bool:
        if any(_matches(entry, name, argument) for entry in self.deny):
            return False
        if not self.allow:
            return True
        return any(_matches(entry, name, argument) for entry in self.allow)


def _matches(entry: str, name: str, argument: str | None) -> bool:
    if "(" in entry and entry.endswith(")"):
        tool, spec = entry[:-1].split("(", 1)
        if tool.strip() != name or argument is None:
            return False
        spec = spec.strip()
        if spec.endswith(":*"):
            return argument.startswith(spec[:-2])
        return argument == spec
    if entry == name:
        return True
    # A namespace entry covers every tool in it: `mcp__github` matches
    # `mcp__github__get_issue`, not `mcp__githubber__x`.
    return entry.startswith("mcp__") and name.startswith(entry + "__")


def permission_answer(options: Iterable[Mapping[str, Any]], allowed: bool) -> dict[str, Any]:
    """The `session/request_permission` result for a decision.

    Only a one-time option is chosen: Octopus decides every call afresh, so
    letting the agent remember an "always" would take later calls out of the
    policy's hands. An agent that offers no option of the kind wanted is told
    the request was cancelled, which no agent may take as consent.
    """
    want = "allow_once" if allowed else "reject_once"
    for option in options:
        if isinstance(option, Mapping) and option.get("kind") == want and option.get("optionId"):
            return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


@dataclass
class AcpTurnSpec:
    """What a profile renders for an ACP turn, beside its argv: the params
    `session/new` and `session/load` share (`cwd`, `mcpServers`, the agent's
    own `_meta`), the model to select, and the tool policy permission
    requests are answered by."""

    session_params: dict[str, Any]
    model: str | None = None
    policy: ToolPolicy = field(default_factory=ToolPolicy)
