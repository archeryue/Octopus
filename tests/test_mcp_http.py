"""The connector MCP namespaces, served in-process instead of spawned.

Each namespace used to be a subprocess per session: 7 per session at ~39 MB
PSS, ~85% of Octopus's own memory, ~247 ms of import cost each on the
session-start path (polish-2026-09.md §4 B1). Served over streamable-HTTP from
this app, nothing is spawned. Since octo step 4 (octo-cli.md §8) the only MCP
namespaces are the connectors': Octopus's own features are `octox` commands.

Two properties are load-bearing and easy to break, so they are pinned here:
the tool NAME must not move (both CLIs build `mcp__<key>__<tool>` from the
config key, so a key change silently invalidates every prompt that names
them), and one session's bearer must not resolve as another's.
"""

from __future__ import annotations

import pytest

from server import mcp_http
from server.harness import assembly
from server.mcp_identity import mint, verify


def _claim(scope):
    """What a bearer claims — session, installation, owner — without its
    expiry, which is minted fresh each time."""
    return None if scope is None else (scope.session_id, scope.installation_id, scope.user_id)


class TestIdentity:
    def test_a_bearer_round_trips_to_its_scope(self):
        assert _claim(verify(mint("sess-a"))) == ("sess-a", None, None)

    def test_an_installation_rides_along(self):
        assert _claim(verify(mint("sess-a", "inst-1"))) == ("sess-a", "inst-1", None)

    def test_one_sessions_bearer_is_not_anothers(self):
        a, b = mint("sess-a"), mint("sess-b")
        assert a != b
        assert verify(a).session_id == "sess-a"
        assert verify(b).session_id == "sess-b"

    def test_a_tampered_bearer_proves_nothing(self):
        good = mint("sess-a")
        flipped = good[:-1] + ("0" if good[-1] != "0" else "1")
        assert verify(flipped) is None

    def test_a_relabelled_bearer_proves_nothing(self):
        """Swapping the session in the clear part must not survive: the
        signature covers it, so the claim no longer verifies."""
        good = mint("sess-a")
        _, install, user, expires, sig = good.split(".")
        assert verify(f"sess-b.{install}.{user}.{expires}.{sig}") is None

    def test_the_owner_cannot_be_edited_either(self):
        """The bearer carries whose call this is (multi-tenancy.md §7), so the
        signature has to cover that too — otherwise a tool call could be
        relabelled as another account's and the scope would agree."""
        good = mint("sess-a", None, "user-1")
        session, install, _user, expires, sig = good.split(".")
        assert verify(f"{session}.{install}.user-2.{expires}.{sig}") is None
        # And the honest one still verifies, with the owner intact.
        scope = verify(good)
        assert scope is not None and scope.user_id == "user-1"

    @pytest.mark.parametrize("bad", [None, "", "nope", "a.b", "a.b.c", "a.b.c.d.e"])
    def test_malformed_bearers_are_refused(self, bad):
        assert verify(bad) is None


class _Gmail:
    kind = "gmail"
    mcp_namespace = "gmail"

    def mcp_key(self, inst):
        return f"gmail_{inst.id}"


def _inst(iid: str):
    return type("Inst", (), {"id": iid})()


def _entries(session_id: str | None, *ids: str):
    return assembly.select_mcp_servers(
        [(_Gmail(), _inst(i)) for i in ids], session_id, user_id=None
    )


