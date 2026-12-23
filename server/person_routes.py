"""Who may use the person's routes — everything under `/api/` but `/api/v1`
(octo-cli.md §8.11).

Archer, 2026-12-13: *everything I can do on Octopus, an agent should be able to
do too — except the auth.* The web app's routes are what the person can do, so
an Agent with the **Act for you in Octopus** capability (`act_for_you`, the
person's to grant) may call them, through `octox api`, as its person; nothing
else that carries an agent's bearer may.

Three kinds of bearer reach these routes:

* **The person's own** (an account bearer, or before accounts the install
  token): untouched here; every route checks it as it always did.
* **A connector namespace's** (a scope bearer naming an installation): its
  tool bodies call back into the routes of `INSTALLATION_ROUTES` and nowhere
  else.
* **A turn's** (a scope bearer naming only a session, what `octox` carries):
  only when its Agent has `act_for_you`, and never on `PERSON_ONLY` — signing
  in, the secrets of a sign-in, accounts and invitations, letting an outside
  app in, and the person's own answers and Confirms.

Before this, a turn's bearer was let into any of these routes that did not
happen to check for one: any Agent could change any Agent's capabilities,
its own included. One gate, as middleware over every path, is what keeps a
route written later from being the one that forgot.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Match

from .capabilities import ACT_FOR_YOU

PREFIX = "/api/"
V1_PREFIX = "/api/v1/"


@dataclass(frozen=True)
class PersonOnly:
    """A route only the person may use, and why, in words an agent can pass on."""

    method: str
    path: str
    why: str


_SIGN_IN = "signing in, and a sign-in's secrets, are the person's own"
_ACCOUNT = "accounts and who may use this Octopus are the person's own"
_LET_IN = "letting an outside app reach their Agents is the person's own to decide"
_ANSWER = "answering their questions and Confirms is the person's own"
_ANSWER_APP = "letting an app notify them on their devices is the person's own to decide"


def _all(methods: Iterable[str], path: str, why: str) -> list[PersonOnly]:
    return [PersonOnly(m, path, why) for m in methods]


# Every route an agent acting for its person still may not use. A path is the
# route's own template, as FastAPI declares it.
PERSON_ONLY: tuple[PersonOnly, ...] = tuple(
    [
        # Engine sign-ins: listing them is fine (which one an Agent uses is a
        # setting); making, renewing, renaming or removing one is signing in.
        *_all(["POST"], "/api/credentials", _SIGN_IN),
        *_all(["PATCH", "DELETE"], "/api/credentials/{credential_id}", _SIGN_IN),
        *_all(["POST"], "/api/credentials/oauth/start", _SIGN_IN),
        *_all(["POST"], "/api/credentials/oauth/complete", _SIGN_IN),
        *_all(["POST"], "/api/credentials/oauth/cancel", _SIGN_IN),
        *_all(["POST"], "/api/credentials/codex/start", _SIGN_IN),
        *_all(["POST"], "/api/credentials/codex/cancel", _SIGN_IN),
        *_all(["GET"], "/api/credentials/codex/{login_id}/status", _SIGN_IN),
        # A Connector's sign-in and its secrets.
        *_all(["POST"], "/api/connectors/oauth/start", _SIGN_IN),
        *_all(["POST"], "/api/connectors/oauth/cancel", _SIGN_IN),
        *_all(["GET"], "/api/connectors/oauth/status/{login_id}", _SIGN_IN),
        *_all(["GET"], "/api/connectors/oauth/callback", _SIGN_IN),
        *_all(["GET", "PUT", "DELETE"], "/api/connectors/{kind}/oauth-client", _SIGN_IN),
        *_all(["GET", "PUT"], "/api/connectors/{installation_id}/fields", _SIGN_IN),
        *_all(["GET"], "/api/connectors/{installation_id}/token", _SIGN_IN),
        *_all(["POST"], "/api/connectors/{installation_id}/mcp/sign-in", _SIGN_IN),
        # Adding a custom Connector can carry its key or client secret and
        # starts its sign-in; installing a `fields` kind stores its secrets.
        *_all(["POST"], "/api/connectors/mcp", _SIGN_IN),
        *_all(["POST"], "/api/connectors/install", _SIGN_IN),
        # Letting an app ring the person's devices is their consent
        # (agent-notify.md §8): an Agent that wrote the app does not give it.
        *_all(["PUT"], "/api/applications/{app_id}/notifications", _ANSWER_APP),
        # Trusting a page, and a Confirm, are consents.
        *_all(["PUT"], "/api/connectors/{installation_id}/mcp/trust", _ANSWER),
        *_all(["PUT"], "/api/views/{view_id}/trust", _ANSWER),
        *_all(["GET", "POST"], "/api/sessions/{session_id}/questions/{question_id}/answer", _ANSWER),
        # Accounts, invitations, the install's own token.
        *_all(["GET", "POST", "PUT", "DELETE", "PATCH"], "/api/auth/{rest}", _ACCOUNT),
        # Who reaches the person's Agents from outside.
        *_all(["POST"], "/api/channels", _LET_IN),
        *_all(["PUT"], "/api/channels/{channel_id}", _LET_IN),
        *_all(["POST"], "/api/channels/{channel_id}/pairing", _LET_IN),
        *_all(["GET"], "/api/oauth/requests/{request_id}", _LET_IN),
        *_all(["POST"], "/api/oauth/requests/{request_id}/allow", _LET_IN),
        *_all(["POST"], "/api/oauth/requests/{request_id}/deny", _LET_IN),
        # The deploy token's, not an account's.
        *_all(["GET", "POST"], "/api/admin/{rest}", "releases are EndlexAPI's to drive"),
    ]
)

# What a connector namespace's tool bodies call back into (mcp_servers/
# connectors): its own token, its actions, asking for a Confirm and waiting on
# its answer — the answer itself is the person's (`PERSON_ONLY`).
INSTALLATION_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/connectors/{installation_id}/token"),
        ("POST", "/api/connectors/{installation_id}/mark-needs-reconnect"),
        ("GET", "/api/connectors/{installation_id}/actions"),
        ("POST", "/api/connectors/{installation_id}/actions/{name}"),
        ("POST", "/api/connectors/{installation_id}/actions/{name}/confirmations"),
        ("GET", "/api/sessions/{session_id}/questions/{question_id}/answer"),
    }
)


def _template_matches(template: str, path: str) -> bool:
    """`/api/auth/{rest}` stands for every route under `/api/auth/`; any other
    template is a route's own path, compared as declared."""
    if template.endswith("/{rest}"):
        return path.startswith(template[: -len("{rest}")]) or path == template[: -len("/{rest}")]
    return template == path


