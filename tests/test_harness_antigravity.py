"""The Antigravity backend, hermetically (antigravity-backend.md §7 step 2–3).

Three layers, each against what agy really does:

- the protocol (`acp.py`): the connection, the tool policy, the permission
  answer;
- the profile's mapping (`antigravity.py`), fed the frames real signed-in agy
  turns produced (`_fixtures/agy/run*.jsonl`, recorded by the probes of §1);
- the engine in `StdinMode.ACP`, driving `_fixtures/fake_agy.py` — a scripted
  agent end of ACP, installed on PATH as `agy` so the real profile's argv,
  env and session params are what it receives.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from server.harness import HarnessEvent, RunConfig, acp, get_harness
from server.harness import antigravity as agy
from server.harness.events import HarnessCredential
from server.harness.profile import (
    McpServerEntry,
    OneShotContext,
    StdinMode,
    TurnContext,
)

FIXTURES = Path(__file__).parent / "_fixtures"
FAKE_AGY = FIXTURES / "fake_agy.py"
FRAMES = FIXTURES / "agy"


# --------------------------------------------------------------------------- #
# acp.py — the connection
# --------------------------------------------------------------------------- #


class _Pipe:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, data: bytes) -> None:
        assert data.endswith(b"\n")
        self.sent.append(json.loads(data))


@pytest.mark.asyncio
async def test_a_request_is_settled_by_its_answer():
    pipe = _Pipe()
    conn = acp.AcpConnection(pipe)
    fut = await conn.start_request("session/new", {"cwd": "/w"})
    assert pipe.sent == [
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "/w"}}
    ]
    assert conn.outstanding == 1
    assert conn.resolve({"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "s"}})
    assert await fut == {"sessionId": "s"}
    assert conn.outstanding == 0


@pytest.mark.asyncio
async def test_an_error_answer_carries_the_agents_words():
    conn = acp.AcpConnection(_Pipe())
    fut = await conn.start_request("session/new", {})
    conn.resolve(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "Authentication required"}}
    )
    with pytest.raises(acp.AcpError) as info:
        await fut
    assert (info.value.method, info.value.code, info.value.message) == (
        "session/new", -32000, "Authentication required",
    )


@pytest.mark.asyncio
async def test_an_answer_to_nothing_outstanding_is_dropped():
    conn = acp.AcpConnection(_Pipe())
    assert not conn.resolve({"jsonrpc": "2.0", "id": 7, "result": {}})
    # agy's own request ids are strings; ours never are.
    assert not conn.resolve({"jsonrpc": "2.0", "id": "jetski-acp-front:1", "result": {}})


@pytest.mark.asyncio
async def test_closing_fails_every_waiting_request_and_refuses_new_ones():
    conn = acp.AcpConnection(_Pipe())
    a = await conn.start_request("session/prompt", {})
    b = await conn.start_request("session/prompt", {})
    conn.close("the agent exited: boom")
    for fut in (a, b):
        with pytest.raises(acp.AcpError) as info:
            await fut
        assert info.value.code == acp.CONNECTION_CLOSED
        assert "boom" in info.value.message
    with pytest.raises(acp.AcpError):
        await conn.start_request("session/prompt", {})


@pytest.mark.asyncio
async def test_a_failed_write_leaves_nothing_outstanding():
    async def broken(_data: bytes) -> None:
        raise RuntimeError("CLI stdin is not open")

    conn = acp.AcpConnection(broken)
    with pytest.raises(RuntimeError):
        await conn.start_request("session/prompt", {})
    assert conn.outstanding == 0


@pytest.mark.asyncio
async def test_respond_answers_with_the_agents_own_id():
    pipe = _Pipe()
    conn = acp.AcpConnection(pipe)
    await conn.respond("jetski-acp-front:2", result={"outcome": {"outcome": "cancelled"}})
    await conn.respond("x", error=(acp.METHOD_NOT_FOUND, "no"))
    assert pipe.sent == [
        {"jsonrpc": "2.0", "id": "jetski-acp-front:2", "result": {"outcome": {"outcome": "cancelled"}}},
        {"jsonrpc": "2.0", "id": "x", "error": {"code": -32601, "message": "no"}},
    ]


def test_classify():
    assert acp.classify({"id": 1, "result": {}}) == "response"
    assert acp.classify({"id": 1, "error": {}}) == "response"
    assert acp.classify({"id": "a", "method": "m"}) == "request"
    assert acp.classify({"method": "m"}) == "notification"
    assert acp.classify({"id": None, "method": "m"}) == "notification"
    assert acp.classify({"foo": 1}) == "invalid"


# --------------------------------------------------------------------------- #
# acp.py — the tool policy
# --------------------------------------------------------------------------- #


def test_an_empty_allow_list_allows_everything():
    assert acp.ToolPolicy.of(None, None).permits("Bash", "rm -rf /")
    assert acp.ToolPolicy.of([], []).permits("mcp__github__get_issue")


def test_deny_always_wins():
    p = acp.ToolPolicy.of(["Bash"], ["Bash(git push:*)"])
    assert p.permits("Bash", "git status")
    assert not p.permits("Bash", "git push origin main")


def test_an_allow_list_admits_only_what_it_names():
    p = acp.ToolPolicy.of(["Read", "Edit(/w/a.txt)", "mcp__github"], None)
    assert p.permits("Read", "/anything")
    assert p.permits("Edit", "/w/a.txt")
    assert not p.permits("Edit", "/w/b.txt")
    assert not p.permits("Write", "/w/a.txt")
    assert p.permits("mcp__github__get_issue")
    # A namespace entry is a namespace, not a prefix.
    assert not p.permits("mcp__githubber__x")


def test_an_argument_entry_needs_an_argument():
    p = acp.ToolPolicy.of(None, ["Edit(/etc/hosts)"])
    assert not p.permits("Edit", "/etc/hosts")
    assert p.permits("Edit", None)


def test_blank_entries_are_ignored():
    assert acp.ToolPolicy.of(["", "  "], [" "]).permits("Bash", "ls")


def test_the_permission_answer_is_always_a_once_option():
    options = [
        {"optionId": "always", "kind": "allow_always"},
        {"optionId": "allow", "kind": "allow_once"},
        {"optionId": "never", "kind": "reject_always"},
        {"optionId": "deny", "kind": "reject_once"},
    ]
    assert acp.permission_answer(options, True) == {
        "outcome": {"outcome": "selected", "optionId": "allow"}
    }
    assert acp.permission_answer(options, False) == {
        "outcome": {"outcome": "selected", "optionId": "deny"}
    }


def test_no_once_option_is_never_taken_for_consent():
    only_always = [{"optionId": "always", "kind": "allow_always"}]
    assert acp.permission_answer(only_always, True) == {"outcome": {"outcome": "cancelled"}}
    assert acp.permission_answer([], False) == {"outcome": {"outcome": "cancelled"}}


# --------------------------------------------------------------------------- #
# The mapping, on recorded agy turns
# --------------------------------------------------------------------------- #


def _recorded_turns(run: str, proc: str) -> list[list[dict[str, Any]]]:
    """A recorded process's inbound notifications, cut into turns: each turn
    ends where agy answered a `session/prompt`, as the engine's synthetic
    TURN_END does. Replayed history (`session/load`) is left out, as the
    engine leaves it out."""
    prompt_ids: set[Any] = set()
    load_ids: set[Any] = set()
    loading = False
    turns: list[list[dict[str, Any]]] = [[]]
    for line in (FRAMES / f"{run}.jsonl").read_text().splitlines():
        rec = json.loads(line)
        if rec["proc"] != proc:
            continue
        msg = rec["msg"]
        if rec["dir"] == "out":
            if msg.get("method") == "session/prompt":
                prompt_ids.add(msg["id"])
            elif msg.get("method") == "session/load":
                load_ids.add(msg["id"])
                loading = True
            continue
        if "method" in msg and "id" not in msg:
            if not loading:
                turns[-1].append(msg)
        elif "id" in msg and "method" not in msg:
            if msg["id"] in load_ids:
                loading = False
            elif msg["id"] in prompt_ids and "result" in msg:
                turns[-1].append(acp.turn_end("s", msg["result"]))
                turns.append([])
    return [t for t in turns if t]


def _parse(objs: list[dict[str, Any]]) -> list[HarnessEvent]:
    parser = agy.AntigravityEventParser()
    events: list[HarnessEvent] = []
    for obj in objs:
        out = parser.parse(obj)
        for ev in out.events:
            ev.paths_written = agy.written_paths(ev)
        events += out.events
    return events


def _of(events: list[HarnessEvent], kind: str) -> list[HarnessEvent]:
    return [e for e in events if e.type == kind]


def test_a_recorded_command_turn():
    turn = _recorded_turns("run2", "first")[0]
    events = _parse(turn)
    (use,) = _of(events, "tool_use")
    assert use.tool_name == "Bash"
    assert use.tool_input["command"] == "echo probe-$((6*7)) && printf '{\"k\": 1}\\n'"
    assert use.tool_input["description"] == "Run probe echo command"
    (result,) = _of(events, "tool_result")
    # agy's "Command exited with code 0 / Command output:" wrapper and its
    # CRLF line ends are agy's, not the command's.
    assert result.content.startswith("probe-42\n{\"k\": 1}")
    assert "\r" not in result.content
    assert not result.is_error
    assert events[-1].type == "result" and not events[-1].is_error
    # Text arrives as deltas and settles as one block before the result.
    assert _of(events, "text_delta")
    assert "".join(e.content for e in _of(events, "text_delta")) == _of(events, "text")[-1].content


def test_a_command_that_exits_non_zero_is_an_error_result():
    turns = _recorded_turns("run3", "main")
    events = _parse(turns[1])
    (result,) = _of(events, "tool_result")
    assert result.is_error
    assert result.content.startswith("ls: cannot access")


def test_recorded_file_tools_are_write_and_edit_with_paths():
    events = _parse(_recorded_turns("run3", "main")[0])
    uses = _of(events, "tool_use")
    assert [u.tool_name for u in uses] == ["Write", "Edit"]
    for u in uses:
        assert u.tool_input["file_path"].startswith("/home/agy/probe-work3/")
        assert u.paths_written == [u.tool_input["file_path"]]
    assert set(uses[1].tool_input) == {"file_path", "old_string", "new_string"}
    # A file tool's result is the diff it made.
    results = _of(events, "tool_result")
    assert all(r.content.startswith(("---", "Wrote ")) for r in results)
    assert "+++ " in results[1].content
    assert _of(events, "thinking")


def test_recorded_mcp_and_read_and_failures():
    turns = _recorded_turns("run5", "main")
    events = _parse(turns[0])
    names = [u.tool_name for u in _of(events, "tool_use")]
    assert names == ["Read", "mcp__probe__echo"]
    mcp_use = _of(events, "tool_use")[1]
    assert mcp_use.tool_input == {"text": "hello octopus"}
    assert _of(events, "tool_result")[1].content == "ECHO: hello octopus"
    assert agy.written_paths(_of(events, "tool_use")[0]) == []

    failed_edit = _of(_parse(turns[2]), "tool_result")[0]
    assert failed_edit.is_error and "target content not found" in failed_edit.content

    denied = _of(_parse(turns[3]), "tool_result")[0]
    assert denied.is_error and "permission check failed" in denied.content


def test_a_recorded_cancel_ends_the_turn_cleanly():
    turns = _recorded_turns("run5", "main")
    events = _parse(turns[4])
    (result,) = _of(events, "tool_result")
    assert result.is_error  # the cancelled command
    assert events[-1].type == "result" and not events[-1].is_error
    assert events[-1].raw["stopReason"] == "cancelled"


def test_a_recorded_subagent_is_a_task_card_with_a_start_and_an_end():
    turns = _recorded_turns("run3", "main")
    events = next(_parse(t) for t in turns if any(
        (m.get("params") or {}).get("update", {}).get("name") == "invoke_subagent" for m in t
    ))
    (task,) = [u for u in _of(events, "tool_use") if u.tool_name == "Task"]
    assert task.tool_input["prompt"]
    cards = [e.subagent for e in _of(events, "subagent")]
    assert [c.status for c in cards] == ["running", "completed"]
    assert {c.tool_use_id for c in cards} == {task.tool_use_id}
    # agy's completion carries nothing of what the sub-agent returned: that
    # reaches the model, and the person through the model's own answer.
    assert cards[1].summary == ""


def test_a_recorded_question_is_a_question_request():
    turns = _recorded_turns("run2", "first")
    events = next(_parse(t) for t in turns if any(
        (m.get("params") or {}).get("update", {}).get("name") == "ask_question" for m in t
    ))
    (q,) = _of(events, "question_request")
    assert q.tool_name == "AskUserQuestion"
    (first, *_rest) = q.tool_input["questions"]
    assert first["question"]
    assert first["options"] and all(o["label"] for o in first["options"])
    # Asked, not used: the question is not a tool call in the transcript.
    assert not [u for u in _of(events, "tool_use") if u.tool_use_id == q.tool_use_id]


def test_a_turn_that_stops_short_says_why():
    events = _parse([acp.turn_end("s", {"stopReason": "max_tokens"})])
    assert events[-1].is_error and "max_tokens" in events[-1].content


def test_a_failed_turn_is_an_error_result_in_the_agents_words():
    err = acp.AcpError("session/prompt", -32603, "You have exhausted your quota on this model.")
    events = _parse([acp.turn_failed("s", err)])
    assert events[-1].type == "result" and events[-1].is_error
    assert events[-1].content == "You have exhausted your quota on this model."


def test_ui_only_updates_are_not_events():
    for kind in ("usage_update", "available_commands_update", "config_option_update",
                 "session_info_update", "current_mode_update", "plan", "user_message_chunk"):
        assert _parse([{"method": "session/update", "params": {"update": {"sessionUpdate": kind}}}]) == []


def test_tool_identity_names_the_argument_a_policy_matches():
    assert agy.tool_identity({"name": "run_command", "args": {"CommandLine": "git push"}}) == (
        "Bash", "git push",
    )
    assert agy.tool_identity({"name": "edit_file", "rawInput": {"Path": "/w/a"}}) == ("Edit", "/w/a")
    assert agy.tool_identity(
        {"name": "call_mcp_tool", "args": {"ServerName": "github", "ToolName": "get_issue"}}
    ) == ("mcp__github__get_issue", None)


def test_search_web_is_websearch():
    assert agy.octopus_tool("search_web", {"query": "q", "domain": "a.com"}) == (
        "WebSearch", {"query": "q", "allowed_domains": ["a.com"]},
    )


def test_history_written_paths_reads_stored_rows():
    assert agy.history_written_paths(
        {"type": "tool_use", "tool_name": "Write", "tool_input": {"file_path": "/w/x"}}
    ) == ["/w/x"]
    assert agy.history_written_paths({"type": "tool_use", "tool_name": "Bash"}) == []


def test_errors_are_classified_in_agys_words():
    h = get_harness("antigravity")
    assert h.is_auth_error("session/new: Authentication required (-32000)")
    assert h.is_auth_error("authentication expired; please sign in again")
    assert h.is_stale_session_error("Session not found: 1ce63eff")
    assert h.is_permanent_error("Unknown model ID: no-such-model")
    assert h.is_transient_error("rpc error: code = Unavailable desc = overloaded")
    # The person's quota is theirs to know about, not a thing to retry.
    assert not h.is_transient_error("You have exhausted your quota on this model.")


# --------------------------------------------------------------------------- #
# Profile: argv, session params, one-shot
# --------------------------------------------------------------------------- #


def _ctx(**over: Any) -> TurnContext:
    base = dict(
        prompt="hi",
        working_dir="/w",
        resume_id=None,
        system_prompt="SYSTEM",
        model=None,
        tool_allow=None,
        tool_deny=None,
        mcp_servers=[],
        credential=None,
    )
    base.update(over)
    return TurnContext(**base)


def test_the_turn_argv_names_the_credentials_gemini_dir():
    cred = HarnessCredential(backend="antigravity", auth_type="oauth", home_dir="/homes/c1")
    argv, kwargs = agy.build_turn_argv(_ctx(credential=cred))
    assert argv == [
        "agy", "acp", "--process-per-session", "--disable-telemetry",
        "--gemini-dir", "/homes/c1/.gemini",
    ]
    assert kwargs["env"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert kwargs["cwd"] == "/w"


def test_session_params_carry_cwd_mcp_and_the_appended_system_prompt():
    entry = McpServerEntry(key="github", url="http://127.0.0.1:1/mcp/github", credential="tok")
    spec = agy.acp_turn(_ctx(mcp_servers=[entry], model="m", tool_deny=["Bash"]))
    assert spec.session_params == {
        "cwd": "/w",
        "mcpServers": [
            {
                "type": "http",
                "name": "github",
                "url": "http://127.0.0.1:1/mcp/github",
                "headers": [{"name": "Authorization", "value": "Bearer tok"}],
            }
        ],
        "_meta": {"antigravity": {"systemPrompt": {"append": "SYSTEM"}}},
    }
    assert spec.model == "m"
    assert not spec.policy.permits("Bash", "ls")


def test_the_oneshot_runs_print_mode_with_the_credential_as_home():
    cred = HarnessCredential(backend="antigravity", auth_type="oauth", home_dir="/homes/c1")
    argv, kwargs = agy.build_oneshot_argv(
        OneShotContext(prompt="parse this", model="gemini-4-neon-medium", credential=cred, working_dir="/w")
    )
    assert argv == [
        "agy", "-p", "parse this", "--output-format", "json", "--disable-slash-commands",
        "--model", "gemini-4-neon-medium",
    ]
    assert kwargs["env"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true", "HOME": "/homes/c1"}


def test_the_oneshot_answer_is_the_response_of_a_success():
    ok = '{"conversation_id":"c","status":"SUCCESS","response":"pong\\n"}'
    assert agy.parse_oneshot_stdout("some log line\n" + ok + "\n") == "pong"
    assert agy.parse_oneshot_stdout('{"status":"ERROR","response":"x"}') == ""
    assert agy.parse_oneshot_stdout("not json") == ""


def test_the_profile_is_registered_as_an_acp_home_dir_backend():
    p = get_harness("antigravity").profile
    assert p.stdin_mode is StdinMode.ACP and p.stdin_mode.holds_process
    assert p.credential_style == "home_dir"
    assert p.credential_marker == ".gemini/antigravity-cli/antigravity-oauth-token"
    assert p.display_name == "Antigravity" and p.sign_in_with == "Google"
    assert p.release_manifest and p.npm_package is None
    assert p.cli_env == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def test_the_octox_card_reads_a_run_command():
    from server.harness import octo_call

    ev = HarnessEvent(type="tool_use", tool_name="Bash", tool_input={"command": "octox bg list"})
    assert octo_call.of_event(get_harness("antigravity").profile, ev) == {
        "noun": "bg", "verb": "list", "args": {},
    }


# --------------------------------------------------------------------------- #
# The engine in ACP mode, against the fake agy
# --------------------------------------------------------------------------- #


class FakeAgy:
    """Stands in for `agy`, running a scenario; records what it was told.

    The profile's binary is pointed at it (`agy.BINARY`) rather than a file
    named `agy` put on PATH: conftest refuses to let a hermetic test start
    anything by a model CLI's name, and that guard is worth keeping whole."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.scenario = root / "scenario.json"
        self.log = root / "agy-in.jsonl"
        self.argv_file = root / "argv"
        self.env_file = root / "env"
        self.set({})
        wrapper = self.bin / "fake-agy"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" >> '{self.argv_file}'\n"
            f"echo \"AGY_CLI_DISABLE_AUTO_UPDATE=$AGY_CLI_DISABLE_AUTO_UPDATE HOME=$HOME\" >> '{self.env_file}'\n"
            f"exec '{sys.executable}' '{FAKE_AGY}' '{self.scenario}' '{self.log}'\n"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
        self.path = str(wrapper)
        monkeypatch.setattr(agy, "BINARY", self.path)

    def set(self, scenario: dict[str, Any]) -> None:
        self.scenario.write_text(json.dumps(scenario))

    def received(self, method: str | None = None) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        msgs = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [m for m in msgs if method is None or m.get("method") == method]

    def answers(self) -> list[dict[str, Any]]:
        return [m for m in self.received() if "method" not in m]

    @property
    def argv(self) -> list[str]:
        return self.argv_file.read_text().splitlines()