class TestMountedNamespaces:
    def test_only_the_connector_namespaces_are_mounted(self):
        """Octopus's own namespaces (bg, ask, ask_agent, schedule, apps,
        artifacts) are gone: what they did is `octox` (octo-cli.md §8). A mount
        left behind would serve tools no prompt describes."""
        from server.main import _mcp_mounts

        assert sorted(_mcp_mounts) == sorted(
            mcp_http.mount_path(n) for n in ("github", "gmail", "remote", "actions")
        )
        for retired in ("bg", "ask", "ask_agent", "schedule", "apps", "artifacts"):
            assert mcp_http.mount_path(retired) not in _mcp_mounts

    def test_the_retired_modules_are_gone(self):
        import importlib

        for retired in ("bg", "ask", "ask_agent", "schedule", "apps", "artifacts"):
            with pytest.raises(ModuleNotFoundError):
                importlib.import_module(f"server.mcp_servers.{retired}")

    def test_connectors_share_a_mount_per_kind(self):
        """One module serves every installation of a kind, so the URL is
        per-kind while the config key stays per-installation."""
        assert mcp_http.mount_path("gmail") == "/mcp/gmail"


class TestAssemblyEmitsHttpEntries:
    def test_a_session_gets_http_entries(self):
        entries = _entries("s-1", "a1", "a2")
        assert len(entries) == 2
        assert all(e.url.endswith("/mcp/gmail/mcp") for e in entries)
        assert all(e.credential for e in entries)

    def test_the_key_is_per_installation_so_tool_names_do_not_move(self):
        """`mcp__gmail_a1__search` must stay that. The key is what both CLIs
        build the tool name from."""
        assert [e.key for e in _entries("s-1", "a1", "a2")] == ["gmail_a1", "gmail_a2"]

    def test_each_entry_carries_its_own_session_and_installation(self):
        (entry,) = _entries("s-9", "a1")
        assert _claim(verify(entry.credential)) == ("s-9", "a1", None)

    def test_two_sessions_get_distinguishable_entries(self):
        (a,) = _entries("s-a", "a1")
        (b,) = _entries("s-b", "a1")
        assert a.url == b.url, "same mount"
        assert a.credential != b.credential, "different scope"

    def test_without_a_session_there_are_none(self):
        """`build_argv` inspects argv without a session; there is nothing to
        scope a bearer to, and nothing is spawned in its place."""
        assert _entries(None, "a1") == []


class TestRendering:
    def test_claude_renders_http_with_the_bearer_inline(self):
        from server.harness import claude_code

        (e,) = _entries("s-1", "a1")
        rendered = claude_code._mcp_entry(e)
        assert rendered["type"] == "http"
        assert rendered["url"] == e.url
        assert rendered["headers"]["Authorization"] == f"Bearer {e.credential}"
        assert "command" not in rendered

    def test_codex_renders_a_url_and_an_env_var_name(self):
        """Codex cannot take an arbitrary header — `--env` is stdio-only there —
        so it gets the URL plus the NAME of a var to read the bearer from."""
        from server.harness import codex

        (e,) = _entries("s-1", "a1")
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        flat = " ".join(codex._mcp_config_args(ctx))
        assert "mcp_servers.gmail_a1.url=" in flat
        assert "mcp_servers.gmail_a1.bearer_token_env_var=" in flat
        assert "OCTOPUS_MCP_BEARER_GMAIL_A1" in flat
        assert "mcp_servers.gmail_a1.command=" not in flat, "nothing is spawned"

    def test_codex_puts_the_bearer_in_the_turn_env(self):
        from server.harness import codex

        (e,) = _entries("s-1", "a1")
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        env: dict[str, str] = {}
        codex._apply_mcp_bearers(env, ctx)
        assert env["OCTOPUS_MCP_BEARER_GMAIL_A1"] == e.credential


