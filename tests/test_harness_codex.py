"""Phase 3: the CODEX profile is a faithful port of the legacy CodexBackend —
turn argv (asserted *equal* to the old backend's build_args), event
normalization — plus the new D2 one-shot (codex exec → final agent_message).
"""

from __future__ import annotations

import json
from pathlib import Path

from server.capabilities import CAPABILITIES
from server.harness import assembly
from server.harness.codex import (
    CODEX,
    CodexEventParser,
    build_oneshot_argv,
    build_turn_argv,
    parse_oneshot_stdout,
)
from server.harness.events import HarnessCredential
from server.harness.octo_guide import render_octo_guide
from server.harness.profile import McpServerEntry, OneShotContext, TurnContext


def _assemble_ctx(*, prompt, wd, resume, credential, model=None, mcp_servers=(), persona=None):
    abs_wd = str(Path(wd).resolve())
    guide = render_octo_guide(CAPABILITIES, shell_note=CODEX.shell_note)
    sysp = assembly.compose_system_prompt(persona, guide, [])
    return TurnContext(
        prompt=prompt, working_dir=abs_wd, resume_id=resume, system_prompt=sysp,
        model=model, tool_allow=None, tool_deny=None, mcp_servers=list(mcp_servers),
        credential=credential,
    )


def test_turn_argv_full_config(tmp_path):
    """A rich config renders the expected `codex exec --json` command + the
    CODEX_HOME credential dir. (Faithful-port equivalence vs the legacy backend
    was proven during the migration; this is the standing snapshot.)"""
    home = str(tmp_path / "codexhome")
    ctx = _assemble_ctx(
        prompt="hello", wd=str(tmp_path), resume="resume-1",
        credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=home),
        model="gpt-5.5", persona="PERSONA",
        mcp_servers=[McpServerEntry(key="gmail_e2", url="http://h/mcp/gmail/mcp", credential="b-1")],
    )
    argv, kw = build_turn_argv(ctx)
    joined = " ".join(argv)

    assert argv[:3] == ["codex", "exec", "--json"]
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert argv[argv.index("-C") + 1] == str(tmp_path)
    di = next(a for a in argv if a.startswith("developer_instructions="))
    assert "PERSONA" in di and "== Octopus: the `octox` command ==" in di
    # A connector, over HTTP, its bearer read from a per-key env var; nothing
    # of Octopus's own is MCP any more.
    assert 'mcp_servers.gmail_e2.url="http://h/mcp/gmail/mcp"' in joined
    assert 'mcp_servers.gmail_e2.bearer_token_env_var="OCTOPUS_MCP_BEARER_GMAIL_E2"' in joined
    assert kw["env"]["OCTOPUS_MCP_BEARER_GMAIL_E2"] == "b-1"
    assert ".command=" not in joined
    assert argv[argv.index("-m") + 1] == "gpt-5.5"
    assert argv[argv.index("resume") + 1] == "resume-1"
    assert argv[-2:] == ["--", "hello"]
    assert kw["env"]["CODEX_HOME"] == home


def test_turn_argv_new_turn_and_no_home(tmp_path):
    ctx = _assemble_ctx(
        prompt="p", wd=str(tmp_path), resume=None,
        credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=None),
    )
    argv, kw = build_turn_argv(ctx)
    assert argv[:3] == ["codex", "exec", "--json"]
    assert "resume" not in argv  # new turn
    assert argv[-2:] == ["--", "p"]
    assert "CODEX_HOME" not in kw["env"]  # no home_dir → inherit host default


def test_turn_argv_keeps_the_turns_path_in_codex_shell_commands(tmp_path):
    """Codex runs a command as `bash -lc` unless told otherwise, and a login
    shell resets PATH from /etc/profile — `octox` was not found in a real turn.
    The setting precedes `resume` (its parser takes no exec-level -c)."""
    for resume in (None, "thread-1"):
        ctx = _assemble_ctx(
            prompt="p", wd=str(tmp_path), resume=resume,
            credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=None),
        )
        argv, _ = build_turn_argv(ctx)
        at = argv.index("allow_login_shell=false")
        assert argv[at - 1] == "-c"
        end = argv.index("resume") if resume else argv.index("--")
        assert at < end


# --------------------------------------------------------------------------- #
# Event normalization
# --------------------------------------------------------------------------- #


def test_parser_thread_items_and_completion():
    p = CodexEventParser()

    out = p.parse({"type": "thread.started", "thread_id": "th-1"})
    assert out.events[0].type == "session_started" and out.events[0].session_id == "th-1"

    out = p.parse({"type": "turn.started"})
    assert out.events == [] and out.end_of_stream is False

    out = p.parse({"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}})
    assert out.events[0].type == "text" and out.events[0].content == "hello"

    out = p.parse({
        "type": "item.started",
        "item": {"type": "mcp_tool_call", "id": "i1", "server": "bg", "tool": "run", "arguments": {"command": "ls"}},
    })
    assert out.events[0].type == "tool_use" and out.events[0].tool_name == "mcp__bg__run"

    out = p.parse({"type": "turn.completed", "usage": {"input_tokens": 5}})
    assert out.end_of_stream is True
    assert out.events[0].type == "result" and out.events[0].session_id == "th-1"


def test_parser_turn_failed_and_error():
    p = CodexEventParser()
    out = p.parse({"type": "turn.failed", "error": {"message": "boom"}})
    assert out.end_of_stream is True
    assert out.events[0].type == "result" and out.events[0].is_error and out.events[0].content == "boom"

    out = p.parse({"type": "error", "message": "bad"})
    assert out.events[0].type == "error" and out.events[0].is_error
    assert out.end_of_stream is False  # a stray error doesn't end the turn


def test_parser_command_execution():
    p = CodexEventParser()
    out = p.parse({"type": "item.started", "item": {"type": "command_execution", "id": "c1", "command": "ls"}})
    assert out.events[0].type == "tool_use" and out.events[0].tool_name == "Bash"
    out = p.parse({"type": "item.completed", "item": {"type": "command_execution", "id": "c1", "output": "files", "exit_code": 0}})
    assert out.events[0].type == "tool_result" and out.events[0].is_error is False


# --------------------------------------------------------------------------- #
# One-shot (D2)
# --------------------------------------------------------------------------- #


def test_oneshot_argv(tmp_path):
    home = str(tmp_path / "h")
    argv, kw = build_oneshot_argv(
        OneShotContext(
            prompt="parse this", model="gpt-5.5",
            credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=home),
            working_dir=str(tmp_path),
        )
    )
    assert argv[:3] == ["codex", "exec", "--json"]
    assert "-C" in argv and argv[argv.index("-C") + 1] == str(tmp_path)
    assert argv[-4:] == ["-m", "gpt-5.5", "--", "parse this"]
    assert kw["env"]["CODEX_HOME"] == home


def test_oneshot_extracts_agent_message():
    stream = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t"}),
        json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"name":"x"}'}}),
        json.dumps({"type": "turn.completed", "usage": {}}),
    ])
    assert parse_oneshot_stdout(stream) == '{"name":"x"}'
    assert parse_oneshot_stdout("garbage\n{not json") == ""  # nothing extractable