@pytest.fixture
def fake_agy(tmp_path, monkeypatch) -> FakeAgy:
    return FakeAgy(tmp_path, monkeypatch)


def _run(**config: Any):
    return get_harness("antigravity").create_run(RunConfig(**config))


async def _turn(run) -> list[HarnessEvent]:
    return await asyncio.wait_for(_drain(run), timeout=10.0)


async def _drain(run) -> list[HarnessEvent]:
    return [ev async for ev in run.stream()]


def _text(body: str) -> dict[str, Any]:
    return {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": body}}}


def _command(call_id: str, line: str, *, status: str = "in_progress") -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call" if status == "in_progress" else "tool_call_update",
        "toolCallId": call_id,
        "name": "run_command",
        "args": {"CommandLine": line, "toolSummary": "run it"},
        "status": status,
        "kind": "execute",
    }


def _command_done(call_id: str, output: str, code: int = 0) -> dict[str, Any]:
    return {
        "update": {
            **_command(call_id, "", status="completed"),
            "rawOutput": {
                "output": f"Command exited with code {code}.\n\nCommand output:\n{output}",
                "exit_code": code,
            },
        }
    }


def _command_failed(call_id: str, why: str) -> dict[str, Any]:
    return {
        "update": {
            **_command(call_id, "", status="failed"),
            "content": [{"type": "content", "content": {"type": "text", "text": why}}],
        }
    }


