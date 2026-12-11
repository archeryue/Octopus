"""Signing an outside app in to a Channel (docs/plans/channels.md §5)."""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from server import deps, oauth_server, public_url
from server.channels import links
from tests.channel_mcp import BASE, CALLBACK, App, McpBench
from tests.test_channels import accounts  # noqa: F401  (a fixture)


@pytest.fixture
async def bench(accounts, monkeypatch):  # noqa: F811
    monkeypatch.setattr("server.channels.adapters.mcp.WAIT_SECONDS", 0)
    b = McpBench(*accounts)
    await b.open()
    yield b
    await b.close()


@pytest.fixture
async def bearer(bench):
    return await deps.get_user_manager().issue_token(bench.me)


async def _works(app: App) -> bool:
    return await app.call("list_agents") is not None


def _wrong(r, error: str, status: int = 400) -> None:
    assert (r.status_code, r.json()["error"]) == (status, error), r.text
    assert r.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------- discovery


async def test_an_unsigned_call_says_where_to_sign_in_and_that_leads_to_the_endpoints(bench):
    r = await bench.http.post("/channels/mcp", json={})
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert "error=" not in challenge, "no token is not a bad token"
    where = challenge.split('resource_metadata="')[1].split('"')[0]
    resource = (await bench.http.get(where)).json()
    assert resource["resource"] == f"{BASE}/channels/mcp"
    [server] = resource["authorization_servers"]
    meta = (await bench.http.get(f"{server}/.well-known/oauth-authorization-server")).json()
    assert meta["issuer"] == server
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert "none" in meta["token_endpoint_auth_methods_supported"], "a public client could not tell"
    for name in ("authorization", "token", "registration", "revocation"):
        assert meta[f"{name}_endpoint"].startswith(f"{BASE}/oauth/")


async def test_nothing_is_here_before_the_first_account(bench, monkeypatch):
    async def none() -> bool:
        return False

    monkeypatch.setattr(oauth_server, "accounts_exist", none)
    for path in ("/.well-known/oauth-authorization-server", "/oauth/authorize"):
        assert (await bench.http.get(path)).status_code == 404
    assert (await bench.http.post("/oauth/register", json={})).status_code == 404


async def test_an_unknown_kind_has_no_address(bench):
    assert (await bench.http.get("/.well-known/oauth-protected-resource/channels/x")).status_code == 404
    assert (await bench.http.post("/channels/x", json={})).status_code == 404


# -------------------------------------------------------------- registration


@pytest.mark.parametrize(
    "uri", ["http://evil.example/cb", "javascript:alert(1)", "app://cb", "https://a.example/cb#x"]
)
async def test_a_redirect_is_https_or_this_computer(bench, uri):
    r = await App(bench.http, redirect_uris=[uri]).http.post(
        "/oauth/register",
        json={"redirect_uris": [uri], "token_endpoint_auth_method": "none"},
    )
    assert r.status_code == 400, r.text


async def test_a_local_client_may_register(bench):
    await App(bench.http, redirect_uris=["http://localhost:3118/callback"]).register()


async def test_registration_costs_something_to_repeat(bench):
    app = App(bench.http)
    oauth_server.oauth_server._registrations.clear()
    for _ in range(oauth_server.REGISTRATIONS_PER_HOUR):
        await app.register()
    r = await bench.http.post("/oauth/register", json=app.metadata)
    assert r.status_code == 429 and r.headers["retry-after"]


async def test_apps_nobody_allowed_are_dropped_and_the_others_stay(bench):
    stray = await App(bench.http).register()
    later = (datetime.now(UTC) + timedelta(days=8)).isoformat()
    await bench.db.prune_oauth(now=datetime.now(UTC).isoformat(), unapproved_before=later)
    assert await bench.db.get_oauth_client(stray["client_id"]) is None
    assert await bench.db.get_oauth_client(bench.apps[0].client["client_id"])
    for _ in range(3):
        await App(bench.http).register()
    await bench.db.drop_oldest_unapproved_clients(2)
    rows = await bench.db._all("SELECT COUNT(*) FROM oauth_clients WHERE approved_at IS NULL")
    assert rows[0][0] == 2


# ------------------------------------------------------------------- allowing


