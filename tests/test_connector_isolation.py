"""Connector state is per call (multi-tenancy-gaps.md §3 C1, C2; §7.2).

Every connector namespace is one in-process mount serving every installation of
every account. These tests drive the real tool modules the way production does:
the tool body runs on a worker thread under the call's verified scope, and its
token comes from the real `/token` route — so a cache, a module global or a
process environment anywhere on that path shows up here.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import pkgutil
import time
import types
import uuid
from pathlib import PurePath
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

import server.mcp_servers as mcp_servers
from server import deps
from server.connector_manager import ConnectorManager, _serialize_token_set
from server.crypto import encrypt
from server.mcp_identity import McpScope, reset_current_scope, set_current_scope
from server.mcp_servers.connectors import _shared, custom, github, gmail
from server.mcp_servers.connectors._shared import ConnectorURLError, resolve_url
from server.oauth_providers import OAuthTokenSet
from server.routers import connectors as connectors_router
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)

# ------------------------------------------------------------------ the rig


async def _install(db, *, kind: str, user_id: str, token: str) -> str:
    """An installation whose stored secret is `token`, owned by `user_id`."""
    iid = uuid.uuid4().hex[:12]
    ts = OAuthTokenSet(access_token=token, refresh_token=None,
                       expires_at_epoch=time.time() + 3600)
    key = await deps.data_key_for(user_id)
    await db.save_connector_installation(
        installation_id=iid, kind=kind, label=f"{kind} {token}", auth_type="oauth",
        secret_encrypted=encrypt(_serialize_token_set(ts), key),
        created_at="t", user_id=user_id,
    )
    return iid


@pytest.fixture
async def rig(two_accounts, monkeypatch):  # noqa: F811
    """The host's `/token` route reachable from a worker thread, and every
    request a tool makes to a provider captured instead of sent."""
    ctx = two_accounts
    manager = ConnectorManager(ctx["db"])
    monkeypatch.setattr(connectors_router, "_manager", manager)
    loop = asyncio.get_running_loop()
    client = ctx["client"]

    def to_host(method: str):
        def call(url, headers=None, params=None, timeout=None):
            parts = urlsplit(url)
            target = parts.path + (f"?{parts.query}" if parts.query else "")
            fut = asyncio.run_coroutine_threadsafe(
                client.request(method, target, headers=headers, params=params), loop
            )
            return fut.result(10)
        return call

    monkeypatch.setattr(_shared.httpx, "get", to_host("GET"))
    monkeypatch.setattr(_shared.httpx, "post", to_host("POST"))

    sent: list[dict[str, Any]] = []

    def provider(method, url, headers=None, **kw):
        sent.append({"url": url, "auth": (headers or {}).get("Authorization")})
        body: Any = [] if url.endswith("/user/repos") else {"labels": [], "ok": True}
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", provider)
    return {**ctx, "manager": manager, "sent": sent}


async def _as(ctx, who: str, installation_id: str, fn):
    """Run a tool body as production does: on a worker thread, under the
    verified scope of `who`'s session naming `installation_id`."""
    scope = McpScope(ctx[who]["session"].id, installation_id, ctx[who]["user"]["id"])
    token = set_current_scope(scope)
    try:
        return await asyncio.to_thread(fn)
    finally:
        reset_current_scope(token)


# ----------------------------------------------- C1: no token crosses calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "kind", "tool"),
    [(gmail, "gmail", gmail.list_labels), (github, "github", github.list_repos)],
    ids=["gmail", "github"],
)
async def test_two_accounts_alternating_each_get_their_own_token(rig, module, kind, tool):
    """Archer's call used to cache Archer's token on the module, and Vera's
    call within the hour sent it — Vera's agent in Archer's mailbox."""
    db = rig["db"]
    archer = await _install(db, kind=kind, user_id=rig["archer"]["user"]["id"], token="tok-archer")
    vera = await _install(db, kind=kind, user_id=rig["vera"]["user"]["id"], token="tok-vera")

    for _ in range(2):
        await _as(rig, "archer", archer, tool)
        await _as(rig, "vera", vera, tool)

    assert [s["auth"] for s in rig["sent"]] == [
        "Bearer tok-archer", "Bearer tok-vera", "Bearer tok-archer", "Bearer tok-vera",
    ]


@pytest.mark.asyncio
async def test_two_installations_in_one_account_stay_apart(rig):
    db, archer = rig["db"], rig["archer"]["user"]["id"]
    work = await _install(db, kind="gmail", user_id=archer, token="tok-work")
    home = await _install(db, kind="gmail", user_id=archer, token="tok-home")

    await _as(rig, "archer", work, gmail.list_labels)
    await _as(rig, "archer", home, gmail.list_labels)
    await _as(rig, "archer", work, gmail.list_labels)

    assert [s["auth"] for s in rig["sent"]] == ["Bearer tok-work", "Bearer tok-home", "Bearer tok-work"]