@pytest.mark.asyncio
async def test_a_turn_opens_a_session_and_streams_the_answer(fake_agy, tmp_path):
    fake_agy.set({"prompts": [[
        _text("Hello "), _text("there."),
        {"update": _command("c1", "octox bg list")},
        {"permission": _command("c1", "octox bg list", status="pending"),
         "if_allowed": [_command_done("c1", "[]\r\n")]},
        _text("Done."),
        {"end": "end_turn", "usage": {"inputTokens": 10}},
    ]]})
    run = _run(system_prompt="PERSONA")
    await run.start("say hello", str(tmp_path / "work"))
    events = await _turn(run)
    await run.stop()

    kinds = [e.type for e in events]
    assert kinds[0] == "session_started" and events[0].session_id == "agy-session-1"
    assert kinds[-1] == "result" and not events[-1].is_error
    assert events[-1].session_id == "agy-session-1"
    assert [e.content for e in events if e.type == "text"] == ["Hello there.", "Done."]
    (use,) = [e for e in events if e.type == "tool_use"]
    assert use.tool_name == "Bash" and use.tool_input["command"] == "octox bg list"
    assert use.octo is not None and use.octo["noun"] == "bg"
    (result,) = [e for e in events if e.type == "tool_result"]
    assert result.content == "[]\n" and not result.is_error

    # What agy was told: who it is, where, and how it was asked.
    # No credential: agy's own default home, so no --gemini-dir.
    assert fake_agy.argv == ["acp", "--process-per-session", "--disable-telemetry"]
    assert "AGY_CLI_DISABLE_AUTO_UPDATE=true" in (fake_agy.env_file.read_text())
    (init,) = fake_agy.received("initialize")
    assert init["params"]["clientCapabilities"] == acp.CLIENT_CAPABILITIES
    (new,) = fake_agy.received("session/new")
    assert new["params"]["cwd"] == str(tmp_path / "work")
    assert "PERSONA" in new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    (prompt,) = fake_agy.received("session/prompt")
    assert prompt["params"] == {
        "sessionId": "agy-session-1", "prompt": [{"type": "text", "text": "say hello"}],
    }
    # Allowed once, never "always": every call is decided afresh.
    (answer,) = fake_agy.answers()
    assert answer["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    # The session's working directory was made before agy was started in it.
    assert (tmp_path / "work").is_dir()


@pytest.mark.asyncio
async def test_the_tool_policy_answers_permission(fake_agy, tmp_path):
    fake_agy.set({"prompts": [[
        {"update": _command("c1", "git push origin main")},
        {"permission": _command("c1", "git push origin main", status="pending"),
         "if_allowed": [_command_done("c1", "pushed")],
         "if_denied": [_command_failed("c1", "permission check failed for run_command")]},
        {"update": _command("c2", "git status")},
        {"permission": _command("c2", "git status", status="pending"),
         "if_allowed": [_command_done("c2", "clean")],
         "if_denied": [_command_failed("c2", "permission check failed")]},
        {"end": "end_turn"},
    ]]})
    run = _run(tool_deny=["Bash(git push:*)"])
    await run.start("push it", str(tmp_path))
    events = await _turn(run)
    await run.stop()
    results = {e.tool_use_id: e for e in events if e.type == "tool_result"}
    assert results["c1"].is_error and "permission check failed" in results["c1"].content
    assert not results["c2"].is_error and results["c2"].content == "clean"
    assert [a["result"]["outcome"]["optionId"] for a in fake_agy.answers()] == ["deny", "allow"]


@pytest.mark.asyncio
async def test_anything_else_the_agent_asks_is_refused_as_unknown(fake_agy, tmp_path):
    fake_agy.set({"prompts": [[
        {"request": "fs/read_text_file", "params": {"path": "/etc/passwd"}},
        {"end": "end_turn"},
    ]]})
    run = _run()
    await run.start("p", str(tmp_path))
    await _turn(run)
    await run.stop()
    (answer,) = fake_agy.answers()
    assert answer["error"]["code"] == acp.METHOD_NOT_FOUND


@pytest.mark.asyncio
async def test_a_model_is_selected_only_when_it_is_not_already(fake_agy, tmp_path):
    run = _run(model="gemini-4-neon-high")
    await run.start("p", str(tmp_path))
    await _turn(run)
    await run.stop()
    assert fake_agy.received("session/set_model") == []

    fake_agy.log.unlink()
    run = _run(model="gemini-4-carbon-high")
    await run.start("p", str(tmp_path))
    await _turn(run)
    await run.stop()
    (sel,) = fake_agy.received("session/set_model")
    assert sel["params"] == {"sessionId": "agy-session-1", "modelId": "gemini-4-carbon-high"}
    # Selected before the prompt was sent.
    methods = [m.get("method") for m in fake_agy.received() if "method" in m]
    assert methods.index("session/set_model") < methods.index("session/prompt")


@pytest.mark.asyncio
async def test_an_unknown_model_fails_the_turn_naming_it(fake_agy, tmp_path):
    fake_agy.set({"set_model": {"error": {"code": -32602, "message": "Unknown model ID: nope"}}})
    run = _run(model="nope")
    await run.start("p", str(tmp_path))
    events = await _turn(run)
    await run.stop()
    assert events[-1].type == "result" and events[-1].is_error
    assert "Unknown model ID: nope" in events[-1].content
    assert get_harness("antigravity").is_permanent_error(events[-1].content)
    assert fake_agy.received("session/prompt") == []


@pytest.mark.asyncio
async def test_not_signed_in_is_an_auth_error(fake_agy, tmp_path):
    fake_agy.set({"new": {"error": {"code": -32000, "message": "Authentication required"}}})
    run = _run()
    await run.start("p", str(tmp_path))
    events = await _turn(run)
    await run.stop()
    assert [e.type for e in events] == ["result"]
    assert events[0].is_error
    assert get_harness("antigravity").is_auth_error(events[0].content)


@pytest.mark.asyncio
async def test_resume_loads_the_session_and_drops_its_replay(fake_agy, tmp_path):
    fake_agy.set({
        "load": {"replay": [
            {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "old q"}},
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OLD ANSWER"}},
        ]},
        "prompts": [[_text("new answer"), {"end": "end_turn"}]],
    })
    run = _run()
    await run.start("again", str(tmp_path), resume_id="sess-9")
    events = await _turn(run)
    await run.stop()
    assert [e.content for e in events if e.type == "text"] == ["new answer"]
    assert events[0].type == "session_started" and events[0].session_id == "sess-9"
    (load,) = fake_agy.received("session/load")
    assert load["params"]["sessionId"] == "sess-9"
    assert "_meta" in load["params"]  # the system prompt is sent on load too
    assert fake_agy.received("session/new") == []


