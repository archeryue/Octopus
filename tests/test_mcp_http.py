"""The MCP namespaces, served in-process instead of spawned.

Each namespace used to be a subprocess per session: 7 per session at ~39 MB
PSS, ~85% of Octopus's own memory, ~247 ms of import cost each on the
session-start path (polish-2026-09.md §4 B1). Served over streamable-HTTP from
this app, nothing is spawned.

Two properties are load-bearing and easy to break, so they are pinned here:
the tool NAME must not move (both CLIs build `mcp__<key>__<tool>` from the
config key, so a key change silently invalidates every prompt that documents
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


class TestMountedNamespaces:
    def test_every_namespace_is_mounted(self):
        from server.main import _mcp_mounts

        for name in (
            "bg",
            "ask",
            "ask_agent",
            "schedule",
            "apps",
            "artifacts",
            "github",
            "gmail",
            "custom",
        ):
            assert mcp_http.mount_path(name) in _mcp_mounts

    def test_connectors_share_a_mount_per_kind(self):
        """One module serves every installation of a kind, so the URL is
        per-kind while the config key stays per-installation."""
        assert mcp_http.mount_path("gmail") == "/mcp/gmail"


class TestAssemblyEmitsHttpEntries:
    def test_a_session_gets_http_entries(self):
        entries = assembly.select_mcp_servers(None, [], {}, session_id="s-1", user_id=None)
        assert entries, "expected the builtin namespaces"
        assert all(e.is_http for e in entries)
        assert all(e.url.endswith("/mcp") for e in entries)
        assert all(not e.command for e in entries), "nothing should be spawned"

    def test_the_key_is_unchanged_so_tool_names_do_not_move(self):
        """`mcp__bg__run` must stay `mcp__bg__run`. The key is what both CLIs
        build the tool name from."""
        entries = assembly.select_mcp_servers(["bg", "ask"], [], {}, session_id="s-1", user_id=None)
        assert {e.key for e in entries} == {"bg", "ask"}

    def test_each_entry_carries_its_own_session_scope(self):
        entries = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-9", user_id=None)
        assert _claim(verify(entries[0].credential)) == ("s-9", None, None)

    def test_two_sessions_get_distinguishable_entries(self):
        a = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-a", user_id=None)[0]
        b = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-b", user_id=None)[0]
        assert a.url == b.url, "same mount"
        assert a.credential != b.credential, "different scope"

    def test_an_agents_selection_is_respected(self):
        entries = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1", user_id=None)
        assert [e.key for e in entries] == ["bg"]

    def test_without_a_session_it_falls_back_to_stdio(self):
        """`build_argv` inspects argv without a session; there is nothing to
        scope a bearer to, so those entries stay spawnable."""
        entries = assembly.select_mcp_servers(["bg"], [], {"X": "1"}, user_id=None)
        assert entries and not entries[0].is_http
        assert entries[0].command


class TestRendering:
    def test_claude_renders_http_with_the_bearer_inline(self):
        from server.harness import claude_code

        e = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1", user_id=None)[0]
        rendered = claude_code._mcp_entry(e)
        assert rendered["type"] == "http"
        assert rendered["url"] == e.url
        assert rendered["headers"]["Authorization"] == f"Bearer {e.credential}"
        assert "command" not in rendered

    def test_codex_renders_a_url_and_an_env_var_name(self):
        """Codex cannot take an arbitrary header — `--env` is stdio-only there —
        so it gets the URL plus the NAME of a var to read the bearer from."""
        from server.harness import codex

        e = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1", user_id=None)[0]
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        args = codex._mcp_config_args(ctx)
        flat = " ".join(args)
        assert "mcp_servers.bg.url=" in flat
        assert "mcp_servers.bg.bearer_token_env_var=" in flat
        assert "OCTOPUS_MCP_BEARER_BG" in flat
        assert "mcp_servers.bg.command=" not in flat, "nothing is spawned"

    def test_codex_puts_the_bearer_in_the_turn_env(self):
        from server.harness import codex

        e = assembly.select_mcp_servers(["bg"], [], {}, session_id="s-1", user_id=None)[0]
        ctx = type("Ctx", (), {"mcp_servers": [e]})()
        env: dict[str, str] = {}
        codex._apply_mcp_bearers(env, ctx)
        assert env["OCTOPUS_MCP_BEARER_BG"] == e.credential


class TestServedToolCalls:
    """A tool call over the real transport, which is where B1's one defect was.

    Nothing else in the suite drives a mounted namespace end to end: the tool
    bodies are unit-tested by calling them directly, and the argv tests stop at
    the config. Both pass while every actual call fails, which is exactly what
    happened — FastMCP runs a `def` tool on the event loop, and every body here
    makes a blocking HTTP call back into this same process, so each call
    deadlocked for its own 15-second timeout and answered "failed to reach
    Octopus". These tests are the missing middle.
    """

    @pytest.mark.asyncio
    async def test_a_sync_tool_answers_over_http(self):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from server.config import settings
        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        api = await start_callback_api(schedules_routes.session_router)
        original_port = settings.port
        settings.port = api.port
        try:
            url = f"http://127.0.0.1:{api.port}/mcp/schedule/mcp"
            # The bearer is how a call says which session it belongs to
            # (mcp_identity); the timeout is what makes a regression fail here
            # rather than hang the suite — a tool that deadlocks the loop cannot
            # finish inside it.
            client = httpx.AsyncClient(
                headers={"Authorization": f"Bearer {mint('no-such-session')}"},
                timeout=15,
            )
            async with streamable_http_client(url, http_client=client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    assert {t.name for t in listed.tools} == {
                        "create",
                        "list",
                        "update",
                        "delete",
                    }
                    result = await session.call_tool("list", {})
            answer = result.content[0].text  # type: ignore[union-attr]
        finally:
            settings.port = original_port
            await api.stop()

        # The tool reached the REST route and relayed its answer. "failed to
        # reach Octopus … timed out" here means the loop was starved by the
        # tool's own blocking call — the bug this pins.
        assert "not found" in answer
        assert "failed to reach Octopus" not in answer

    @pytest.mark.asyncio
    async def test_every_namespace_serves_its_tools_off_the_loop(self):
        """No `def` body is left dispatching on the event loop.

        Checked per namespace rather than for one, because a new tool module
        would otherwise reintroduce the deadlock for its own namespace only.
        """
        for name, server in mcp_http.build_servers(fresh=True).items():
            tools = server._tool_manager._tools
            if name == "actions":
                # Every tool is data, listed and dispatched per call by its
                # own async `list_tools` / `call_tool` (endlexapi-connector.md
                # §4) — nothing registered, so nothing to run on the loop.
                assert not tools
                assert type(server).call_tool is not type(server).__mro__[1].call_tool
                continue
            assert tools, f"{name} registered no tools"
            for tool_name, tool in tools.items():
                assert tool.is_async, f"mcp__{name}__{tool_name} runs on the loop"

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

        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        for round_ in range(2):
            if round_:
                AppStatus.should_exit = True
            api = await start_callback_api(schedules_routes.session_router)
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    reply = await client.post(
                        f"http://127.0.0.1:{api.port}/mcp/bg/mcp",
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
    async def test_a_400_is_logged_with_the_sdks_reason(self, caplog):
        """The Monitor only records the status; the reason is in the body.

        Every CLI start draws one 400 per namespace, and without the SDK's
        message and the headers its 400 branches check, the cause can't be
        told apart from the next request, which succeeds.
        """
        import logging

        import httpx

        from server.routers import schedules as schedules_routes
        from tests.callback_api import start_callback_api

        api = await start_callback_api(schedules_routes.session_router)
        try:
            with caplog.at_level(logging.INFO, logger="server.mcp_http"):
                async with httpx.AsyncClient(timeout=10) as client:
                    reply = await client.post(
                        f"http://127.0.0.1:{api.port}/mcp/bg/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={
                            "Authorization": f"Bearer {mint('s-1')}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                    )
        finally:
            await api.stop()
        assert reply.status_code == 400
        logged = [r.getMessage() for r in caplog.records if "-> 400" in r.getMessage()]
        assert len(logged) == 1
        assert "mcp/bg: POST -> 400" in logged[0]
        assert "Missing session ID" in logged[0]
        assert "mcp-session-id=absent" in logged[0]