async def test_the_page_is_told_who_asks_and_where_the_answer_goes(bench, bearer):
    app = App(bench.http, client_name="Claude\n\n ")
    await app.register()
    r = await app.authorize()
    rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
    url = f"/api/oauth/requests/{rid}"
    assert (await bench.http.get(url)).status_code == 401, "only for somebody signed in"
    auth = {"Authorization": f"Bearer {bearer}"}
    asked = (await bench.http.get(url, headers=auth)).json()
    assert (asked["app"], asked["returns_to"]) == ("Claude", "claude.example")
    r = await bench.http.post(f"{url}/deny", headers=auth)
    back = parse_qs(urlsplit(r.json()["redirect"]).query)
    assert back["error"] == ["access_denied"] and back["state"] == ["the-state"]
    assert (await bench.http.get(url, headers=auth)).status_code == 404, "it was decided"


async def test_only_ones_own_agents_can_be_reached(bench):
    theirs = await deps.get_user_manager().issue_token(bench.other)
    app = App(bench.http)
    await app.register()
    r = await app.authorize()
    rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
    r = await bench.http.post(
        f"/api/oauth/requests/{rid}/allow",
        json={"agents": bench.reached},
        headers={"Authorization": f"Bearer {theirs}"},
    )
    assert r.status_code == 404
    r = await bench.http.post(
        f"/api/oauth/requests/{rid}/allow",
        json={"agents": []},
        headers={"Authorization": f"Bearer {theirs}"},
    )
    assert r.status_code == 400 and r.json()["detail"] == "Choose at least one Agent."


async def test_an_agents_own_bearer_cannot_let_an_app_in(bench):
    """It opens `/api` for its session; deciding who may reach the Agents is
    the person's."""
    from server.mcp_identity import mint

    app = App(bench.http)
    await app.register()
    r = await app.authorize()
    rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
    r = await bench.http.post(
        f"/api/oauth/requests/{rid}/allow",
        json={"agents": bench.reached},
        headers={"Authorization": f"Bearer {mint('some-session', user_id=bench.me)}"},
    )
    assert r.status_code == 401


async def test_a_request_that_cannot_go_back_is_shown_to_the_person(bench):
    app = App(bench.http)
    await app.register()
    for changes in ({"client_id": "<b>nobody</b>"}, {"redirect_uri": "https://evil.example/"}):
        r = await app.authorize(**changes)
        assert r.status_code == 400 and r.headers["content-type"].startswith("text/html")
        assert "<b>nobody" not in r.text
    r = await app.authorize(resource="https://elsewhere.example/mcp")
    assert r.status_code == 302 and "error=invalid_request" in r.headers["location"]


async def test_a_challenge_is_required(bench):
    app = App(bench.http)
    await app.register()
    r = await app.authorize(code_challenge=None)
    assert "error=invalid_request" in r.headers["location"]
    r = await app.authorize(code_challenge_method="plain")
    assert "error=invalid_request" in r.headers["location"]


# ------------------------------------------------------------------ the code


async def test_a_code_works_once_and_a_second_use_ends_what_it_gave(bench, bearer):
    app = App(bench.http)
    await app.register()
    code = await app.allowed(bearer, bench.reached)
    r = await app.exchange(code)
    app.tokens = r.json()
    assert await _works(app)
    _wrong(await app.exchange(code), "invalid_grant")
    assert not await _works(app), "a stolen code's tokens went on working"


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"code_verifier": "x" * 43}, "invalid_grant"),
        ({"redirect_uri": "https://claude.example/other"}, "invalid_grant"),
        ({"redirect_uri": ""}, "invalid_grant"),
        ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
        ({"grant_type": "password"}, "unsupported_grant_type"),
    ],
)
async def test_a_code_is_exchanged_only_as_it_was_asked_for(bench, bearer, changes, error):
    app = App(bench.http)
    await app.register()
    _wrong(await app.exchange(await app.allowed(bearer, bench.reached), **changes), error)


async def test_a_code_is_no_use_to_another_app_nor_after_its_time(bench, bearer, monkeypatch):
    app, thief = App(bench.http), App(bench.http)
    await app.register()
    await thief.register()
    code = await app.allowed(bearer, bench.reached)
    _wrong(await app.exchange(code, client_id=thief.client["client_id"]), "invalid_grant")
    monkeypatch.setattr(oauth_server, "CODE_SECONDS", -1)
    _wrong(await app.exchange(await app.allowed(bearer, bench.reached)), "invalid_grant")