@pytest.mark.asyncio
async def test_a_session_agy_no_longer_has_is_a_stale_session(fake_agy, tmp_path):
    fake_agy.set({"load": {"error": {"code": -32002, "message": "Session not found: sess-9"}}})
    run = _run()
    await run.start("again", str(tmp_path), resume_id="sess-9")
    events = await _turn(run)
    await run.stop()
    assert events[-1].is_error
    assert get_harness("antigravity").is_stale_session_error(events[-1].content)


@pytest.mark.asyncio
async def test_a_steer_is_folded_into_the_turn(fake_agy, tmp_path):
    # agy answers the earlier prompt as soon as a later one arrives, and the
    # later one carries the turn on (antigravity-backend.md §1).
    fake_agy.set({"prompts": [
        [_text("working"), {"await_prompt": True}, {"end": "end_turn"}],
        [_text("steered"), {"sleep": 0.2}, {"end": "end_turn"}],
    ]})
    run = _run()
    await run.start("do a thing", str(tmp_path))
    events: list[HarnessEvent] = []

    async def collect() -> None:
        async for ev in run.stream():
            events.append(ev)
            if ev.type == "text_delta" and ev.content == "working":
                await run.send_user_frame("actually, do this")

    await asyncio.wait_for(collect(), timeout=10.0)
    await run.stop()
    assert [e.type for e in events].count("result") == 1
    assert events[-1].type == "result"
    texts = "".join(e.content for e in events if e.type == "text_delta")
    assert texts == "workingsteered"
    prompts = fake_agy.received("session/prompt")
    assert [p["params"]["prompt"][0]["text"] for p in prompts] == ["do a thing", "actually, do this"]