class TestServedToolCalls:
    """A tool call over the real transport, which is where B1's one defect was.

    Nothing else in the suite drives a mounted namespace end to end: the tool
    bodies are unit-tested by calling them directly, and the argv tests stop at
    the config. Both pass while every actual call fails, which is exactly what
    happened — the SDK ran a `def` tool on the event loop, and every body here
    makes a blocking HTTP call back into this same process, so each call
    deadlocked for its own 15-second timeout and answered "failed to reach
    Octopus". These tests are the missing middle.
    """

    @pytest.mark.asyncio
    async def test_a_sync_tool_answers_over_http(self):
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from server.config import settings
        from server.connector_manager import ConnectorManager
        from server.database import Database
        from server.routers import connectors as connectors_routes
        from tests.callback_api import start_callback_api

        db = Database(":memory:")
        await db.initialize()
        connectors_routes.set_manager(ConnectorManager(db))
        api = await start_callback_api(connectors_routes.router)
        original_port = settings.port
        settings.port = api.port
        try:
            url = f"http://127.0.0.1:{api.port}/mcp/github/mcp"
            # The bearer is how a call says which session it belongs to
            # (mcp_identity); the timeout is what makes a regression fail here
            # rather than hang the suite — a tool that deadlocks the loop cannot
            # finish inside it.
            client = httpx2.AsyncClient(
                headers={
                    "Authorization": f"Bearer {mint('no-such-session', 'no-such-inst')}"
                },
                timeout=15,
            )
            async with streamable_http_client(url, http_client=client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    assert "list_repos" in {t.name for t in listed.tools}
                    result = await session.call_tool("list_repos", {})
            answer = result.content[0].text  # type: ignore[union-attr]
        finally:
            settings.port = original_port
            await api.stop()
            await db.close()

        # The tool reached the token route and relayed its refusal: there is no
        # such installation. "temporarily unavailable" here means its blocking
        # call back into this process timed out — the loop was starved by the
        # tool itself, the bug this pins.
        assert answer == "Error: connector unavailable — reconnect it in Octopus."

    @pytest.mark.asyncio
    async def test_every_namespace_serves_its_tools_off_the_loop(self):
        """No `def` body is dispatched on the event loop, and each still finds
        whose call it is.

        The SDK does this since 2.0 and Octopus no longer does it itself, so
        what is pinned is the SDK's behaviour, on every tool each namespace
        registers — asked through the tool's own dispatch, with a body that
        says where it ran.
        """
        import threading

        from server.mcp_identity import (
            current_scope,
            reset_current_scope,
            set_current_scope,
        )

        loop_thread = threading.get_ident()
        for name, server in mcp_http.build_servers(fresh=True).items():
            tools = server._tool_manager._tools
            if name in ("actions", "remote"):
                # Every tool is data, listed and dispatched per call by its
                # own async `list_tools` / `call_tool` (endlexapi-connector.md
                # §4, mcp-apps-host.md §4) — nothing registered, so nothing to run on the loop.
                assert not tools
                assert type(server).call_tool is not type(server).__mro__[1].call_tool
                continue
            assert tools, f"{name} registered no tools"
            for tool_name, tool in tools.items():
                assert not tool.is_async, f"mcp__{name}__{tool_name}: its body blocks"
                token = set_current_scope(verify(mint("s-7")))
                try:
                    ran_on, scope = await tool.fn_metadata.call_fn(
                        lambda **_: (threading.get_ident(), current_scope()), tool.is_async, {}
                    )
                finally:
                    reset_current_scope(token)
                assert ran_on != loop_thread, f"mcp__{name}__{tool_name} runs on the loop"
                assert scope is not None and scope.session_id == "s-7"

    @pytest.mark.asyncio
    async def test_a_second_host_in_the_process_still_serves(self):
        """Stopping one host must not take the transport down with it.

        `sse_starlette` decides whether to cut an SSE stream short from a
        process-global class attribute that latches on the first uvicorn server
        to stop, and every MCP response is an SSE stream — so a suite that
        stands hosts up and tears them down used to poison itself: the second
        host answered HTTP 200 and then a truncated body, on every namespace,
        for the rest of the process. Under a real CLI that reads as a turn in
        which the model had no tools, which is a long way from the cause.

        Two hosts in sequence, both asked for a complete answer, with the
        latch set between them by hand. Setting it is not cheating: it is
        precisely what sse_starlette's own watcher does within half a second of
        the first host stopping. Doing it here rather than waiting for the tick
        is what makes this test fail on a regression every time instead of
        whenever the timing lines up.
        """
        import httpx
        from sse_starlette.sse import AppStatus

        from tests.callback_api import start_callback_api

        for round_ in range(2):
            if round_:
                AppStatus.should_exit = True
            api = await start_callback_api()
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    reply = await client.post(
                        f"http://127.0.0.1:{api.port}/mcp/github/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "t", "version": "1"},
                            },
                        },
                        headers={
                            "Authorization": f"Bearer {mint('s-1')}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                    )
                assert reply.status_code == 200, (round_, reply.status_code)
                assert b"serverInfo" in reply.content, (round_, reply.content)
            finally:
                await api.stop()
            # And a stopped host leaves the process able to serve, which is the
            # contract the rest of the real-CLI tier rests on.
            assert AppStatus.should_exit is False

    @pytest.mark.asyncio
    async def test_both_openings_reach_the_tools(self):
        """Claude Code and agy open with `server/discover` (revision
        2026-07-28) and go on without `initialize` when it is answered; Codex
        opens with `initialize`. Neither is asked to keep a session: the next
        request is served on its own, which is also what lets a turn go quiet
        for longer than any session would be kept."""
        import httpx

        from tests.callback_api import start_callback_api

        revision = "2026-07-28"
        meta = {
            "io.modelcontextprotocol/protocolVersion": revision,
            "io.modelcontextprotocol/clientInfo": {"name": "agy", "version": "1.5.27"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        auth = {
            "Authorization": f"Bearer {mint('s-1')}",
            "Accept": "application/json, text/event-stream",
        }
        api = await start_callback_api()
        url = f"http://127.0.0.1:{api.port}/mcp/github/mcp"

        async def rpc(client, method, params, headers):
            return await client.post(
                url,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers={**auth, **headers},
            )

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                modern = {"mcp-protocol-version": revision}
                found = await rpc(
                    client, "server/discover", {"_meta": meta},
                    {**modern, "mcp-method": "server/discover"},
                )
                modern_list = await rpc(
                    client, "tools/list", {"_meta": meta}, {**modern, "mcp-method": "tools/list"}
                )
                # A discover without the revision's own headers is not an error
                # to stop at: it is refused as JSON-RPC, and the client initializes.
                bare = await rpc(client, "server/discover", {}, {})
                init = await rpc(
                    client, "initialize",
                    {"protocolVersion": "2025-06-18", "capabilities": {},
                     "clientInfo": {"name": "codex", "version": "0.164.0"}},
                    {},
                )
                legacy_list = await rpc(
                    client, "tools/list", {}, {"mcp-protocol-version": "2025-06-18"}
                )
        finally:
            await api.stop()
        assert found.status_code == 200 and found.json()["result"]["supportedVersions"] == [revision]
        assert bare.status_code == 200 and "-32601" in bare.text
        assert "serverInfo" in init.text and "mcp-session-id" not in init.headers
        for listed in (modern_list, legacy_list):
            assert listed.status_code == 200 and "list_repos" in listed.text

    @pytest.mark.asyncio
    async def test_no_stream_outlives_a_call(self):
        """Nothing is pushed from a namespace, so none opens a stream to wait on
        and none offers one: held open, it would keep a release waiting."""
        import httpx
        from mcp import Client

        from tests.callback_api import start_callback_api

        servers = mcp_http.build_servers(fresh=True)
        for name, server in servers.items():
            async with Client(server) as client:
                tools = client.server_capabilities.tools
                assert tools is not None and not tools.list_changed, name
        api = await start_callback_api()
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                for name in servers:
                    for method in ("GET", "DELETE"):
                        r = await http.request(method, f"http://127.0.0.1:{api.port}/mcp/{name}/mcp")
                        assert r.status_code == 405, (name, method)
        finally:
            await api.stop()