async def test_an_app_with_a_secret_must_show_it(bench, bearer):
    for method in ("client_secret_post", "client_secret_basic"):
        app = App(bench.http, token_endpoint_auth_method=method)
        client = await app.register()
        row = await bench.db.get_oauth_client(client["client_id"])
        assert client["client_secret"] not in str(row), "the secret was kept in the clear"
        _wrong(await app.exchange(await app.allowed(bearer, bench.reached)), "invalid_client", 401)
        code = await app.allowed(bearer, bench.reached)
        _wrong(await app.exchange(code, client_secret="wrong"), "invalid_client", 401)
        # Not spent by somebody without the secret.
        assert (await app.exchange(code, client_secret=client["client_secret"])).status_code == 200


async def test_basic_authentication_needs_no_client_id_in_the_body(bench, bearer):
    app = App(bench.http, token_endpoint_auth_method="client_secret_basic")
    client = await app.register()
    code = await app.allowed(bearer, bench.reached)
    basic = base64.b64encode(f"{client['client_id']}:{client['client_secret']}".encode()).decode()
    r = await bench.http.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
            "code_verifier": app.verifier,
        },
        headers={"Authorization": f"Basic {basic}"},
    )
    assert r.status_code == 200, r.text


# --------------------------------------------------------------- the tokens


async def _refresh(app: App, token: str | None = None, **more):
    return await app.http.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": token or app.tokens["refresh_token"],
            "client_id": app.client["client_id"],
            **more,
        },
    )


async def test_a_public_apps_refresh_token_rotates_and_an_old_one_ends_it(bench, monkeypatch):
    app = bench.apps[0]
    first = app.tokens["refresh_token"]
    app.tokens = (await _refresh(app)).json()
    assert app.tokens["refresh_token"] != first
    assert await _works(app)
    # The answer may have been lost on the way: the old one still works a moment.
    assert (await _refresh(app, first)).status_code == 200
    monkeypatch.setattr(oauth_server, "ROTATION_GRACE_SECONDS", -1)
    _wrong(await _refresh(app, first), "invalid_grant")
    assert not await _works(app), "two held one token and both stayed in"


async def test_a_confidential_apps_refresh_token_stays(bench, bearer):
    app = App(bench.http, token_endpoint_auth_method="client_secret_post")
    client = await app.register()
    secret = {"client_secret": client["client_secret"]}
    app.tokens = (await app.exchange(await app.allowed(bearer, bench.reached), **secret)).json()
    r = await _refresh(app, **secret)
    assert r.json()["refresh_token"] == app.tokens["refresh_token"]
    _wrong(await _refresh(app), "invalid_client", 401)


async def test_a_refresh_token_is_no_use_to_another_app(bench):
    thief = App(bench.http)
    await thief.register()
    _wrong(await _refresh(thief, bench.apps[0].tokens["refresh_token"]), "invalid_grant")


async def test_tokens_run_out(bench, bearer, monkeypatch):
    monkeypatch.setattr(oauth_server, "ACCESS_SECONDS", -1)
    monkeypatch.setattr(oauth_server, "REFRESH_DAYS", -1)
    app = App(bench.http)
    await app.sign_in(bearer, bench.reached)
    r = await app.rpc("tools/list", {})
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    _wrong(await _refresh(app), "invalid_grant")


async def test_a_refresh_token_does_not_open_the_channel(bench):
    r = await bench.apps[0].rpc("tools/list", {}, bearer=bench.apps[0].tokens["refresh_token"])
    assert r.status_code == 401


async def test_a_token_is_for_this_address_alone(bench, monkeypatch):
    """The audience: a token made for another address of this server's, or for
    the same one under another name, is none of ours."""
    monkeypatch.setattr(public_url.settings, "public_base_url", "http://moved.test")
    assert not await _works(bench.apps[0])


async def test_without_a_setting_the_address_is_the_one_the_app_was_given(bench):
    """Nothing is configured here (nor is it in most installs): everything an
    app reads names the address it called, through the proxy in front."""
    proxied = {
        "X-Forwarded-Proto": "https, http",
        "X-Forwarded-Host": "octo.example",
        "Host": "127.0.0.1:8000",
    }
    r = await bench.http.post("/channels/mcp", headers=proxied)
    where = re.search('resource_metadata="(.+?)"', r.headers["www-authenticate"])[1]
    assert where == "https://octo.example/.well-known/oauth-protected-resource/channels/mcp"
    meta = (await bench.http.get(urlsplit(where).path, headers=proxied)).json()
    assert meta["resource"] == "https://octo.example/channels/mcp"
    assert meta["authorization_servers"] == ["https://octo.example"]
    server = (
        await bench.http.get("/.well-known/oauth-authorization-server", headers=proxied)
    ).json()
    assert server["token_endpoint"] == "https://octo.example/oauth/token"