@pytest.mark.asyncio
async def test_a_second_turn_reuses_the_process(fake_agy, tmp_path):
    fake_agy.set({"prompts": [
        [_text("one"), {"end": "end_turn"}],
        [_text("two"), {"end": "end_turn"}],
    ]})
    run = _run()
    assert run.reusable
    await run.start("first", str(tmp_path))
    first = await _turn(run)
    await run.send_turn("second")
    second = await _turn(run)
    await run.stop()
    assert [e.content for e in first if e.type == "text"] == ["one"]
    assert [e.content for e in second if e.type == "text"] == ["two"]
    assert second[-1].type == "result"
    assert len(fake_agy.received("initialize")) == 1
    assert len(fake_agy.received("session/new")) == 1


@pytest.mark.asyncio
async def test_a_frame_after_the_turn_ended_is_refused(fake_agy, tmp_path):
    run = _run()
    await run.start("p", str(tmp_path))
    await _turn(run)
    with pytest.raises(RuntimeError, match="turn has ended"):
        await run.send_user_frame("late")
    await run.stop()


@pytest.mark.asyncio
async def test_a_steer_refused_while_a_permission_is_answered_is_sent_again(fake_agy, tmp_path):
    # agy refuses a prompt while the running one waits on a permission answer
    # ("…answer it or send session/cancel, then send this prompt again"). A
    # steer landing then was lost, its person's message unanswered: it is now
    # sent again once the answer is given, and the turn carries it.
    fake_agy.set({"prompts": [
        [
            {"update": _command("c1", "sleep 1")},
            {
                "permission": _command("c1", "sleep 1", status="pending"),
                "hold_for_a_prompt": True,
                "if_allowed": [_command_done("c1", "slept"), {"await_prompt": True}, {"end": "end_turn"}],
            },
        ],
        [_text("steered"), {"end": "end_turn"}],
    ]})
    run = _run()
    await run.start("run it", str(tmp_path))
    events: list[HarnessEvent] = []

    async def collect() -> None:
        async for ev in run.stream():
            events.append(ev)
            if ev.type == "tool_use":
                await run.send_user_frame("then say steered")

    await asyncio.wait_for(collect(), timeout=10.0)
    await run.stop()
    prompts = [p["params"]["prompt"][0]["text"] for p in fake_agy.received("session/prompt")]
    assert prompts == ["run it", "then say steered", "then say steered"]
    assert "steered" in "".join(e.content or "" for e in events if e.type == "text")
    assert events[-1].type == "result" and not events[-1].is_error
    assert [e.type for e in events].count("result") == 1