async def _custom_kind(manager, kind: str, api_base: str) -> None:
    await manager.create_custom_connector(
        kind=kind, display_name=kind, authorize_url="https://auth.test/a",
        token_url="https://auth.test/t", scopes=[], pkce=False, api_base=api_base,
        client_id="cid", client_secret="cs",
    )


@pytest.mark.asyncio
async def test_two_custom_kinds_each_reach_only_their_own_api(rig):
    """Two custom kinds share one module; each call must get its own kind's
    token *and* its own kind's API."""
    db, manager, archer = rig["db"], rig["manager"], rig["archer"]["user"]["id"]
    await _custom_kind(manager, "acme", "https://api.acme.test/v1")
    await _custom_kind(manager, "zeta", "https://zeta.test")
    acme = await _install(db, kind="acme", user_id=archer, token="tok-acme")
    zeta = await _install(db, kind="zeta", user_id=archer, token="tok-zeta")

    def call():
        return custom.request(method="get", path="/things")

    await _as(rig, "archer", acme, call)
    await _as(rig, "archer", zeta, call)

    assert [(s["url"], s["auth"]) for s in rig["sent"]] == [
        ("https://api.acme.test/v1/things", "Bearer tok-acme"),
        ("https://zeta.test/things", "Bearer tok-zeta"),
    ]


@pytest.mark.asyncio
async def test_a_scope_naming_another_accounts_installation_gets_nothing(rig):
    db = rig["db"]
    archer = await _install(db, kind="gmail", user_id=rig["archer"]["user"]["id"], token="tok-archer")

    out = await _as(rig, "vera", archer, gmail.list_labels)

    assert out.startswith("Error: connector unavailable")
    assert rig["sent"] == []


@pytest.mark.asyncio
async def test_concurrent_calls_from_two_accounts_never_cross(rig):
    """Tool bodies run concurrently on worker threads in production."""
    db = rig["db"]
    archer = await _install(db, kind="gmail", user_id=rig["archer"]["user"]["id"], token="tok-archer")
    vera = await _install(db, kind="gmail", user_id=rig["vera"]["user"]["id"], token="tok-vera")
    seen: list[tuple[str, str | None]] = []

    def grant_for(expected: str):
        def body():
            g = gmail.ctx.grant()
            seen.append((expected, g.access_token if g else None))
        return body

    await asyncio.gather(*[
        _as(rig, who, iid, grant_for(tok))
        for who, iid, tok in [("archer", archer, "tok-archer"), ("vera", vera, "tok-vera")] * 6
    ])
    assert len(seen) == 12
    assert all(expected == got for expected, got in seen)


# --------------------------------------- C2: the custom API, and only it


@pytest.mark.asyncio
async def test_the_custom_api_base_comes_from_the_call_not_the_environment(rig, monkeypatch):
    """In-process there is no per-installation environment; the base used to be
    read from one and every custom call answered 'misconfigured'."""
    monkeypatch.delenv("OCTOPUS_CONNECTOR_API_BASE", raising=False)
    db, manager, archer = rig["db"], rig["manager"], rig["archer"]["user"]["id"]
    await _custom_kind(manager, "acme", "https://api.acme.test/v1")
    acme = await _install(db, kind="acme", user_id=archer, token="tok-acme")

    out = await _as(rig, "archer", acme, lambda: custom.request(method="get", path="issues"))

    assert '"ok": true' in out
    assert rig["sent"][0]["url"] == "https://api.acme.test/v1/issues"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "https://evil.test/steal",
        "http://api.acme.test/v1/x",          # same host, other scheme
        "//evil.test/steal",                   # scheme-relative
        "https://api.acme.test:444/v1/x",     # other port
        "/../admin",                           # out of /v1
        "/%2e%2e/admin",                       # the same, encoded
        "/v1/../../admin",
        "/x\\..\\..\\admin",
        "/x\nHost: evil.test",
    ],
)
async def test_a_custom_request_cannot_leave_its_api(rig, path):
    """The token is attached to whatever URL the tool builds, so a path from a
    prompt injection used to send it to any host."""
    db, manager, archer = rig["db"], rig["manager"], rig["archer"]["user"]["id"]
    await _custom_kind(manager, "acme", "https://api.acme.test/v1")
    acme = await _install(db, kind="acme", user_id=archer, token="tok-acme")

    out = await _as(rig, "archer", acme, lambda: custom.request(method="get", path=path))

    assert out.startswith("Error:"), out
    assert rig["sent"] == [], "the token left for a URL outside the connector's API"


