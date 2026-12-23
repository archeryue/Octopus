"""The `antigravity` profile: Google's Antigravity CLI (`agy`) over ACP.

Everything here is a fact about agy, established on real signed-in turns
(antigravity-backend.md §1): how a turn's session is opened, what its tool
calls are called and carry, how a command's output is wrapped, which errors
mean what. The protocol is `acp.py`'s and the conversation with the process
is the engine's (`run.py`, `StdinMode.ACP`); this file is only the mapping.

agy's tools are mapped onto the vocabulary the transcript, the Ledger and the
`octox` cards already read — `Bash`, `Write`, `Edit`, `Read`, `WebSearch`,
`mcp__<server>__<tool>`, `Task` — as Codex's are, so nothing above the
harness learns a third set of names.
"""

from __future__ import annotations

import difflib
import json
import logging
import posixpath
import re
from collections.abc import Mapping
from typing import Any

from ..runtime import get_runtime
from .acp import (
    CLIENT_CAPABILITIES,
    MODEL_SET,
    PROTOCOL_VERSION,
    SESSION_OPENED,
    TURN_END,
    TURN_FAILED,
    AcpConnection,
    AcpError,
    AcpTurnSpec,
    ToolPolicy,
)
from .events import (
    HarnessCredential,
    HarnessEvent,
    HistoryUsage,
    SubagentUpdate,
    TokenCounts,
    TurnUsage,
    UsageHistoryContext,
)
from .harness import Harness
from .login import LoginMethod
from .profile import (
    AcpBinding,
    EventParser,
    McpServerEntry,
    OneShotContext,
    ParseOutput,
    RuntimeProfile,
    StdinMode,
    TurnContext,
)
from .registry import register
from .run import oneshot_cwd

logger = logging.getLogger(__name__)

BACKEND = "antigravity"
BINARY = "agy"

# A credential is a home directory holding `.gemini/` — agy's whole state,
# sign-in included (`.gemini/antigravity-cli/antigravity-oauth-token`). ACP
# takes the directory as `--gemini-dir`; print mode has no such flag and reads
# `$HOME/.gemini`, so the one-shot gets the home as HOME. One directory per
# credential is the whole isolation, as CODEX_HOME is for Codex.
GEMINI_SUBDIR = ".gemini"


# What every agy process gets. agy updates itself by rewriting its own
# executable in place (seen 2026-12-09: a print-mode run replaced 1.5.26 with
# 1.5.27 between two probes), so a deployed image would drift from the build
# that was verified. Only the exact value `true` switches it off — `1` does
# not (agy's own log says which).
AGY_ENV: dict[str, str] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}

# Google's update manifest for agy on linux/x64: `{version, url, sha512}`.
# The Dockerfile pins a build from it; the health check compares against it.
RELEASE_MANIFEST = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/linux_amd64.json"
)


def gemini_dir(credential: HarnessCredential | None) -> str | None:
    if credential is None or not credential.home_dir:
        return None
    return posixpath.join(credential.home_dir, GEMINI_SUBDIR)


# ------------------------------------------------------------------ the turn


