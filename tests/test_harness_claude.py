"""Phase 2: the CLAUDE_CODE profile is a faithful port of the legacy
ClaudeCodeBackend — turn argv (asserted *equal* to the old backend's
build_args), event normalization, and the one-shot call.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.capabilities import CAPABILITIES
from server.harness import assembly, get_harness
from server.harness.claude_code import (
    _SHELL_NOTE,
    ClaudeEventParser,
    build_oneshot_argv,
    build_turn_argv,
    parse_oneshot_stdout,
)
from server.harness.events import HarnessCredential, HarnessOneshotError
from server.harness.octo_guide import render_octo_guide
from server.harness.profile import McpServerEntry, OneShotContext, TurnContext


def _assemble_ctx(
    *, prompt, wd, resume, credential, model=None, capabilities=CAPABILITIES,
    tool_allow=None, tool_deny=None, persona=None, mcp_servers=(),
) -> TurnContext:
    abs_wd = str(Path(wd).resolve())
    guide = render_octo_guide(capabilities, shell_note=_SHELL_NOTE)
    sysp = assembly.compose_system_prompt(persona, guide, [])
    return TurnContext(
        prompt=prompt, working_dir=abs_wd, resume_id=resume, system_prompt=sysp,
        model=model, tool_allow=tool_allow, tool_deny=tool_deny,
        mcp_servers=list(mcp_servers), credential=credential,
    )


GITHUB = McpServerEntry(key="github_ab12", url="http://127.0.0.1:8000/mcp/github/mcp", credential="bearer-1")


def test_turn_argv_full_config(tmp_path):
    """A rich config renders the expected `claude --print` command (VM0 shape)
    + the oauth credential env. (The faithful-port-vs-legacy equivalence was
    proven during the migration; this is the standing snapshot.)"""
    ctx = _assemble_ctx(
        prompt="hello", wd=str(tmp_path), resume="resume-1",
        credential=HarnessCredential(backend="claude-code", auth_type="oauth", secret="tok-xyz"),
        model="claude-opus-4-7", mcp_servers=[GITHUB],
        tool_allow=["Read", "Glob"], tool_deny=["Write"], persona="PERSONA",
    )
    argv, kw = build_turn_argv(ctx)

    assert argv[0] == "claude"
    assert {"--print", "--output-format=stream-json", "--verbose",
            "--dangerously-skip-permissions",
            # Token deltas: without this the UI can't paint until a block is
            # finished (inline-steering.md §3).
            "--include-partial-messages"} <= set(argv)
    assert argv[argv.index("--model") + 1] == "claude-opus-4-7"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Glob"
    assert argv[argv.index("--disallowedTools") + 1] == "AskUserQuestion,Write"
    assert argv[argv.index("--resume") + 1] == "resume-1"
    # The prompt is NOT in argv under STREAM_JSON — it's written to stdin as a
    # JSON frame, which is the same channel a mid-turn steer will use
    # (inline-steering.md §6).
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "hello" not in argv
    assert "--" not in argv
    cfg = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]
    # Connectors only: Octopus's own interface is `octox`, not MCP.
    assert cfg == {
        "github_ab12": {
            "type": "http",
            "url": "http://127.0.0.1:8000/mcp/github/mcp",
            "headers": {"Authorization": "Bearer bearer-1"},
        }
    }
    # …and nothing the host has configured for itself: an agent's tool surface
    # is exactly what Octopus gave it, or the per-agent MCP toggles are a lie
    # (and every turn pays for handshakes nobody asked for).
    assert "--strict-mcp-config" in argv
    ap = argv[argv.index("--append-system-prompt") + 1]
    assert ap.startswith("PERSONA") and "== Octopus: the `octox` command ==" in ap
    # Claude's word on its own Bash tool rides in the bg section.
    assert "Claude Code backgrounds a long Bash command" in ap
    assert kw["cwd"] == str(tmp_path)
    assert kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-xyz"


def test_turn_argv_api_key_and_minimal(tmp_path):
    ctx = _assemble_ctx(
        prompt="p", wd=str(tmp_path), resume=None,
        credential=HarnessCredential(backend="claude-code", auth_type="api_key", secret="sk-ant-1"),
    )
    argv, kw = build_turn_argv(ctx)
    assert argv[0] == "claude"
    assert argv[-2:] == ["--input-format", "stream-json"]
    assert "p" not in argv  # the prompt goes to stdin, not argv
    # No connectors: an empty, strict MCP config.
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert "--resume" not in argv  # no resume id
    assert "--allowedTools" not in argv  # no allow list
    assert kw["env"]["ANTHROPIC_API_KEY"] == "sk-ant-1"
    # AskUserQuestion is always disabled: the model asks with `octox ask`.
    di = argv.index("--disallowedTools")
    assert argv[di + 1] == "AskUserQuestion"


# --------------------------------------------------------------------------- #
# Streamed token deltas (inline-steering.md §4 S1)
# --------------------------------------------------------------------------- #


def _delta(text):
    """One `content_block_delta` envelope, exactly as the CLI emits it."""
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
    }


def test_text_deltas_become_text_delta_events():
    p = ClaudeEventParser()
    out = p.parse(_delta("hel"))
    assert [(e.type, e.content) for e in out.events] == [("text_delta", "hel")]


def test_stream_envelope_frames_carry_nothing():
    """Only content_block_delta has new characters; the rest of the streaming
    envelope describes structure the completed `assistant` event already gives
    us, so it must not produce events."""
    p = ClaudeEventParser()
    for frame in (
        "message_start",
        "content_block_start",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ):
        assert p.parse({"type": "stream_event", "event": {"type": frame}}).events == []


def test_thinking_deltas_are_not_streamed():
    """Thinking is persisted but never broadcast, so streaming it would put
    text on screen that the finished turn then hides."""
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "hmm"},
            },
        }
    )
    assert out.events == []


def test_empty_delta_is_dropped():
    p = ClaudeEventParser()
    assert p.parse(_delta("")).events == []


def test_deltas_do_not_end_the_stream():
    """A delta must never look terminal — the turn is still running."""
    p = ClaudeEventParser()
    assert p.parse(_delta("x")).end_of_stream is False


# --------------------------------------------------------------------------- #
# Event normalization
# --------------------------------------------------------------------------- #


def test_parser_full_turn():
    p = ClaudeEventParser()

    out = p.parse({"type": "system", "subtype": "init", "session_id": "abc"})
    assert [e.type for e in out.events] == ["session_started"]
    assert out.events[0].session_id == "abc"
    assert out.end_of_stream is False

    out = p.parse(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "text", "text": "   "},  # whitespace-only: skipped
                    {"type": "thinking", "thinking": "hmm"},
                    {"type": "tool_use", "name": "Read", "input": {"file": "x"}, "id": "t1"},
                ]
            },
        }
    )
    assert [e.type for e in out.events] == ["text", "thinking", "tool_use"]
    assert out.events[2].tool_name == "Read" and out.events[2].tool_use_id == "t1"

    out = p.parse(
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False}]},
        }
    )
    assert out.events[0].type == "tool_result" and out.events[0].content == "ok"

    out = p.parse({"type": "result", "total_cost_usd": 0.01, "num_turns": 2})
    assert out.end_of_stream is True
    assert out.events[0].type == "result"
    assert out.events[0].session_id == "abc"  # falls back to captured init id
    assert out.events[0].cost == 0.01


def test_parser_ignores_control_and_unknown():
    p = ClaudeEventParser()
    for kind in ("control_request", "control_response", "rate_limit_event", "stream_event", "mystery"):
        assert p.parse({"type": kind}).events == []


def test_parser_api_retry_401_is_a_fatal_auth_error():
    """The CLI retries a rejected credential 10 times with exponential
    backoff — ~10 minutes of nothing. Cut it short: a 401 retry becomes an
    auth error that ends the stream, so the session manager's reactive
    auth-expiry path fires instead of the idle watchdog
    (harness-credential-reauth.md §4)."""
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "system",
            "subtype": "api_retry",
            "attempt": 1,
            "max_retries": 10,
            "retry_delay_ms": 564,
            "error_status": 401,
            "error": "authentication_failed",
        }
    )
    assert [e.type for e in out.events] == ["error"]
    assert out.events[0].is_error is True
    assert out.end_of_stream is True
    # The wording has to match the backend's auth patterns, or the session
    # manager would treat it as a generic failure and respawn.
    assert get_harness("claude-code").is_auth_error(out.events[0].content)


def test_parser_api_retry_transient_stays_quiet():
    """429/5xx retries are the CLI's own business — it recovers most of the
    time, and the terminal failure (if any) falls through to the
    transient-retry path. Surfacing them would spam the transcript."""
    p = ClaudeEventParser()
    for status, reason in ((429, "rate_limit_error"), (500, "api_error"), (529, "overloaded_error")):
        out = p.parse(
            {"type": "system", "subtype": "api_retry", "error_status": status, "error": reason}
        )
        assert out.events == []
        assert out.end_of_stream is False


# --------------------------------------------------------------------------- #
# One-shot
# --------------------------------------------------------------------------- #


def test_oneshot_argv_and_parse(tmp_path):
    argv, kw = build_oneshot_argv(
        OneShotContext(
            prompt="parse this", model="claude-opus-4-7",
            credential=HarnessCredential(backend="claude-code", auth_type="api_key", secret="sk-1"),
            working_dir=str(tmp_path),
        )
    )
    assert argv == ["claude", "--print", "--output-format=json", "--model", "claude-opus-4-7", "--", "parse this"]
    assert kw["cwd"] == str(tmp_path)
    assert kw["env"]["ANTHROPIC_API_KEY"] == "sk-1"

    assert parse_oneshot_stdout('{"result":"the answer"}') == "the answer"
    assert parse_oneshot_stdout('{"result":""}') == ""
    with pytest.raises(HarnessOneshotError) as ei:
        parse_oneshot_stdout("not json")
    assert ei.value.code == "bad_output"


def test_a_namespace_that_failed_to_connect_is_logged(caplog):
    """The init event lists every MCP server with its status, and a namespace
    that failed to connect used to leave no trace on our side — the only
    evidence was the model saying the tool was unavailable, in prose, inside its
    reply. These namespaces are served by this very process, so a connection
    failure is ours to know about."""
    p = ClaudeEventParser()
    with caplog.at_level("WARNING"):
        out = p.parse(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "abc",
                "mcp_servers": [
                    {"name": "bg", "status": "connected"},
                    {"name": "ask", "status": "failed"},
                    {"name": "schedule", "status": "needs-auth"},
                ],
            }
        )
    # Still the session_started event; the log is additional, not instead.
    assert [e.type for e in out.events] == ["session_started"]
    assert "ask=failed" in caplog.text
    assert "schedule=needs-auth" in caplog.text
    assert "bg" not in caplog.text.split("not connected:")[-1]


def test_all_namespaces_connected_logs_nothing(caplog):
    p = ClaudeEventParser()
    with caplog.at_level("WARNING"):
        p.parse(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "abc",
                "mcp_servers": [{"name": "bg", "status": "connected"}],
            }
        )
    assert "not connected" not in caplog.text