@pytest.mark.asyncio
async def test_a_steer_while_the_turns_end_is_handled_goes_to_the_next_turn(fake_agy, tmp_path):
    # The last answer is in and the turn's end is being handled, but the stream
    # is not closed yet. A prompt written now would start an agy turn whose
    # answer nobody reads, so the person's message would get no reply: it is
    # refused instead, and the session queues it as the next turn.
    from server.harness import acp

    run = _run()
    await run.start("p", str(tmp_path))
    handle = run._handle_obj
    refused: list[str] = []

    async def steer_during_the_end(obj):
        if obj.get("method") == acp.TURN_END:
            try:
                await run.send_user_frame("just as it ended")
            except RuntimeError as e:
                refused.append(str(e))
        await handle(obj)

    run._handle_obj = steer_during_the_end
    events = await _turn(run)
    await run.stop()
    assert refused == ["the turn has ended"]
    assert [p["params"]["prompt"][0]["text"] for p in fake_agy.received("session/prompt")] == ["p"]
    assert [e.type for e in events].count("result") == 1


@pytest.mark.asyncio
async def test_interrupt_asks_agy_to_cancel_first(fake_agy, tmp_path):
    fake_agy.set({"prompts": [[
        {"update": _command("c1", "sleep 100")},
        {"await_cancel": True},
    ]]})
    run = _run()
    await run.start("p", str(tmp_path))
    events: list[HarnessEvent] = []

    async def collect() -> None:
        async for ev in run.stream():
            events.append(ev)
            if ev.type == "tool_use":
                await run.interrupt()

    await asyncio.wait_for(collect(), timeout=10.0)
    (cancel,) = fake_agy.received("session/cancel")
    assert cancel["params"] == {"sessionId": "agy-session-1"}
    assert events[-1].type == "result" and not events[-1].is_error
    assert events[-1].raw["stopReason"] == "cancelled"
    assert not run.is_alive()