def person_only(method: str, path: str) -> PersonOnly | None:
    """The `PERSON_ONLY` entry for a route's method and template, if any."""
    for entry in PERSON_ONLY:
        if entry.method == method and _template_matches(entry.path, path):
            return entry
    return None


def route_template(request: Request) -> str | None:
    """The template of the route this request will reach (`/api/agents/{agent_id}`),
    or None for a path no route answers."""
    scope = dict(request.scope)
    for route in request.app.router.routes:
        match, _child = route.matches(scope)
        if match == Match.FULL:
            return getattr(route, "path", None)
    return None


def _presented(request: Request) -> str:
    """The bearer, from wherever one travels: the header, `?token=`, the app cookie
    (the same three as `deps._presented`)."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.query_params.get("token") or request.cookies.get("octopus_app_token") or ""


def _refuse(why: str) -> JSONResponse:
    return JSONResponse({"detail": why}, status_code=403)


async def acts_for_person(session_id: str, user_id: str | None) -> bool:
    """Whether this live session's Agent has `act_for_you`."""
    from .deps import get_session_manager

    manager = get_session_manager()
    session = manager.get_session(session_id, user_id)
    if session is None or not getattr(session, "agent_id", None):
        return False
    agent = await manager.db.get_agent(session.agent_id, user_id)
    return bool(agent) and ACT_FOR_YOU in (agent.get("capabilities") or [])


async def guard(request: Request) -> JSONResponse | None:
    """None to let the request through; a 403 to refuse it. Only bearers an
    agent carries are judged here — the person's own pass untouched."""
    path = request.url.path
    if not path.startswith(PREFIX) or path.startswith(V1_PREFIX):
        return None
    presented = _presented(request)
    if not presented:
        return None
    from .deps import verified_scope

    scope = await verified_scope(presented)
    if scope is None:
        return None  # not an agent's bearer, or no good one: the route judges it
    from .deps import accounts_exist

    if scope.user_id is None and await accounts_exist():
        return None  # names nobody: the route's 401, not this gate's 403
    template = route_template(request) or path
    method = request.method.upper()
    if method == "HEAD":
        method = "GET"
    if scope.installation_id:
        if (method, template) in INSTALLATION_ROUTES:
            return None
        return _refuse("A Connector's tools reach only their own routes.")
    entry = person_only(method, template)
    if entry is not None:
        return _refuse(f"This is your person's own to do: {entry.why}.")
    if not await acts_for_person(scope.session_id, scope.user_id):
        return _refuse(
            "Acting for your person here needs the 'Act for you in Octopus' capability, "
            "which only they can give an Agent. Use octox's own commands, or ask them."
        )
    return None


async def middleware(request: Request, call_next: Any) -> Any:
    """`guard` over every request: a connector's tools reach their own few
    routes; a turn, the person's routes only with 'Act for you in Octopus' and
    never what is the person's alone. The app installs it once
    (`server/main.py`), and so does the real-CLI rig (`tests/callback_api.py`)."""
    refused = await guard(request)
    if refused is not None:
        return refused
    return await call_next(request)


def _body_fields(route: Any) -> list[str]:
    """The top-level fields of a route's JSON body, from its request model —
    what an Agent searches by ("which route sets capabilities?") when the
    handler's docstring does not say."""
    field = getattr(route, "body_field", None)
    model = getattr(getattr(field, "field_info", None), "annotation", None) or getattr(field, "type_", None)
    fields = getattr(model, "model_fields", None)
    if not isinstance(fields, dict):
        return []
    return [getattr(info, "alias", None) or name for name, info in fields.items()]


def listing(app: Any) -> list[dict[str, Any]]:
    """Every person's route an Agent acting for its person may use: method,
    path, what it does (its docstring's first line) and its body's fields, for
    `octox api routes`."""
    from fastapi.routing import APIRoute

    out: list[dict[str, Any]] = []
    for route in app.router.routes:
        if not isinstance(route, APIRoute):
            continue
        if not route.path.startswith(PREFIX) or route.path.startswith(V1_PREFIX):
            continue
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            if person_only(method, route.path) is not None:
                continue
            doc = (route.endpoint.__doc__ or route.summary or route.name.replace("_", " ")).strip()
            out.append(
                {
                    "method": method,
                    "path": route.path,
                    "does": doc.splitlines()[0].strip(),
                    "body": _body_fields(route),
                }
            )
    out.sort(key=lambda r: (r["path"], r["method"]))
    return out