@pytest.mark.parametrize(
    ("base", "path", "expected"),
    [
        ("https://api.x.com", "/issues", "https://api.x.com/issues"),
        ("https://api.x.com", "issues", "https://api.x.com/issues"),
        ("https://api.x.com/", "/issues?state=open", "https://api.x.com/issues?state=open"),
        ("https://api.x.com/v1", "/a/b/../c", "https://api.x.com/v1/a/c"),
        ("https://api.x.com/v1", "/a/", "https://api.x.com/v1/a/"),
        ("https://api.x.com/v1", "", "https://api.x.com/v1"),
        ("https://gmail.googleapis.com/gmail/v1", "/users/me/labels",
         "https://gmail.googleapis.com/gmail/v1/users/me/labels"),
    ],
)
def test_resolve_url_joins_within_the_base(base, path, expected):
    assert resolve_url(base, path) == expected


def test_built_in_kinds_refuse_a_full_url_too():
    """Gmail and GitHub used to pass any `http…` path straight through."""
    with pytest.raises(ConnectorURLError):
        resolve_url("https://api.github.com", "https://evil.test/x")


# ------------------------------------ structural: no state in a shared mount

# Module-level objects that are not state of the module that holds them.
_IMPORTED_SINGLETONS = {
    # server.config's settings, re-exported for the API base and bearer.
    ("server.mcp_servers._host", "settings"),
}

_IMMUTABLE = (str, bytes, int, float, bool, type(None), tuple, frozenset, PurePath)


def _is_own_method(obj: object, attr: str, value: object) -> bool:
    """The class's own method, bound to `obj` — what pytest's monkeypatch
    writes back into an instance when it undoes a patch of a method. It holds
    nothing the class does not, so it is not state."""
    return (
        inspect.ismethod(value)
        and value.__self__ is obj
        and value.__func__ is getattr(type(obj), attr, None)
    )


def _state_in(module) -> list[str]:
    found: list[str] = []
    for name, value in vars(module).items():
        if name.startswith("__") or (module.__name__, name) in _IMPORTED_SINGLETONS:
            continue
        if isinstance(value, (types.ModuleType, logging.Logger, *_IMMUTABLE)):
            continue
        if name == "annotations" and type(value).__name__ == "_Feature":
            continue
        if name == "mcp" and any(c.__name__ == "MCPServer" for c in type(value).__mro__):
            # The server itself: registered tools, no per-call data. A
            # subclass counts (`apps` lists an app's tools per call, holding
            # nothing between calls).
            continue
        if hasattr(value, "cache_info"):
            # A cached function is state of the module that defines it; one
            # imported from elsewhere (urllib's `urlsplit`) is not this one's.
            if getattr(value, "__module__", None) == module.__name__:
                found.append(f"{name}: a cached function")
            continue
        if inspect.isfunction(value):
            continue
        if inspect.isclass(value):
            if value.__module__ == module.__name__:
                for attr, attr_value in vars(value).items():
                    if attr.startswith("__"):
                        continue  # the class machinery's own (__annotations__, …)
                    if isinstance(attr_value, (dict, list, set, bytearray)):
                        found.append(f"{name}.{attr}: class-level {type(attr_value).__name__}")
            continue
        if callable(value) and not hasattr(value, "__dict__"):
            continue  # builtins, partials of pure functions
        if isinstance(value, (dict, list, set, bytearray)):
            found.append(f"{name}: {type(value).__name__}")
            continue
        instance_state = {
            attr: v for attr, v in (getattr(value, "__dict__", None) or {}).items()
            if not _is_own_method(value, attr, v)
        }
        if instance_state:
            found.append(f"{name}: {type(value).__name__} holding {sorted(instance_state)}")
    return found


def test_no_mcp_server_module_holds_state():
    """multi-tenancy-gaps.md §7.2: one mount serves every account, so anything a
    module keeps between calls is shared between accounts."""
    problems: dict[str, list[str]] = {}
    names = [m.name for m in pkgutil.walk_packages(mcp_servers.__path__, mcp_servers.__name__ + ".")]
    assert "server.mcp_servers.connectors.gmail" in names
    for name in names:
        found = _state_in(importlib.import_module(name))
        if found:
            problems[name] = found
    assert problems == {}


def test_the_structural_check_sees_the_old_token_cache():
    """The check above is only worth having if it catches what C1 was."""
    holder = types.ModuleType("server.mcp_servers.fake")

    class OldContext:
        def __init__(self) -> None:
            self._access_token = "tok"
            self._token_exp = 0.0

    holder.ctx = OldContext()
    assert _state_in(holder) == ["ctx: OldContext holding ['_access_token', '_token_exp']"]