@pytest.mark.asyncio
async def test_agy_exiting_mid_turn_fails_it_with_its_last_words(fake_agy, tmp_path):
    fake_agy.set({"prompts": [[
        _text("starting"),
        {"stderr": "panic: out of cheese"},
        {"sleep": 0.2},
        {"exit": 2},
    ]]})
    run = _run()
    await run.start("p", str(tmp_path))
    events = await _turn(run)
    await run.stop()
    assert events[-1].type == "result" and events[-1].is_error
    assert "the agent exited" in events[-1].content
    assert "out of cheese" in events[-1].content
    # What it had said before it died is kept.
    assert [e.content for e in events if e.type == "text"] == ["starting"]


@pytest.mark.asyncio
async def test_a_question_ends_the_turn_and_the_answer_is_the_next(fake_agy, tmp_path):
    ask = {
        "sessionUpdate": "tool_call", "toolCallId": "q1", "name": "ask_question",
        "args": {"questions": [{"question": "Which?", "options": ["A", "B"], "is_multi_select": False}]},
        "status": "in_progress",
    }
    fake_agy.set({"prompts": [
        [{"update": ask}, {"end": "end_turn"}],
        [{"update": {**ask, "sessionUpdate": "tool_call_update", "status": "completed"}},
         _text("You chose A."), {"end": "end_turn"}],
    ]})
    run = _run()
    await run.start("p", str(tmp_path))
    first = await _turn(run)
    (q,) = [e for e in first if e.type == "question_request"]
    assert q.tool_input["questions"] == [{
        "question": "Which?", "multiSelect": False,
        "options": [{"label": "A", "description": ""}, {"label": "B", "description": ""}],
    }]
    await run.send_turn("A")
    second = await _turn(run)
    await run.stop()
    assert [e.content for e in second if e.type == "text"] == ["You chose A."]
    assert not [e for e in second if e.type == "tool_result"]


