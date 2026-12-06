"""Request-scoped dependencies.

`session_manager = SessionManager()` is created at import and was imported
directly by 18 modules, which meant test isolation depended on resetting a
global by hand and the object could not be instantiated twice in one process
(docs/plans/polish-2026-09.md §3 A2).

The singleton stays — every background path (the scheduler, the delegation
manager, the bridges) genuinely wants the one live instance, and removing it
would churn the whole codebase for nothing. What changes is how a *request*
reaches it: routers declare `session_manager: SessionMgr` and FastAPI resolves
it, so a test can substitute its own with `app.dependency_overrides` instead of
monkeypatching a module attribute in each router, and nothing in the request
path is bound to a particular instance any more.

The parameter is deliberately named `session_manager`, the same as the global it
replaces: the name was already right, and reusing it means no call site inside
a route had to change — the same argument the `Database` and `SessionManager`
splits made for keeping one object with the same method names.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .mcp_identity import McpScope
from .mcp_identity import verify as verify_mcp_scope
from .sessions import SessionManager
from .sessions import session_manager as _singleton
from .users import UserManager


def get_session_manager() -> SessionManager:
    """The session manager this request should use."""
    return _singleton


# What a router annotates a parameter with. `Annotated` rather than a default,
# so the parameter has no default value and can sit first in a signature
# regardless of what follows it.
SessionMgr = Annotated[SessionManager, Depends(get_session_manager)]


# ---------------------------------------------------------------------------
# Who is asking (multi-tenancy.md §5.1)
# ---------------------------------------------------------------------------
#
# There are ~100 routes. Writing `WHERE user_id = ?` into each of them is how
# multi-tenant systems leak: it only has to be forgotten once, by anyone, ever,
# and the bug is invisible until someone sees another account's data.
#
# So the scoping lives here instead. A route asks for `CurrentUser` and gets an
# authenticated account or a 401; it asks for `Ctx` and gets that account
# *together with* the managers already bound to it. A route that wants another
# user's rows has to go out of its way rather than merely forget something.

_user_manager: UserManager | None = None


def set_user_manager(manager: UserManager) -> None:
    """Bound at startup, like the other managers (`main.py`)."""
    global _user_manager
    _user_manager = manager


def get_user_manager() -> UserManager:
    if _user_manager is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "accounts are not available"
        )
    return _user_manager


UserMgr = Annotated[UserManager, Depends(get_user_manager)]

_accounts_exist: bool | None = None


async def accounts_exist() -> bool:
    """Whether this install has any account at all.

    The answer is the difference between a site and a single-user install, and
    it is what lets the legacy `OCTOPUS_AUTH_TOKEN` keep working right up until
    the moment the first account is created and not one request after
    (multi-tenancy.md §9). Cached because it is consulted on every
    unauthenticated request and the answer only ever goes False → True.
    """
    global _accounts_exist
    if _accounts_exist:
        return True
    if _user_manager is None:
        return False
    _accounts_exist = await _user_manager.db.count_users() > 0
    return _accounts_exist


def forget_accounts_exist() -> None:
    """Drop the cached answer. Called when an account is created, and by tests
    that build a fresh database under the same process."""
    global _accounts_exist
    _accounts_exist = None


_bearer = HTTPBearer(auto_error=False)

# Annotated rather than `= Depends(...)` defaults, which is the style this
# module already states in its docstring — and the reason it is not on the
# B008 ignore list the routers are on.
_BearerCreds = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
_QueryToken = Annotated[str | None, Query()]


def _presented(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
    query_token: str | None,
) -> str:
    """The bearer this request carries, from any of the three places one can
    travel: the header, `?token=` (a WebSocket cannot set headers) and the
    application cookie (neither can an iframe)."""
    if creds is not None and creds.credentials:
        return creds.credentials
    if query_token:
        return query_token
    return request.cookies.get("octopus_app_token") or ""


async def current_user(
    request: Request,
    manager: UserMgr,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> dict[str, Any]:
    """The account this request belongs to, or 401.

    One failure for every way a bearer can be no good — unknown, revoked,
    expired, belonging to a disabled account — because a reply that
    distinguished them would tell an attacker which.
    """
    user = await manager.resolve_token(_presented(request, creds, token))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return user


CurrentUser = Annotated[dict, Depends(current_user)]


async def scope_user_id(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> str | None:
    """Whose rows this request may see, or None when nobody owns anything yet.

    `None` is not "unscoped because we could not tell" — `verify_token` has
    already refused anyone who should not be here. It is the pre-accounts era
    (§9), where the install has one operator and no `user_id` on any row, and
    filtering by an owner that does not exist would return nothing at all.

    The moment the first account exists this always resolves to that account,
    and from then on a route filters whether or not its author thought about
    it. That is the point: ownership is the default, not a thing to remember.
    """
    presented = _presented(request, creds, token)
    if _user_manager is None:
        # No account layer bound at all. Asking for a scope must not be how a
        # request discovers that: `get_user_manager` answers 503 because a
        # *login* without accounts is broken, while a *read* without accounts
        # is the pre-accounts install working exactly as it always did.
        return None
    user = await _user_manager.resolve_token(presented)
    if user is not None:
        return user["id"]
    # A tool call from inside a turn acts as its session's owner (§7). The
    # bearer is the MCP scope the CLI was given; `auth._allowed` has already
    # accepted it, and this is the same claim read for the same request.
    scope = await verified_scope(presented)
    owner = scope.user_id if scope else None
    if owner is None and await accounts_exist():
        # Once accounts exist every row has an owner, and None means "filter by
        # nobody" — every account's rows. A bearer that names no owner (a scope
        # minted for an unowned session) must not become that skeleton key
        # (multi-tenancy-gaps.md §7.1).
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return owner


ScopeUser = Annotated[str | None, Depends(scope_user_id)]


async def scope_user_id_for(token: str) -> tuple[bool, str | None]:
    """`(allowed, user_id)` for a bearer presented outside the request cycle.

    The WebSocket needs both answers at once and cannot use `Depends` for
    either: it authenticates a query parameter before the socket is accepted,
    and it has to know whose frames to subscribe to. Kept here, beside the
    request-scoped versions, so there is one implementation of "is this bearer
    good" rather than the hand-rolled comparison this endpoint used to carry.
    """
    from .auth import _allowed

    if not await _allowed(token):
        return False, None
    if _user_manager is None:
        return True, None
    user = await _user_manager.resolve_token(token)
    if user is not None:
        return True, user["id"]
    scope = await verified_scope(token)
    owner = scope.user_id if scope else None
    if owner is None and await accounts_exist():
        # The same rule as `scope_user_id`: once accounts exist, an admitted
        # bearer that names no owner would read as "everyone's".
        return False, None
    return True, owner


async def browser_user_for(token: str) -> tuple[bool, str | None]:
    """`(allowed, user_id)` for the browser's live stream (`/ws`).

    Narrower than `scope_user_id_for`: only a person's own bearer opens the
    socket — or, before accounts exist, the install token. An MCP scope bearer
    does not. It is what an agent's tool calls carry inside a turn, and on the
    socket it would let that agent watch its owner's whole account live and
    type into, interrupt or approve tools in the owner's other sessions — far
    more than any tool call needs (multi-tenancy-gaps.md X1).
    """
    if not token:
        return False, None
    if _user_manager is not None:
        user = await _user_manager.resolve_token(token)
        if user is not None:
            return True, user["id"]
    if await accounts_exist():
        return False, None
    from .config import settings

    return token == settings.auth_token, None


async def account_active(user_id: str | None) -> bool:
    """Whether `user_id` may act (multi-tenancy-gaps.md §7.3). None — the
    pre-accounts install, or no account layer bound — is the operator, who is
    always active."""
    if user_id is None or _user_manager is None:
        return True
    return await _user_manager.is_active(user_id)


async def verified_scope(bearer: str | None) -> McpScope | None:
    """The MCP scope a bearer proves, or None: a valid signature, not expired,
    and naming an account that is still active.

    The one check every place a scope bearer is accepted goes through — REST
    (`auth._allowed`, `scope_user_id`), the socket, and the MCP mounts — so a
    disabled account's turn stops at its next tool call, and a bearer copied
    out of a process listing stops on its own (H5)."""
    scope = verify_mcp_scope(bearer)
    if scope is None:
        return None
    if not await account_active(scope.user_id):
        return None
    return scope


async def data_key_for(user_id: str | None) -> str:
    """The encryption key for this account's stored secrets (§4).

    Here as well as on `UserManager` because the callers are background paths
    and routers that hold a `user_id` and no manager — and because an install
    with no account layer bound at all still has to answer the question.
    """
    if _user_manager is None:
        from .config import settings

        return settings.auth_token
    return await _user_manager.data_key_for(user_id)


async def viewer_user_id(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> str | None:
    """Allowed *and* scoped, for the routes a browser reaches without a header.

    `verify_token` reads the `Authorization` header only, so a route an `<img
    src>` or an iframe has to fetch — the file viewer, an attachment — carried
    its own hand-rolled check against `OCTOPUS_AUTH_TOKEN`, and would have
    stopped opening anything the moment an account existed. This is the one
    dependency that both admits the request and says whose rows it may see,
    from any of the three places a bearer travels.
    """
    allowed, user_id = await scope_user_id_for(_presented(request, creds, token))
    if not allowed:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return user_id


ViewerUser = Annotated[str | None, Depends(viewer_user_id)]


async def caller_scope(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> McpScope | None:
    """The MCP scope this request's bearer proves — a tool call from inside a
    turn — or None when the bearer is a person's (or, before accounts, the
    install's). It is how a route tells an agent from the person whose agent
    it is: answering a confirmation, or running an action that needs one,
    is the person's to do (endlexapi-connector.md §5)."""
    return await verified_scope(_presented(request, creds, token))