def build_turn_argv(ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
    """`agy acp`: the stdio ACP server. Everything about the turn travels in
    the conversation (`acp_turn`), so argv is only where agy's state lives.

    `--process-per-session` serves the session from its own worker, the shape
    every probe ran; `--disable-telemetry` because Octopus's turns are not
    Google's to collect. Permissions are *not* skipped: each request is
    answered by the agent's tool policy (antigravity-backend.md §4).
    """
    argv = [BINARY, "acp", "--process-per-session", "--disable-telemetry"]
    gdir = gemini_dir(ctx.credential)
    if gdir:
        argv += ["--gemini-dir", gdir]
    return argv, {"cwd": ctx.working_dir, "env": dict(AGY_ENV)}


def _mcp_entry(e: McpServerEntry) -> dict[str, Any]:
    """One ACP `mcpServers` item. agy passes `headers` to the server verbatim
    (§1), which is where the session bearer goes, as for Claude."""
    return {
        "type": "http",
        "name": e.key,
        "url": e.url,
        "headers": [{"name": "Authorization", "value": f"Bearer {e.credential}"}],
    }


def acp_turn(ctx: TurnContext) -> AcpTurnSpec:
    """The params `session/new` and `session/load` share. The system prompt
    is agy's own extension, appended to agy's prompt rather than replacing it
    — the same relation `--append-system-prompt` has for Claude — and sent on
    load too, because a new process does not remember it."""
    return AcpTurnSpec(
        session_params={
            "cwd": ctx.working_dir,
            "mcpServers": [_mcp_entry(e) for e in ctx.mcp_servers],
            "_meta": {"antigravity": {"systemPrompt": {"append": ctx.system_prompt}}},
        },
        model=ctx.model,
        policy=ToolPolicy.of(ctx.tool_allow, ctx.tool_deny),
    )


# ------------------------------------------------------------------ tool names


def octopus_tool(name: str | None, args: Any) -> tuple[str, dict[str, Any]]:
    """An agy tool call as the transcript shows it: (name, input)."""
    a = args if isinstance(args, Mapping) else {}
    if name == "run_command":
        tool_input: dict[str, Any] = {"command": a.get("CommandLine", "")}
        if a.get("toolSummary"):
            tool_input["description"] = a["toolSummary"]
        return "Bash", tool_input
    if name == "write_file":
        return "Write", {"file_path": a.get("Path", ""), "content": a.get("Content", "")}
    if name == "edit_file":
        return "Edit", {
            "file_path": a.get("Path", ""),
            "old_string": a.get("Target", ""),
            "new_string": a.get("Replacement", ""),
        }
    if name == "read_file":
        return "Read", {"file_path": a.get("Path", "")}
    if name == "search_web":
        tool_input = {"query": a.get("query", "")}
        if a.get("domain"):
            tool_input["allowed_domains"] = [a["domain"]]
        return "WebSearch", tool_input
    if name == "call_mcp_tool":
        arguments = a.get("Arguments")
        return (
            f"mcp__{a.get('ServerName', '')}__{a.get('ToolName', '')}",
            dict(arguments) if isinstance(arguments, Mapping) else {},
        )
    if name == "invoke_subagent":
        return "Task", {
            "description": a.get("Role", ""),
            "prompt": a.get("Prompt", ""),
            "subagent_type": a.get("TypeName", ""),
        }
    return name or "tool", dict(a)


def tool_identity(tool_call: dict[str, Any]) -> tuple[str, str | None]:
    """What a permission request is for, for the tool policy: the name the
    transcript shows and the argument a `Tool(arg)` entry matches."""
    name, tool_input = octopus_tool(tool_call.get("name"), tool_call.get("args") or tool_call.get("rawInput"))
    argument = tool_input.get("command") if name == "Bash" else tool_input.get("file_path")
    return name, argument if isinstance(argument, str) else None


def busy_refusal(code: int, message: str) -> bool:
    """agy's refusal of a prompt sent while the running one waits on an answer:
    "Can't add this prompt to session …: the running prompt is waiting for a
    permission or question answer; answer it or send session/cancel, then send
    this prompt again" (-32603, agy 1.5.26). A steer that lands while Octopus
    is answering a permission request gets it; it is sent again once the
    answer is given (antigravity-backend.md §1)."""
    return code == -32603 and "waiting for a permission or question answer" in message


# `Command exited with code N.\n\nCommand output:\n…` — the wrapper agy puts
# round every command's output (§1); the transcript shows the output.
_COMMAND_HEADER = re.compile(r"\ACommand exited with code -?\d+\.\n\n(?:Command output:\n)?")


def _command_output(raw: Mapping[str, Any]) -> str:
    text = str(raw.get("output") or "").replace("\r\n", "\n")
    return _COMMAND_HEADER.sub("", text, count=1)


def _content_text(update: Mapping[str, Any]) -> str:
    """The readable result of a finished tool call: its text blocks, or for
    a file tool, the diff it made."""
    parts: list[str] = []
    for block in update.get("content") or []:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "content":
            inner = block.get("content") or {}
            if isinstance(inner, Mapping) and inner.get("type") == "text":
                parts.append(str(inner.get("text") or ""))
        elif block.get("type") == "diff":
            path = str(block.get("path") or "")
            old = str(block.get("oldText") or "")
            new = str(block.get("newText") or "")
            parts.append(
                "".join(
                    difflib.unified_diff(
                        old.splitlines(keepends=True),
                        new.splitlines(keepends=True),
                        fromfile=path if block.get("oldText") is not None else "/dev/null",
                        tofile=path,
                    )
                )
                or f"Wrote {path}"
            )
    return "\n".join(p for p in parts if p)


def _questions(args: Any) -> list[dict[str, Any]]:
    """agy's `ask_question` questions in the shape the question form reads."""
    out: list[dict[str, Any]] = []
    for q in (args or {}).get("questions") or [] if isinstance(args, Mapping) else []:
        if not isinstance(q, Mapping):
            continue
        out.append(
            {
                "question": str(q.get("question") or ""),
                "multiSelect": bool(q.get("is_multi_select")),
                "options": [
                    {"label": str(o), "description": ""}
                    for o in (q.get("options") or [])
                    if str(o)
                ],
            }
        )
    return out


# ------------------------------------------------------------------ the parser


class AntigravityEventParser(EventParser):
    """`session/update` notifications (plus the engine's synthetic turn
    notifications, `acp.py`) → HarnessEvents.

    Text arrives in chunks: each becomes a `text_delta` for the live view, and
    the whole block becomes one `text` when anything else happens — the shape
    Claude's stream has, so the UI replaces its buffer with the final block.
    A tool call is reported many times (pending → in_progress → completed);
    it becomes one `tool_use` the first time it is seen and one `tool_result`
    when it finishes.
    """

    def __init__(self) -> None:
        self._session_id: str | None = None
        # The model the session runs (`session/new`'s, or the one set after
        # it), what each turn's usage is counted under (usage.md §4).
        self._model: str | None = None
        self._text: list[str] = []
        self._thought: list[str] = []
        self._started: dict[str, str] = {}   # toolCallId -> agy tool name
        self._finished: set[str] = set()

    # -- buffered blocks

    def _flush(self) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        if self._thought:
            text = "".join(self._thought)
            self._thought = []
            if text.strip():
                events.append(HarnessEvent(type="thinking", content=text))
        if self._text:
            text = "".join(self._text)
            self._text = []
            if text.strip():
                events.append(HarnessEvent(type="text", content=text))
        return events

    def _turn_usage(self, usage: Any) -> TurnUsage | None:
        """A settled `session/prompt`'s `usage` — this turn's alone; ACP's
        `inputTokens` leaves out the cached part, `outputTokens` includes the
        thinking (checked against agy 2026-12-23)."""
        if not isinstance(usage, dict) or not usage:
            return None

        def n(key: str) -> int:
            v = usage.get(key)
            return v if isinstance(v, int) and v > 0 else 0

        return TurnUsage(
            model=self._model,
            turn=TokenCounts(
                input=n("inputTokens"),
                cache_write_5m=n("cachedWriteTokens"),
                cache_read=n("cachedReadTokens"),
                output=n("outputTokens"),
                reasoning=n("thoughtTokens"),
            ),
        )

    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        method = obj.get("method")
        params = obj.get("params") or {}

        if method == SESSION_OPENED:
            self._session_id = params.get("sessionId") or self._session_id
            models = params.get("models")
            current = models.get("currentModelId") if isinstance(models, dict) else None
            if isinstance(current, str) and current:
                self._model = current
            return ParseOutput(
                events=[HarnessEvent(type="session_started", session_id=self._session_id)]
            )

        if method == MODEL_SET:
            model = params.get("modelId")
            if isinstance(model, str) and model:
                self._model = model
            return ParseOutput()

        if method == TURN_END:
            events = self._flush()
            reason = params.get("stopReason")
            usage = params.get("usage") or {}
            if reason in ("end_turn", "cancelled", None):
                events.append(
                    HarnessEvent(
                        type="result",
                        session_id=self._session_id,
                        num_turns=1,
                        usage=self._turn_usage(usage),
                        raw={"usage": usage, "stopReason": reason},
                    )
                )
            else:
                # max_tokens / max_turn_requests / refusal: the turn stopped
                # short of an answer, and the person should be told why.
                events.append(
                    HarnessEvent(
                        type="result",
                        session_id=self._session_id,
                        is_error=True,
                        content=f"The turn stopped: {reason}",
                        usage=self._turn_usage(usage),
                        raw={"usage": usage, "stopReason": reason},
                    )
                )
            return ParseOutput(events=events, end_of_stream=True)

        if method == TURN_FAILED:
            events = self._flush()
            events.append(
                HarnessEvent(
                    type="result",
                    session_id=self._session_id,
                    is_error=True,
                    content=str(params.get("message") or "The agent failed"),
                    raw=dict(params),
                )
            )
            return ParseOutput(events=events, end_of_stream=True)

        if method != "session/update":
            return ParseOutput()
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")

        if kind == "agent_message_chunk":
            text = _chunk_text(update)
            if not text:
                return ParseOutput()
            events = []
            if self._thought:
                events = self._flush()
            self._text.append(text)
            events.append(HarnessEvent(type="text_delta", content=text))
            return ParseOutput(events=events)

        if kind == "agent_thought_chunk":
            text = _chunk_text(update)
            if not text:
                return ParseOutput()
            events = self._flush() if self._text else []
            self._thought.append(text)
            return ParseOutput(events=events)

        if kind in ("tool_call", "tool_call_update"):
            return ParseOutput(events=self._flush() + self._tool_events(update))

        # usage_update, session_info_update, available_commands_update,
        # config_option_update, current_mode_update, plan, user_message_chunk:
        # state of agy's own UI, nothing the transcript shows.
        return ParseOutput()

    # -- tool calls

    def _tool_events(self, update: Mapping[str, Any]) -> list[HarnessEvent]:
        call_id = str(update.get("toolCallId") or "")
        if not call_id:
            return []
        name = update.get("name") or self._started.get(call_id)
        args = update.get("args") if update.get("args") is not None else update.get("rawInput")
        events: list[HarnessEvent] = []

        if call_id not in self._started and name:
            self._started[call_id] = name
            events += self._start_events(call_id, name, args, update)

        status = update.get("status")
        if status in ("completed", "failed") and call_id not in self._finished:
            self._finished.add(call_id)
            events += self._finish_events(call_id, self._started.get(call_id) or name, update, failed=status == "failed")
        return events

    def _start_events(
        self, call_id: str, name: str, args: Any, update: Mapping[str, Any]
    ) -> list[HarnessEvent]:
        if name == "ask_question":
            # agy's own question to the person (§5): the call stays pending,
            # the turn ends, and the next prompt is the answer — which is
            # what an Octopus question answered as a turn is.
            return [
                HarnessEvent(
                    type="question_request",
                    tool_name="AskUserQuestion",
                    tool_use_id=call_id,
                    tool_input={"questions": _questions(args)},
                    raw=dict(update),
                )
            ]
        tool_name, tool_input = octopus_tool(name, args)
        events = [
            HarnessEvent(
                type="tool_use",
                tool_name=tool_name,
                tool_use_id=call_id,
                tool_input=tool_input,
                raw=dict(update),
            )
        ]
        if name == "invoke_subagent":
            events.append(
                HarnessEvent(
                    type="subagent",
                    subagent=SubagentUpdate(
                        task_id=call_id,
                        tool_use_id=call_id,
                        status="running",
                        name=str(tool_input.get("subagent_type") or "sub-agent"),
                        description=str(tool_input.get("description") or ""),
                        prompt=str(tool_input.get("prompt") or ""),
                    ),
                    raw=dict(update),
                )
            )
        return events

    def _finish_events(
        self, call_id: str, name: str | None, update: Mapping[str, Any], *, failed: bool
    ) -> list[HarnessEvent]:
        if name == "ask_question":
            return []
        raw_output = update.get("rawOutput")
        raw_output = raw_output if isinstance(raw_output, Mapping) else {}
        if name == "run_command" and "output" in raw_output:
            content = _command_output(raw_output)
            exit_code = raw_output.get("exit_code")
            is_error = failed or (isinstance(exit_code, int) and exit_code != 0)
        else:
            content = _content_text(update)
            is_error = failed
        events = [
            HarnessEvent(
                type="tool_result",
                tool_use_id=call_id,
                content=content,
                is_error=is_error,
                raw=dict(update),
            )
        ]
        if name == "invoke_subagent":
            # agy streams none of a sub-agent's own steps (§1): the card has
            # a start and an end. The end carries whatever text agy attached
            # — none, on every recorded run; what the sub-agent returned goes
            # to the model, and reaches the person in its answer.
            events.append(
                HarnessEvent(
                    type="subagent",
                    subagent=SubagentUpdate(
                        task_id=call_id,
                        tool_use_id=call_id,
                        status="failed" if failed else "completed",
                        summary=content,
                    ),
                    raw=dict(update),
                )
            )
        return events


def _chunk_text(update: Mapping[str, Any]) -> str:
    content = update.get("content") or {}
    if isinstance(content, Mapping) and content.get("type") == "text":
        return str(content.get("text") or "")
    return ""


# ------------------------------------------------------------------ paths, shell


_WRITING_TOOLS = ("Write", "Edit")


def _paths_of_call(tool_name: str | None, tool_input: Any) -> list[str]:
    if tool_name not in _WRITING_TOOLS or not isinstance(tool_input, Mapping):
        return []
    path = tool_input.get("file_path")
    return [path] if isinstance(path, str) and path else []


def written_paths(event: HarnessEvent) -> list[str]:
    """`write_file` / `edit_file`, as the `Write` / `Edit` calls they are
    shown as; agy names the path absolute, as the Ledger wants."""
    if event.type != "tool_use":
        return []
    return _paths_of_call(event.tool_name, event.tool_input)


def history_written_paths(row: dict[str, Any]) -> list[str]:
    if row.get("type") != "tool_use":
        return []
    return _paths_of_call(row.get("tool_name"), row.get("tool_input"))


def shell_command(tool_name: str | None, tool_input: Any) -> str | None:
    """`run_command`'s command line, shown as a `Bash` call: agy runs it as
    written, with no wrapper to take off."""
    if tool_name != "Bash" or not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command")
    return command if isinstance(command, str) else None


# ------------------------------------------------------------------ one-shot


def build_oneshot_argv(ctx: OneShotContext) -> tuple[list[str], dict[str, Any]]:
    """`agy -p` — print mode, one answer, no session kept. It has no
    `--gemini-dir`, so the credential's home is HOME (see GEMINI_SUBDIR)."""
    argv = [BINARY, "-p", ctx.prompt, "--output-format", "json", "--disable-slash-commands"]
    if ctx.model:
        argv += ["--model", ctx.model]
    env: dict[str, str] = dict(AGY_ENV)
    if ctx.credential is not None and ctx.credential.home_dir:
        env["HOME"] = ctx.credential.home_dir
    return argv, {"cwd": ctx.working_dir or oneshot_cwd(ctx), "env": env}


def parse_oneshot_stdout(stdout: str) -> str:
    """Print mode's one JSON object: `{"status": "SUCCESS", "response": …}`.
    Anything else — `status: ERROR`, no JSON — is no answer, which the caller
    reports as an empty one-shot."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("status") == "SUCCESS":
            return str(obj.get("response") or "").strip()
        return ""
    return ""


# ------------------------------------------------------------------ fork


async def _fork_prepare_replay(
    messages: list[Any],
    working_dir: str,
    resume_id_hint: str | None,
    fork_id: str,
) -> Any:
    """`/rewind` (HISTORY_REPLAY, session-rewind.md §5.3.2): agy can fork a
    conversation but not cut one at an earlier message, so the first fork
    turn carries the history up to the branch point in its prompt, as on
    Codex. The real session id arrives with that turn."""
    from .fork import ForkArtifact

    return ForkArtifact(resume_id=None, needs_replay=True)


# A fork loads the parent (replaying it) before forking; a long conversation
# replays in seconds, and this bounds a wedged agent.
_FORK_TIMEOUT_S = 120.0


async def _fork_copy(
    *,
    user_id: str | None,
    parent_working_dir: str,
    parent_resume_id: str | None,
    parent_credential: Any = None,
    dest_working_dir: str,
    new_resume_id: str,
) -> Any:
    """`/fork` (session-fork.md): agy's own `session/fork`, which copies the
    whole conversation into a new session whose `cwd` is the fork's copied
    working directory. agy names the new session itself, so `new_resume_id`
    (the caller's hint) is not used and the artifact carries agy's id.

    The parent is loaded first: a fork is of a session the process has open.
    A parent agy no longer has (`Session not found`) or one that never ran a
    turn falls back to replay, as every backend's copy does."""
    from .fork import ForkArtifact
    from .run import acp_exchange

    if not parent_resume_id:
        return ForkArtifact(resume_id=None, needs_replay=True)
    argv = [BINARY, "acp", "--process-per-session", "--disable-telemetry"]
    gdir = gemini_dir(parent_credential)
    if gdir:
        argv += ["--gemini-dir", gdir]

    async def fork(conn: AcpConnection) -> str | None:
        await conn.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": CLIENT_CAPABILITIES},
        )
        try:
            await conn.request(
                "session/load",
                {"sessionId": parent_resume_id, "cwd": parent_working_dir, "mcpServers": []},
            )
        except AcpError as e:
            if any(p in e.message.lower() for p in _STALE_SESSION_PATTERNS):
                return None
            raise
        forked = await conn.request(
            "session/fork",
            {"sessionId": parent_resume_id, "cwd": dest_working_dir, "mcpServers": []},
        )
        sid = (forked or {}).get("sessionId")
        return str(sid) if sid else None

    sid = await acp_exchange(
        user_id, argv, {"cwd": dest_working_dir, "env": dict(AGY_ENV)}, fork, timeout=_FORK_TIMEOUT_S
    )
    if not sid:
        return ForkArtifact(resume_id=None, needs_replay=True)
    return ForkArtifact(resume_id=sid, needs_replay=False)


# ------------------------------------------------------------------ errors

# Lowercased substrings, matched by `Harness.is_*_error` (§3). From agy's own
# answers: `-32000 Authentication required` for no, expired or invalid
# sign-in, and the binary's "authentication expired; please sign in again".
_AUTH_ERROR_PATTERNS = (
    "authentication required",
    "authentication expired",
    "please sign in again",
)
# `-32002 Session not found: <id>` from `session/load` (probe 6).
_STALE_SESSION_PATTERNS = ("session not found",)
# `-32602 Unknown model ID: <id>` from `session/set_model`.
_PERMANENT_ERROR_PATTERNS = ("unknown model id",)
# The provider or the network, not the request and not the person's quota:
# retried with backoff. Quota ("You have exhausted your quota on this model.")
# is deliberately absent — it is the person's limit, never retried, and its
# own words reach them as the turn's error.
_TRANSIENT_ERROR_PATTERNS = (
    "overloaded",
    "service unavailable",
    "temporarily unavailable",
    "code = unavailable",
    "deadline exceeded",
    "internal server error",
    "bad gateway",
    "gateway timeout",
    "connection reset",
    "connection refused",
)


# ------------------------------------------------------------------ sign-in


class _AgyLoginDriver:
    """Antigravity's sign-in: an OAuth redirect to the person (they open the
    link and paste the code), carried out by agy itself against the
    credential's home (`antigravity_login.py`). Owns the on-disk cleanup, so
    deleting the credential revokes the sign-in."""

    method = LoginMethod.oauth_redirect

    async def start(
        self,
        label: str | None = None,
        *,
        reauth_credential_id: str | None = None,
        user_id: str | None,
    ):
        from ..antigravity_login import agy_login_manager

        return await agy_login_manager.start(
            label, reauth_credential_id=reauth_credential_id, user_id=user_id
        )

    async def submit_code(self, login_id: str, code: str):
        from ..antigravity_login import agy_login_manager

        return await agy_login_manager.submit_code(login_id, code)

    def get(self, login_id: str):
        from ..antigravity_login import agy_login_manager

        return agy_login_manager.get(login_id)

    async def cancel(self, login_id: str) -> None:
        from ..antigravity_login import agy_login_manager

        await agy_login_manager.cancel(login_id)

    async def cleanup_credential(self, tenant: str | None, credential_id: str) -> None:
        from ..antigravity_login import remove_antigravity_home

        await remove_antigravity_home(tenant, credential_id)


def _credential_home(tenant: str | None, credential_id: str) -> str:
    from ..antigravity_login import antigravity_home_for

    return antigravity_home_for(tenant, credential_id)


# ------------------------------------------------------------ usage history
#
# agy keeps each conversation as a SQLite file, `<home>/.gemini/antigravity-cli/
# conversations/<session id>.db`, one `gen_metadata` row per model generation:
# a protobuf whose message 1 holds the usage (field 4) and the model (field
# 19). Fields read on 2026-12-23 against two turns whose ACP-reported usage
# matched them one for one: 2 input (uncached), 3 output (thinking included),
# 5 cache read, 9 thinking (usage.md §6.2). A generation has no time; the
# conversation's steps do (metadata field 1, field 1: epoch seconds), and a
# generation is placed between the first and the last by its index.


def _varint(b: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = b[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, i


def _proto_fields(b: bytes) -> dict[int, list[Any]]:
    """A protobuf message's fields, by number: ints for varints, bytes for
    length-delimited ones (fixed-width ones are skipped)."""
    out: dict[int, list[Any]] = {}
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        number, wire = key >> 3, key & 7
        value: Any
        if wire == 0:
            value, i = _varint(b, i)
        elif wire == 2:
            length, i = _varint(b, i)
            value = b[i:i + length]
            i += length
        elif wire == 1:
            i += 8
            continue
        elif wire == 5:
            i += 4
            continue
        else:
            raise ValueError(f"wire type {wire}")
        out.setdefault(number, []).append(value)
    return out


def _first(fields: dict[int, list[Any]], number: int, kind: type) -> Any:
    for value in fields.get(number, ()):
        if isinstance(value, kind):
            return value
    return None


def conversation_usage(
    generations: list[tuple[int, bytes]],
    step_times: list[int],
    *,
    session_id: str,
    credential_id: str | None = None,
) -> list[HistoryUsage]:
    """The usage records of one conversation: one per generation."""
    from datetime import UTC, datetime

    if not step_times:
        return []
    first, last = min(step_times), max(step_times)
    n = max(len(generations) - 1, 1)
    out: list[HistoryUsage] = []
    for position, (idx, data) in enumerate(sorted(generations)):
        try:
            message = _first(_proto_fields(data), 1, bytes)
            if message is None:
                continue
            fields = _proto_fields(message)
            raw_usage = _first(fields, 4, bytes)
            if raw_usage is None:
                continue
            u = _proto_fields(raw_usage)
            model_raw = _first(fields, 19, bytes)
            model = model_raw.decode("utf-8", errors="replace") if model_raw else None
        except (ValueError, IndexError):
            continue

        def n_(number: int, u: dict[int, list[Any]] = u) -> int:
            v = _first(u, number, int)
            return v if isinstance(v, int) else 0

        counts = TokenCounts(
            input=n_(2), cache_read=n_(5), output=n_(3), reasoning=n_(9)
        )
        if not counts.total():
            continue
        at = first + (last - first) * position / n
        out.append(HistoryUsage(
            source="agy_conversation",
            source_key=f"{session_id}:{idx}",
            at=datetime.fromtimestamp(at, UTC).isoformat(),
            model=model,
            counts=counts,
            engine_session=session_id,
            credential_id=credential_id,
        ))
    return out


def _read_conversation(path: str) -> tuple[list[tuple[int, bytes]], list[int]]:
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        generations = [(int(i), bytes(d)) for i, d in conn.execute("SELECT idx, data FROM gen_metadata") if d]
        times: list[int] = []
        for (meta,) in conn.execute("SELECT metadata FROM steps"):
            if not meta:
                continue
            try:
                stamp = _first(_proto_fields(bytes(meta)), 1, bytes)
                seconds = _first(_proto_fields(stamp), 1, int) if stamp else None
            except (ValueError, IndexError):
                continue
            if isinstance(seconds, int) and seconds > 0:
                times.append(seconds)
        return generations, times
    finally:
        conn.close()


async def _usage_history(ctx: UsageHistoryContext) -> Any:
    """Every conversation store in each sign-in's home. A store is copied out
    of the runtime (with its write-ahead log) and opened read-only here."""
    import asyncio
    import os
    import tempfile

    rt = get_runtime()
    for cred, home in ctx.homes:
        root = posixpath.join(home, ".gemini", "antigravity-cli", "conversations")
        for path in await rt.glob(ctx.tenant, root, "*.db"):
            session_id = posixpath.basename(path)[:-3]
            with tempfile.TemporaryDirectory() as tmp:
                local = os.path.join(tmp, "c.db")
                try:
                    with open(local, "wb") as f:
                        f.write(await rt.read_file(ctx.tenant, path))
                    if await rt.stat(ctx.tenant, path + "-wal") is not None:
                        with open(local + "-wal", "wb") as f:
                            f.write(await rt.read_file(ctx.tenant, path + "-wal"))
                    generations, times = await asyncio.to_thread(_read_conversation, local)
                except Exception:  # noqa: BLE001 — one unreadable store skips only itself
                    logger.warning("could not read agy conversation %s for usage", session_id)
                    continue
            for record in conversation_usage(
                generations, times, session_id=session_id, credential_id=cred
            ):
                yield record


# ------------------------------------------------------------------ profile

# What the `octox` guide's background-task section adds for agy's shell:
# `run_command` hands a command that outlives its `WaitMsBeforeAsync` (1–5 s
# in every probe) to the background and checks on it later
# (`command_status`), so a long command looks finished before it is.
_SHELL_NOTE = """\
Use `octox bg run` for those, never your own shell tool: it moves a command \
that runs past a few seconds into the background by itself and checks back on \
it later, so a long command looks finished before it is and its output can be \
lost. Your shell tool is for what is surely under ten seconds — `ls`, `git \
status`, one grep."""

ANTIGRAVITY = RuntimeProfile(
    backend=BACKEND,
    binary=BINARY,
    display_name="Antigravity",
    sign_in_with="Google",
    cli_env=AGY_ENV,
    shell_note=_SHELL_NOTE,
    credential_style="home_dir",
    credential_home=_credential_home,
    credential_marker=posixpath.join(GEMINI_SUBDIR, "antigravity-cli", "antigravity-oauth-token"),
    premature_exit_recovery=False,
    stdin_mode=StdinMode.ACP,
    acp=AcpBinding(turn=acp_turn, tool_identity=tool_identity, busy_refusal=busy_refusal),
    build_turn_argv=build_turn_argv,
    new_event_parser=AntigravityEventParser,
    build_oneshot_argv=build_oneshot_argv,
    parse_oneshot_stdout=parse_oneshot_stdout,
    auth_error_patterns=_AUTH_ERROR_PATTERNS,
    transient_error_patterns=_TRANSIENT_ERROR_PATTERNS,
    permanent_error_patterns=_PERMANENT_ERROR_PATTERNS,
    stale_session_patterns=_STALE_SESSION_PATTERNS,
    # agy has memory of its own ("knowledge"), kept in its home — per
    # credential, not per agent. The agent's memory is Octopus's canonical
    # directory, so agy is told where it is, as Codex is.
    injects_memory_prompt=True,
    skills="listed",
    own_skill_dirs=lambda home: [("Antigravity's own, for this sign-in", f"{home}/.gemini/config/skills")] if home else [],
    workdir_skills=".agents/skills",
    can_fork=True,  # /rewind: HISTORY_REPLAY; /fork: agy's own session/fork
    fork_prepare=_fork_prepare_replay,
    fork_copy=_fork_copy,
    usage_history=_usage_history,
    # A failed fork saga leaves nothing of ours: agy names a forked session
    # itself, so nothing exists under the caller's hint to sweep.
    fork_cleanup=None,
    # The subscription decides the list (`session/new` returns it), and it
    # holds Claude models as well as Gemini ones. These are the defaults a
    # Google AI subscription offered on 2026-12-08; `/model` takes any id agy
    # accepts, and an unknown one fails the turn naming it.
    models=(
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-carbon-high",
        "gemini-4-hydrogen-high",
    ),
    npm_package=None,  # not on npm: a signed binary from Google's updater
    release_manifest=RELEASE_MANIFEST,
    # The build id and the sha512 come from the same manifest as the version:
    # the tarball's path names the build, and the image checks the sha.
    image_pins=("AGY_VERSION", "AGY_BUILD", "AGY_SHA512"),
    login=_AgyLoginDriver(),
    transcript_codec=None,  # no handoff/pull transcript format
    written_paths=written_paths,
    history_written_paths=history_written_paths,
    shell_command=shell_command,
)

register(Harness(ANTIGRAVITY))
