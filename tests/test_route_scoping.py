"""Every data route says whose data it is (multi-tenancy.md §5).

Ownership is enforced at ~130 routes, and the failure mode of "remember to
scope this lookup" is that one is forgotten, nothing goes red, and the bug is
found by somebody seeing another account's work. `test_tenant_isolation.py`
asks "can Vera reach Archer's?" of the surfaces it knows about; this asks a
structural question no new route can avoid: does it take a scope at all?

A route that legitimately has none is listed below **with the reason**. Adding
to that list is a deliberate act with a justification attached; forgetting to
scope a new route is not.
"""

from __future__ import annotations

import ast
import inspect
import pathlib

from fastapi.routing import APIRoute

from server.main import app

ROUTERS = pathlib.Path(__file__).resolve().parent.parent / "server" / "routers"
_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "websocket"}

# The dependency aliases that answer "whose rows may this request see". Matched
# by name because `from __future__ import annotations` leaves annotations as
# strings in some routers and as objects in others, so both spellings appear.
SCOPE_MARKERS = (
    "ScopeUser",
    "scope_user_id",
    "CurrentUser",
    "current_user",
    "AdminUser",
    "require_admin",
    "OperatorUser",
    "operator_user",
    "SignedInUser",
    "signed_in_user",
    "ViewerUser",
    "viewer_user_id",
)

# The `/api/v1` surface scopes by its own caller (octo-cli.md §7.2): a route
# there takes `caller: Annotated[Caller, require("…")]` (or `AnyCaller`), and
# `caller.user_id` is the account. `tests/test_api_v1.py` checks the scope each
# one names; this only has to recognise that one is there.
V1_SCOPE_MARKERS = ("AnyCaller", "Annotated[Caller,")

# (method, path) -> why this one carries no account scope.
UNSCOPED_BY_DESIGN: dict[tuple[str, str], str] = {
    ("GET", "/health"): "liveness; says nothing about anybody's data",
    ("GET", "/api/notifiers/push/key"): (
        "the install's VAPID public key, the same for every account and public "
        "by design: a browser subscribes with it, and every push service sees it"
    ),
    ("GET", "/api/auth/state"): (
        "whether this install has accounts yet; the sign-in screen cannot ask "
        "the right question without it, and it is answered before anyone is "
        "signed in"
    ),
    ("POST", "/api/auth/login"): "the request that establishes who you are",
    ("POST", "/api/auth/register"): "same, with an invite code",
    ("POST", "/api/auth/bootstrap"): (
        "creates the first account; authenticated with the install's own token, "
        "which is the only credential that exists at that moment"
    ),
    ("POST", "/api/auth/rotate"): (
        "rotates the install token, which exists only before accounts do "
        "(token-rotation.md)"
    ),
    # An app signing in has no account until a person gives it one, on a page
    # that does name theirs (`/api/oauth/requests/…`). channels.md §5.
    ("GET", "/.well-known/oauth-authorization-server"): "where an app signs in; says nothing of anybody",
    ("GET", "/.well-known/oauth-protected-resource/channels/{kind}"): "the same, for one address",
    ("POST", "/oauth/register"): "an app introducing itself; nothing is granted",
    ("GET", "/oauth/authorize"): "sends the browser to the page where its person decides",
    ("POST", "/oauth/token"): "authenticated by the code or token itself, which names the account",
    ("POST", "/oauth/revoke"): "the same",
    # Opened in an app's built-in browser, which is signed in to nothing. Each
    # carries a secret of its own naming one message or one file (§7).
    ("GET", "/channels/drop"): "one message waiting for its files, by a one-time link",
    ("POST", "/channels/drop"): "the same",
    ("GET", "/channels/file"): "one file an agent sent, by a signed link that runs out",
    ("GET", "/api/connectors/catalog"): (
        "what this install can connect to: the kinds and whether each has an "
        "OAuth client registered. Install-level and the same for everybody"
    ),
    ("GET", "/api/connectors/{kind}/oauth-client"): (
        "the same install-level config, per kind, minus the secret — you cannot "
        "decide whether to connect GitHub without being told this box has a "
        "GitHub app"
    ),
    ("GET", "/api/connectors/oauth/callback"): (
        "the provider's browser redirect. It carries no bearer of ours at all; "
        "`state` is the CSRF anchor and the account comes from the pending "
        "login the authenticated `oauth/start` created"
    ),
    ("GET", "/oauth/client.json"): (
        "Octopus's client-id metadata document: a public page a service reads "
        "to know who is signing in, the same for everybody"
    ),
    # The application surface authorises through `_viewer`, which returns the
    # account to scope the row lookup with — or the sentinel for an app's own
    # scoped token, which already names one application. A `ScopeUser` here
    # would refuse the app's own credential.
    ("GET", "/apps/{app_id}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/{path}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("POST", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("PUT", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("PATCH", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("DELETE", "/apps/{app_id}/api/{path}"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/agents"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/conversations"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/agent/conversations/{conversation_id}"): (
        "scoped by `_viewer`"
    ),
    ("DELETE", "/apps/{app_id}/agent/conversations/{conversation_id}"): (
        "scoped by `_viewer`"
    ),
    ("POST", "/apps/{app_id}/agent/ask"): "scoped by `_viewer`",
    ("POST", "/apps/{app_id}/agent/chat"): "scoped by `_viewer`",
    ("GET", "/apps/{app_id}/connectors"): (
        "scoped by `_viewer`; lists only the installations of the app's owner "
        "that are enabled for it"
    ),
    ("POST", "/apps/{app_id}/connectors/{installation_id}/actions/{name}"): (
        "scoped by `_viewer`; the installation must be enabled for the app, and "
        "the action runs as the app's owner"
    ),
    ("GET", "/apps/{app_id}/octopus/notify"): (
        "scoped by `_viewer`: the app's own scoped token, or its person's "
        "bearer, which only finds the person's own app (agent-notify.md §8)"
    ),
    ("POST", "/apps/{app_id}/octopus/notify"): (
        "scoped by `_viewer`, and sent only to the app's own person, only "
        "while they allow it (agent-notify.md §8)"
    ),
    ("PUT", "/apps/{app_id}/octopus/cards/{card_id}"): (
        "scoped by `_viewer`; the card must also be this app's, and the "
        "viewer's unless the caller is the app's own scoped token"
    ),
    # The deploy pipeline's two (deploy-pipeline.md §7.3). They belong to the
    # instance, not to an account, and answer only the deploy token — which
    # `test_admin_routes_answer_only_the_deploy_token` below holds every
    # `/api/admin/*` route to, present and future.
    ("GET", "/api/admin/activity"): (
        "what is running on the instance, as ids and counts, for the deploy "
        "token alone"
    ),
    ("POST", "/api/admin/drain"): (
        "stops the instance taking new work before a release; the deploy token "
        "alone"
    ),
}