CallerScope = Annotated[McpScope | None, Depends(caller_scope)]


async def require_admin(user: CurrentUser) -> dict[str, Any]:
    if not user.get("is_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
    return user


AdminUser = Annotated[dict, Depends(require_admin)]

async def operator_user(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> dict[str, Any] | None:
    """An admin — or the single operator of an install that has no accounts yet.

    For **install-level** configuration: a connector kind, an OAuth client
    registration. `AdminUser` is wrong there, because before the first account
    exists there is nobody to be an admin and asking for one answers 503 on an
    install where the operator is standing right there with the token
    (multi-tenancy.md §5). `verify_token` has already admitted them; this only
    decides whether they may change something everybody shares.

    Returns `None` in that era, and the admin's row after it.
    """
    if not await accounts_exist():
        return None
    if _user_manager is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "accounts are not available"
        )
    user = await _user_manager.resolve_token(_presented(request, creds, token))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    if not user.get("is_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
    return user


OperatorUser = Annotated[dict | None, Depends(operator_user)]


async def signed_in_user(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> dict[str, Any] | None:
    """Whoever this bearer signs in as — an account, or the single operator of
    an install that has no accounts yet.

    `CurrentUser` answers only the first, so on an install with no accounts it
    refuses the very token that install is entered with. That is right for the
    routes that only exist once there are accounts, and wrong for the one the
    client asks on every load to learn whether it is still signed in
    (`/api/auth/identity`): a 401 there signs the client out, and an install
    with no accounts could never be signed into at all.

    Returns `None` in that era — after checking the bearer is one the install
    accepts, because unlike `OperatorUser` this does not assume `verify_token`
    ran first — and the account's row after it. 401 otherwise, either way.
    """
    from .auth import _allowed

    presented = _presented(request, creds, token)
    if not await accounts_exist():
        if not await _allowed(presented):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
        return None
    if _user_manager is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "accounts are not available"
        )
    user = await _user_manager.resolve_token(presented)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return user


SignedInUser = Annotated[dict | None, Depends(signed_in_user)]
