"""Who is calling `/api/v1`, and what they may do (octo-cli.md §2.2, §2.3, §7.2).

One dependency turns the bearer into a `Caller`; every route then names the
one scope it needs with `require(...)`. What a client can see and do is
decided here and nowhere else — `octox` does not know who is calling, and a
route does not re-derive it.

Three bearers open this surface:

- **An account's** (`octox login`, the same bearer the SPA signs in with) — a
  person, with everything their account has. `monitor:read` is install-wide
  data (multi-tenancy.md §8), so it is an admin's alone.
- **The install token, before any account exists** — the single operator of a
  pre-accounts install, with everything.
- **A session's MCP scope** (`mcp_identity.mint` without an installation) — an
  agent inside a turn, and every process that turn or its bg tasks start. It
  reads across its account; it writes only to its own agent and its own
  session, and only where its agent has the matching capability
  (`server/capabilities.py`). The bearer stops working when its session is archived or deleted,
  on top of its expiry and the disabled-account check every scope bearer
  gets — the revocation §4 asked for, with no state to keep.

One caller has no bearer here: a Channel (`channel_caller`, channels.md §6), an
outside app reading the work of the agents it may, which `channels/desk.py`
makes after its own sign-in and passes to the same route functions.

Anything else — a connector installation's bearer (made for one connector's
tools), an application's token (step 3) — is a 401 here.

Only the `Authorization` header is read. The `?token=` and cookie routes of
the SPA's surface exist for an `<img>` and an iframe, which never call this.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .. import deps
from ..capabilities import CAPABILITY_SCOPES
from ..config import settings
from ..deps import SessionMgr

CallerKind = Literal["person", "operator", "session", "channel"]

# Every scope (octo-cli.md §2.3, §7.1, §8.2; `ledger:read` from
# ledger-and-agentboard.md §4.1).
SCOPES: tuple[str, ...] = (
    "agents:read",
    "agents:write",
    "sessions:read",
    "schedules:read",
    "schedules:write",
    "bg:read",
    "bg:write",
    "ledger:read",
    "delegations:read",
    "delegations:write",
    "questions:write",
    "artifacts:read",
    "artifacts:write",
    "apps:read",
    "apps:write",
    "applications:write",
    # The person's own routes: which there are (every session), and calling
    # them as the person (`act_for_you`, octo-cli.md §8.11).
    "person:read",
    "person:act",
    "skills:read",
    "skills:write",
    "channels:read",
    # What the account spent, by engine, Agent and model (usage.md §7).
    "usage:read",
    "monitor:read",
)

# What every session may do, whatever its agent's capabilities.
_SESSION_READS = frozenset(
    {
        "agents:read",
        "sessions:read",
        "schedules:read",
        "bg:read",
        "ledger:read",
        "delegations:read",
        "artifacts:read",
        "apps:read",
        "skills:read",
        "channels:read",
        "person:read",
        "usage:read",
    }
)

_ALL = frozenset(SCOPES)
_NON_ADMIN = _ALL - {"monitor:read"}


@dataclass(frozen=True)
class Caller:
    kind: CallerKind
    # Whose rows this caller sees. None only before any account exists, where
    # no row has an owner (multi-tenancy.md §9).
    user_id: str | None
    username: str | None = None
    is_admin: bool = False
    # Set for `kind == "session"`: the session the bearer was minted for, and
    # the agent that owns it — the only ones a session's writes may touch.
    session_id: str | None = None
    agent_id: str | None = None
    scopes: frozenset[str] = field(default_factory=frozenset)
    # Whose work a session may read (ledger-and-agentboard.md §5): the agents
    # it may read, None for every one — a person, the operator, or a session
    # whose agent sees others and whose account has no private agent. And
    # whether its agent sees others at all, which decides a session with no
    # agent.
    readable_agents: frozenset[str] | None = None
    sees_others: bool = True

    def may_read_agent(self, agent_id: str | None) -> bool:
        """May this caller read the work of `agent_id`'s sessions? Its own
        agent always; another when its agent sees others and that one shares.
        The one place the rule lives; every `/api/v1` read asks it."""
        if self.readable_agents is None:
            return True
        if agent_id is None:
            return self.sees_others
        return agent_id in self.readable_agents

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "user_id": self.user_id,
            "username": self.username,
            "is_admin": self.is_admin,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "scopes": sorted(self.scopes),
        }


_bearer = HTTPBearer(auto_error=False)
_BearerCreds = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def _unauthorized(detail: str = "Invalid token") -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _session_caller(
    session_manager: SessionMgr, session_id: str, user_id: str | None
) -> Caller:
    if user_id is None and await deps.accounts_exist():
        # Once accounts exist, an owner of None would mean "every account's
        # rows" (multi-tenancy-gaps.md §7.1).
        raise _unauthorized()
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        # Archived, deleted, or never this account's: the bearer is spent.
        raise _unauthorized("This session is no longer live")

    capabilities: set[str] = set()
    sees_others = True
    readable: frozenset[str] | None = None
    db = session_manager.db
    if session.agent_id and db is not None:
        agent = await db.get_agent(session.agent_id, user_id=user_id)
        if agent is not None:
            capabilities = set(agent.get("capabilities") or [])
            sees_others = bool(agent.get("ledger_sees_others", True))
        if sees_others:
            others = await db.load_agents(include_archived=True, user_id=user_id)
            private = {a["id"] for a in others if not a.get("ledger_shared", True)}
            private.discard(session.agent_id)
            if private:
                readable = frozenset(
                    a["id"] for a in others if a["id"] not in private
                ) | {session.agent_id}
        else:
            readable = frozenset({session.agent_id})

    username: str | None = None
    is_admin = user_id is None  # the pre-accounts operator's own session
    if user_id is not None and deps._user_manager is not None:
        user = await deps._user_manager.db.get_user(user_id)
        if user is not None:
            username = user.get("username")
            is_admin = bool(user.get("is_admin"))

    scopes = set(_SESSION_READS)
    # A write only where the agent has the capability that does it.
    scopes.update(
        scope for capability, scope in CAPABILITY_SCOPES.items() if capability in capabilities
    )
    if is_admin:
        scopes.add("monitor:read")
    return Caller(
        kind="session",
        user_id=user_id,
        username=username,
        is_admin=is_admin,
        session_id=session.id,
        agent_id=session.agent_id,
        scopes=frozenset(scopes),
        readable_agents=readable,
        sees_others=sees_others,
    )


def channel_caller(user_id: str | None, agent_ids: set[str]) -> Caller:
    """A Channel reading past work: the agents it is told, which are the ones it
    reaches whose `channels_may_read` is on, and nothing else of the account."""
    return Caller(
        kind="channel",
        user_id=user_id,
        scopes=frozenset({"ledger:read", "sessions:read", "artifacts:read"}),
        readable_agents=frozenset(agent_ids),
        sees_others=False,
    )


async def current_caller(session_manager: SessionMgr, creds: _BearerCreds) -> Caller:
    """The caller this request's bearer proves, or 401.

    The same single failure for every way a bearer is no good, as
    `deps.current_user` gives, except where the reason is the caller's own
    to act on — a session that has ended."""
    presented = creds.credentials if creds is not None else ""
    if not presented:
        raise _unauthorized("A bearer token is required")

    if deps._user_manager is not None:
        user = await deps._user_manager.resolve_token(presented)
        if user is not None:
            admin = bool(user.get("is_admin"))
            return Caller(
                kind="person",
                user_id=user["id"],
                username=user.get("username"),
                is_admin=admin,
                scopes=_ALL if admin else _NON_ADMIN,
            )

    scope = await deps.verified_scope(presented)
    if scope is not None:
        if scope.installation_id is not None:
            raise _unauthorized("A connector's bearer does not open /api/v1")
        return await _session_caller(session_manager, scope.session_id, scope.user_id)

    if not await deps.accounts_exist() and settings.auth_token and hmac.compare_digest(
        presented.encode(), settings.auth_token.encode()
    ):
        return Caller(kind="operator", user_id=None, is_admin=True, scopes=_ALL)

    raise _unauthorized()


AnyCaller = Annotated[Caller, Depends(current_caller)]


def require(scope: str) -> Any:
    """`Depends` on a caller holding `scope`, else 403.

    The returned dependency carries the scope as `octo_scope`, which is how
    `tests/test_api_v1.py` proves every route here declares one."""
    if scope not in SCOPES:
        raise ValueError(f"unknown scope {scope!r}")

    async def dependency(caller: AnyCaller) -> Caller:
        if scope not in caller.scopes:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"This caller does not have the {scope!r} scope",
            )
        return caller

    dependency.__name__ = f"require_{scope.replace(':', '_')}"
    dependency.octo_scope = scope  # type: ignore[attr-defined]
    return Depends(dependency)


def own_session_only(caller: Caller, session_id: str) -> None:
    """A session's writes reach its own session alone. 404 rather than 403:
    from inside one session another is simply not there to act on."""
    if caller.kind == "session" and session_id != caller.session_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")


def readable_agent_only(caller: Caller, agent_id: str | None, what: str) -> None:
    """404 for another agent's work this caller may not read
    (ledger-and-agentboard.md §5) — as missing as work that does not exist,
    so a private agent's sessions do not even announce themselves."""
    if not caller.may_read_agent(agent_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")


def own_agent_only(caller: Caller, agent_id: str) -> None:
    """A session's writes reach its own agent alone (schedule-tool.md §4)."""
    if caller.kind == "session" and agent_id != caller.agent_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")


def session_for(caller: Caller, session: str | None) -> str:
    """The session a call is about: the one it names, else a session caller's
    own. A person or the operator has no session of their own, so must name
    one."""
    if session is not None:
        return session
    if caller.session_id is not None:
        return caller.session_id
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT, "Name the session (`session`)."
    )