async def test_signing_in_again_from_a_new_address_moves_the_links(bench):
    """A link is made later, with no request to read an address from, so the
    Channel remembers where its person is."""
    [row] = await bench.db.list_channels(user_id=bench.me)
    assert row["origin"] == BASE
    again = await bench.channels.signed_in(
        "mcp", app="Claude", host="claude.example", client_id=row["config"]["client_id"],
        agents=bench.reached, origin="https://new.example", user_id=bench.me,
    )
    assert again["id"] == row["id"]
    row = await bench.db.get_channel(row["id"], user_id=bench.me)
    assert links.session_link(row, "s1") == "https://new.example/?session=s1"
    assert links.drop_link(row, "t").startswith("https://new.example/channels/drop?")


async def test_revoking_either_token_ends_both(bench):
    app = bench.apps[0]
    r = await bench.http.post(
        "/oauth/revoke",
        data={"token": app.tokens["access_token"], "client_id": app.client["client_id"]},
    )
    assert r.status_code == 200
    assert not await _works(app)
    _wrong(await _refresh(app), "invalid_grant")


@pytest.mark.parametrize("how", ["password", "disabled", "disconnect"])
async def test_access_ends_at_once(bench, how):
    app, users = bench.apps[0], deps.get_user_manager()
    if how == "password":
        await users.set_password(bench.me, "another-password")
    elif how == "disabled":
        await users.set_disabled(bench.me, True)
    else:
        await bench.disconnect()
    assert not await _works(app)
    _wrong(await _refresh(app), "invalid_grant")


async def test_signing_in_again_is_the_same_channel(bench, bearer):
    app = bench.apps[0]
    await deps.get_user_manager().set_password(bench.me, "another-password")
    assert await bench.db.signed_in_channels(datetime.now(UTC).isoformat()) == set()
    bearer = await deps.get_user_manager().issue_token(bench.me)
    app.tokens = (await app.exchange(await app.allowed(bearer, bench.reached))).json()
    assert await _works(app)
    rows = await bench.db.list_channels(user_id=bench.me)
    assert [r["id"] for r in rows] == [bench.connections[0][0]]


async def test_an_app_that_registers_again_has_the_channel_it_had(bench, bearer):
    """Removed in the app and added back, it is a new client to OAuth. Its
    person sees one Channel, with the name they gave it."""
    channel = bench.channel["id"]
    await bench.channels.update_channel(
        channel, name="My phone", agents=bench.reached, user_id=bench.me
    )
    again = App(bench.http)
    await again.register()
    r = await again.authorize()
    rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
    asked = (
        await bench.http.get(
            f"/api/oauth/requests/{rid}", headers={"Authorization": f"Bearer {bearer}"}
        )
    ).json()
    assert (asked["channel"], asked["agents"]) == ("My phone", bench.reached)
    await again.sign_in(bearer, [bench.agents["Quinn"]])
    [row] = await bench.db.list_channels(user_id=bench.me)
    assert (row["id"], row["name"], row["agents"]) == (channel, "My phone", [bench.agents["Quinn"]])

    # Both machines are in, and one signing out leaves the other.
    assert await _works(bench.apps[0]) and await _works(again)
    await bench.http.post(
        "/oauth/revoke",
        data={"token": again.tokens["refresh_token"], "client_id": again.client["client_id"]},
    )
    assert await _works(bench.apps[0]) and not await _works(again)


async def test_a_name_alone_does_not_open_another_apps_channel(bench, bearer):
    elsewhere = "https://not-claude.example/callback"
    impostor = App(bench.http, redirect_uris=[elsewhere])
    await impostor.register()
    r = await impostor.authorize(redirect_uri=elsewhere)
    rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
    asked = (
        await bench.http.get(
            f"/api/oauth/requests/{rid}", headers={"Authorization": f"Bearer {bearer}"}
        )
    ).json()
    assert (asked["channel"], asked["agents"]) == (None, [])
    row = await bench.channels.signed_in(
        "mcp", app=asked["app"], host=asked["returns_to"],
        client_id=impostor.client["client_id"], agents=bench.reached, origin=BASE, user_id=bench.me,
    )
    assert row["id"] != bench.channel["id"] and row["name"] == asked["app"]


async def test_nothing_that_opens_anything_is_kept_in_the_clear(bench):
    app = bench.apps[0]
    rows = await bench.db._all("SELECT * FROM oauth_tokens")
    assert rows
    for token in (app.tokens["access_token"], app.tokens["refresh_token"]):
        assert token not in str([tuple(r) for r in rows])