def _routes() -> list[tuple[str, str, bool]]:
    out: list[tuple[str, str, bool]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        annotations = " ".join(
            f"{p.annotation} {p.default}"
            for p in inspect.signature(route.endpoint).parameters.values()
        )
        scoped = any(m in annotations for m in (*SCOPE_MARKERS, *V1_SCOPE_MARKERS))
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            out.append((method, route.path, scoped))
    return out


def test_every_route_is_scoped_or_listed_with_a_reason():
    missing = [
        f"{method} {path}"
        for method, path, scoped in _routes()
        if not scoped and (method, _normalise(path)) not in UNSCOPED_BY_DESIGN
    ]
    assert not missing, (
        "these routes take no account scope and are not in "
        "UNSCOPED_BY_DESIGN:\n  " + "\n  ".join(sorted(missing)) + "\n\n"
        "Add `user_id: ScopeUser = None` and pass it to the lookup, or list the "
        "route above with the reason it needs none."
    )


def test_the_exemption_list_has_no_stale_entries():
    """A route that has since been scoped, renamed or removed must leave the
    list, or the list stops meaning anything."""
    live = {(method, _normalise(path)) for method, path, scoped in _routes() if not scoped}
    stale = sorted(f"{m} {p}" for (m, p) in UNSCOPED_BY_DESIGN if (m, p) not in live)
    assert not stale, (
        "UNSCOPED_BY_DESIGN lists routes that are now scoped or gone:\n  "
        + "\n  ".join(stale)
    )


def test_admin_routes_answer_only_the_deploy_token():
    """`/api/admin/*` is exempt from account scoping only because each route
    there requires the deploy token. Structural, so a route added under the
    prefix without it fails here rather than being reachable by anybody."""
    from server.routers.admin import deploy_caller

    def calls(dependant):
        for dep in dependant.dependencies:
            yield dep.call
            yield from calls(dep)

    admin = [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/admin")]
    assert admin, "no /api/admin routes are mounted"
    unguarded = [r.path for r in admin if deploy_caller not in set(calls(r.dependant))]
    assert not unguarded, f"/api/admin routes without the deploy token: {unguarded}"


def _normalise(path: str) -> str:
    """`{path:path}` and `{path}` are the same route to a reader."""
    return path.replace(":path}", "}")


def test_the_scope_markers_are_real_dependencies():
    """The names above are matched textually, so a typo would silently exempt
    everything. Each one has to exist in `server.deps`."""
    from server import deps

    for name in SCOPE_MARKERS:
        assert hasattr(deps, name), f"{name} is not in server.deps"

    from server.api_v1 import caller

    for marker in V1_SCOPE_MARKERS:
        name = marker.removeprefix("Annotated[").rstrip(",")
        assert hasattr(caller, name), f"{name} is not in server.api_v1.caller"


def _endpoints_declaring_a_scope():
    """`(where, name, body)` for every route function that takes a `ScopeUser`."""
    for path in sorted(ROUTERS.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            decorated = any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr in _HTTP_METHODS
                for d in node.decorator_list
            )
            if not decorated:
                continue
            args = node.args.args + node.args.kwonlyargs
            declares = any(
                a.arg == "user_id"
                and a.annotation is not None
                and "ScopeUser" in ast.unparse(a.annotation)
                for a in args
            )
            if declares:
                body = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
                yield f"{path.name}:{node.lineno}", node.name, body


def test_a_route_that_takes_a_scope_actually_uses_it():
    """Declaring `user_id: ScopeUser` and then ignoring it is worse than not
    declaring it: the route reads as scoped, the test above passes, and every
    row it writes is unowned or somebody else's.

    Six routes were exactly that — the whole of `agents.py`'s write half. A
    second account could create an agent it then could not open a session
    under (the row had no owner), and could rename, pin, unpin and unarchive
    *anybody's* agent by id. Found by registering a second account on a
    running deployment and watching it fail to use what it had just made.
    """
    ignored = [
        f"{where} {name}"
        for where, name, body in _endpoints_declaring_a_scope()
        if "user_id" not in body
    ]
    assert not ignored, (
        "these routes declare an account scope and never use it:\n  "
        + "\n  ".join(ignored)
        + "\n\nPass `user_id` to the lookup, or drop the parameter so the "
        "route stops claiming to be scoped."
    )