# --------------------------------------------------------------------------- #
# Fork, through a short ACP exchange
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_fork_loads_the_parent_then_forks_it(fake_agy, tmp_path):
    fake_agy.set({"fork": {"result": {"sessionId": "agy-fork-7"}}})
    cred = HarnessCredential(backend="antigravity", auth_type="oauth", home_dir=str(tmp_path / "home"))
    art = await agy._fork_copy(
        user_id=None,
        parent_working_dir=str(tmp_path / "parent"),
        parent_resume_id="sess-1",
        parent_credential=cred,
        dest_working_dir=str(tmp_path / "child"),
        new_resume_id="hint",
    )
    assert art.resume_id == "agy-fork-7" and not art.needs_replay
    (load,) = fake_agy.received("session/load")
    assert load["params"]["sessionId"] == "sess-1"
    (fork,) = fake_agy.received("session/fork")
    assert fork["params"] == {
        "sessionId": "sess-1", "cwd": str(tmp_path / "child"), "mcpServers": [],
    }
    assert fake_agy.argv[-2:] == ["--gemini-dir", str(tmp_path / "home" / ".gemini")]


@pytest.mark.asyncio
async def test_fork_of_a_session_agy_lost_falls_back_to_replay(fake_agy, tmp_path):
    fake_agy.set({"load": {"error": {"code": -32002, "message": "Session not found: sess-1"}}})
    art = await agy._fork_copy(
        user_id=None,
        parent_working_dir=str(tmp_path),
        parent_resume_id="sess-1",
        dest_working_dir=str(tmp_path / "child"),
        new_resume_id="hint",
    )
    assert art.resume_id is None and art.needs_replay
    assert fake_agy.received("session/fork") == []


@pytest.mark.asyncio
async def test_fork_of_a_session_that_never_ran_is_a_replay(tmp_path):
    art = await agy._fork_copy(
        user_id=None,
        parent_working_dir=str(tmp_path),
        parent_resume_id=None,
        dest_working_dir=str(tmp_path / "child"),
        new_resume_id="hint",
    )
    assert art.needs_replay


@pytest.mark.asyncio
async def test_a_fork_exchange_refuses_permission_and_stops_the_agent(fake_agy, tmp_path):
    fake_agy.set({"on_stdin_eof": "exit"})

    async def body(conn: acp.AcpConnection) -> Any:
        return await conn.request("session/fork", {"sessionId": "s", "cwd": str(tmp_path), "mcpServers": []})

    from server.harness.run import acp_exchange

    got = await acp_exchange(None, [fake_agy.path, "acp"], {"cwd": str(tmp_path)}, body, timeout=10)
    assert got == {"sessionId": "agy-fork-1"}


@pytest.mark.asyncio
async def test_a_wedged_fork_exchange_is_killed_at_its_timeout(fake_agy, tmp_path):
    fake_agy.set({"on_stdin_eof": "hang"})

    async def body(conn: acp.AcpConnection) -> Any:
        await asyncio.sleep(60)

    from server.harness.run import acp_exchange

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            acp_exchange(None, [fake_agy.path, "acp"], {"cwd": str(tmp_path)}, body, timeout=0.5),
            timeout=15,
        )


# --------------------------------------------------------------------------- #
# What a profile must say to be one
# --------------------------------------------------------------------------- #


def test_an_acp_profile_needs_its_binding_and_only_it_has_one():
    import dataclasses

    p = get_harness("antigravity").profile
    with pytest.raises(ValueError, match="AcpBinding"):
        dataclasses.replace(p, acp=None)
    with pytest.raises(ValueError, match="AcpBinding"):
        dataclasses.replace(p, stdin_mode=StdinMode.STREAM_JSON)


def test_a_home_dir_credential_needs_its_home_and_marker():
    import dataclasses

    p = get_harness("antigravity").profile
    with pytest.raises(ValueError, match="credential_home"):
        dataclasses.replace(p, credential_home=None)
    with pytest.raises(ValueError, match="credential_marker"):
        dataclasses.replace(p, credential_marker="")
    with pytest.raises(ValueError, match="credential_home"):
        dataclasses.replace(get_harness("claude-code").profile, credential_marker="x")
