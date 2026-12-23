"""The Codex runtime profile.

Everything Codex-specific as data + collaborators behind the `CODEX`
`RuntimeProfile`: rendering a turn into a `codex exec --json` command (MCP
servers as `-c mcp_servers.*` TOML overrides, developer_instructions, the
exec-flags-before-`resume` ordering), normalizing its event stream, the
one-shot call (D2: non-interactive `codex exec`, final agent message text
extracted from the stream), and — wired in Phase 4 — the device-code login
driver. Codex has no transcript codec (handoff/pull unsupported).

Ported faithfully from the former `backends/codex.py`. Shared per-turn
assembly happens upstream in `assembly.py`; `build_turn_argv` only renders
the neutral `TurnContext`.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
import shlex
from datetime import datetime
from typing import Any

from ..runtime import get_runtime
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
    EventParser,
    OneShotContext,
    ParseOutput,
    RuntimeProfile,
    StdinMode,
    TurnContext,
)
from .registry import register
from .run import oneshot_cwd

logger = logging.getLogger(__name__)


def _toml_basic_string(value: str) -> str:
    """Render `value` as a TOML basic string for `-c key=<value>` overrides
    (codex parses the value as TOML). Mirrors VM0's quote_toml_basic_string."""
    out = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    out = "".join(c if (ord(c) >= 0x20 or c in "") else f"\\u{ord(c):04x}" for c in out)
    return f'"{out}"'


def _apply_home_dir(env: dict[str, str], credential: HarnessCredential | None) -> None:
    """Apply a home_dir credential. CODEX_HOME isolates the subscription
    login (auth.json) and is where codex persists its own token refresh; a
    per-credential dir overrides the host default ~/.codex."""
    if credential is not None and credential.home_dir:
        env["CODEX_HOME"] = credential.home_dir


def _apply_mcp_bearers(env: dict[str, str], ctx: TurnContext) -> None:
    """Put each HTTP MCP server's bearer where Codex will look for it.

    `_mcp_config_args` tells Codex the *name* of an env var per server
    (`bearer_token_env_var`); this defines those vars. Claude needs no
    equivalent because it takes the credential inline as a header — the
    difference is Codex's, and it stops here at the profile boundary."""
    for e in ctx.mcp_servers:
        env[_bearer_env_var(e.key)] = e.credential


def _mcp_config_args(ctx: TurnContext) -> list[str]:
    """`-c mcp_servers.<key>.*` overrides for the assembled MCP servers. We
    use per-invocation `-c` overrides (not a config.toml) so per-session
    callback env stays per-session while CODEX_HOME remains the stable
    per-credential auth dir."""
    args: list[str] = []
    for e in ctx.mcp_servers:
        base = f"mcp_servers.{e.key}"
        # Codex takes a URL plus the NAME OF AN ENV VAR to read the bearer
        # from; unlike Claude there is no way to pass an arbitrary header.
        # That asymmetry is why the session identity rides in the credential
        # itself; see McpServerEntry. The var is per-key so two connector
        # installations never read each other's.
        args += ["-c", f"{base}.url={_toml_basic_string(e.url)}"]
        args += [
            "-c",
            f"{base}.bearer_token_env_var={_toml_basic_string(_bearer_env_var(e.key))}",
        ]
    return args


def _bearer_env_var(key: str) -> str:
    """The env var Codex reads an HTTP MCP server's bearer from. Per-key so
    namespaces stay isolated; uppercased because env vars conventionally are,
    and `-` is not legal in a shell identifier."""
    return f"OCTOPUS_MCP_BEARER_{key.upper().replace('-', '_')}"


# ------------------------------------------------------------------ turn argv


def build_turn_argv(ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
    """Render a `codex exec --json` command for one turn.

    Exec-level flags MUST precede the `resume` subcommand (resume's parser
    accepts neither -C nor the sandbox flag); `--` precedes the prompt."""
    argv: list[str] = [
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        ctx.working_dir,
        "-c",
        f"developer_instructions={_toml_basic_string(ctx.system_prompt)}",
    ]
    # Analog of Claude's --dangerously-skip-permissions.
    argv += ["--dangerously-bypass-approvals-and-sandbox"]
    # Codex otherwise runs every command as `bash -lc`, and a login shell
    # rebuilds PATH from /etc/profile — dropping what the runtime put first on
    # it (`octox`'s bin dir, the venv). A plain `bash -c` keeps the turn's env.
    argv += ["-c", "allow_login_shell=false"]
    argv += _mcp_config_args(ctx)
    if ctx.model:
        argv += ["-m", ctx.model]
    if ctx.resume_id:
        argv += ["resume", ctx.resume_id, "--", ctx.prompt]
    else:
        argv += ["--", ctx.prompt]

    # What this turn adds; the runtime supplies the base (runtime-providers.md §4).
    env: dict[str, str] = {}
    _apply_home_dir(env, ctx.credential)
    _apply_mcp_bearers(env, ctx)
    return argv, {"cwd": ctx.working_dir, "env": env}


# ------------------------------------------------------------------ event parsing


def _mcp_result_text(result: Any) -> str:
    """Flatten an MCP tool result into display text. Confirmed shape:
    `{content:[{type:"text",text:...}], structured_content:{result:...}}`."""
    if result is None:
        return ""
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            parts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "text"
            ]
            if parts:
                return "\n".join(parts)
        sc = result.get("structured_content")
        if isinstance(sc, dict) and "result" in sc:
            return str(sc["result"])
    return str(result)


# What each collaboration tool is doing, in words a card can show.
_COLLAB_DESCRIPTIONS = {
    "spawn_agent": "starting",
    "wait": "working",
    "wait_agent": "working",
    "send_input": "given more input",
    "resume_agent": "resumed",
    "close_agent": "closing",
}

# Bound on the child-thread → owning-item map, for the same reason the Claude
# parser bounds its task map: one process parses many turns.
_MAX_TRACKED_AGENTS = 64


def _turn_usage(usage: Any) -> TurnUsage | None:
    """`turn.completed.usage` — this turn's alone (usage.md §4).
    `input_tokens` includes the cached part; the event names no model, which
    the profile's `usage_model` reads from the rollout."""
    if not isinstance(usage, dict):
        return None

    def n(key: str) -> int:
        v = usage.get(key)
        return v if isinstance(v, int) and v > 0 else 0

    cached = n("cached_input_tokens")
    written = n("cache_write_input_tokens")
    return TurnUsage(
        model=None,
        turn=TokenCounts(
            input=max(n("input_tokens") - cached - written, 0),
            cache_write_5m=written,
            cache_read=cached,
            output=n("output_tokens"),
            reasoning=n("reasoning_output_tokens"),
        ),
    )


def _short_thread(thread_id: str) -> str:
    """Codex names a sub-agent by its thread uuid; the card shows a handle."""
    return f"agent {thread_id[:8]}" if thread_id else ""


class CodexEventParser(EventParser):
    """Normalize `codex exec --json` into HarnessEvents. Holds the captured
    thread id (the resume id), surfaced early on `session_started`."""

    def __init__(self) -> None:
        self._captured_thread_id: str | None = None
        # child thread id -> the `spawn_agent` item that created it, so every
        # later `wait` / `send_input` on that thread updates the same card.
        self._collab_owner: dict[str, str] = {}

    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        kind = obj.get("type")

        if kind == "thread.started":
            tid = obj.get("thread_id")
            self._captured_thread_id = tid
            if tid:
                return ParseOutput(
                    events=[HarnessEvent(type="session_started", session_id=tid)]
                )
            return ParseOutput()

        if kind == "turn.started":
            return ParseOutput()

        if kind == "turn.completed":
            usage = obj.get("usage") or {}
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="result",
                        session_id=self._captured_thread_id,
                        cost=None,  # Codex reports tokens, not USD
                        num_turns=1,
                        usage=_turn_usage(usage),
                        raw={"usage": usage},
                    )
                ],
                end_of_stream=True,
            )

        if kind == "turn.failed":
            err = obj.get("error")
            msg = err if isinstance(err, str) else (
                (err or {}).get("message") if isinstance(err, dict) else None
            )
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="result",
                        session_id=self._captured_thread_id,
                        is_error=True,
                        content=msg or "Turn failed",
                        raw=obj,
                    )
                ],
                end_of_stream=True,
            )

        if kind == "error":
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="error",
                        is_error=True,
                        content=obj.get("message") or obj.get("error") or "Unknown error",
                        raw=obj,
                    )
                ]
            )

        if isinstance(kind, str) and kind.startswith("item."):
            return ParseOutput(events=self._item_events(kind, obj))

        logger.debug("Unhandled codex event type: %s", kind)
        return ParseOutput()

    def _collab_events(
        self, item: dict[str, Any], *, started: bool, completed: bool
    ) -> list[HarnessEvent]:
        """`collab_tool_call` → a tool call plus normalized sub-agent updates.

        Codex narrates multi-agent work as a sequence of tool calls against
        *child threads*: `spawn_agent` creates one, `wait` blocks on it,
        `send_input` talks to it. Several items therefore describe the same
        sub-agent, so the card is keyed on the spawning item and the child
        thread ids are mapped back to it (native-subagents.md §3).
        """
        item_id = str(item.get("id") or "")
        tool = str(item.get("tool") or "agent")
        prompt = str(item.get("prompt") or "")
        receivers = [str(t) for t in (item.get("receiver_thread_ids") or [])]
        states = item.get("agents_states")
        states = states if isinstance(states, dict) else {}

        events: list[HarnessEvent] = []
        spawning = tool == "spawn_agent"

        # The tool call itself, so the transcript shows the work and the card
        # has something to attach to (Claude's `Task` is a real tool call;
        # this makes Codex's equivalent one too).
        if started:
            events.append(
                HarnessEvent(
                    type="tool_use",
                    tool_name=f"subagent:{tool}",
                    tool_use_id=item_id,
                    tool_input={"prompt": prompt, "agents": receivers} if prompt or receivers else {},
                    raw=item,
                )
            )
        if completed:
            done = [
                str(st.get("message") or "")
                for st in states.values()
                if isinstance(st, dict) and st.get("message")
            ]
            events.append(
                HarnessEvent(
                    type="tool_result",
                    tool_use_id=item_id,
                    content="\n\n".join(done) if done else tool,
                    raw=item,
                )
            )

        # Which card each child thread belongs to.
        if spawning:
            for tid in receivers:
                self._collab_owner[tid] = item_id
            targets = [(item_id, receivers[0] if receivers else "")]
        else:
            targets = [
                (self._collab_owner.get(tid, item_id), tid) for tid in receivers
            ] or [(item_id, "")]

        for owner, tid in targets:
            raw_state = states.get(tid)
            state = raw_state if isinstance(raw_state, dict) else {}
            raw_status = str(state.get("status") or "")
            status = (
                "completed"
                if raw_status == "completed"
                else "failed"
                if raw_status in ("failed", "error")
                else "running"
            )
            events.append(
                HarnessEvent(
                    type="subagent",
                    subagent=SubagentUpdate(
                        task_id=owner,
                        tool_use_id=owner,
                        status=status,
                        name=_short_thread(tid),
                        description=_COLLAB_DESCRIPTIONS.get(tool, tool),
                        prompt=prompt if spawning and started else "",
                        summary=str(state.get("message") or ""),
                    ),
                    raw=item,
                )
            )
        while len(self._collab_owner) > _MAX_TRACKED_AGENTS:
            self._collab_owner.pop(next(iter(self._collab_owner)))
        return events

    def _item_events(self, kind: str, obj: dict[str, Any]) -> list[HarnessEvent]:
        item = obj.get("item")
        if not isinstance(item, dict):
            return []
        item_type = item.get("type")
        item_id = item.get("id")
        started = kind == "item.started"
        completed = kind == "item.completed"

        if item_type == "collab_tool_call":
            return self._collab_events(item, started=started, completed=completed)

        if item_type == "agent_message":
            text = item.get("text")
            if completed and text:
                return [HarnessEvent(type="text", content=text, raw=item)]
            return []

        if item_type == "reasoning":
            text = item.get("text")
            if completed and text:
                return [HarnessEvent(type="thinking", content=text, raw=item)]
            return []

        if item_type == "mcp_tool_call":
            server = item.get("server") or ""
            tool = item.get("tool") or ""
            tool_name = f"mcp__{server}__{tool}"
            if started:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name=tool_name,
                        tool_use_id=item_id,
                        tool_input=item.get("arguments") or {},
                        raw=item,
                    )
                ]
            if completed:
                err = item.get("error")
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=(str(err) if err is not None else _mcp_result_text(item.get("result"))),
                        is_error=err is not None,
                        raw=item,
                    )
                ]
            return []

        if item_type == "command_execution":
            if started and item.get("command") is not None:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name="Bash",
                        tool_use_id=item_id,
                        tool_input={"command": item.get("command")},
                        raw=item,
                    )
                ]
            if completed:
                output = item.get("aggregated_output")
                if output is None:
                    output = item.get("output") or ""
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=output,
                        is_error=item.get("exit_code") not in (0, None),
                        raw=item,
                    )
                ]
            return []

        if item_type in ("file_edit", "file_write", "file_read"):
            tool = {"file_edit": "Edit", "file_write": "Write", "file_read": "Read"}[item_type]
            if started and item.get("path") is not None:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name=tool,
                        tool_use_id=item_id,
                        tool_input={"file_path": item.get("path")},
                        raw=item,
                    )
                ]
            if completed:
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=item.get("diff") or "File operation completed",
                        is_error=False,
                        raw=item,
                    )
                ]
            return []

        if item_type == "file_change":
            changes = item.get("changes")
            if kind == "item.completed" and isinstance(changes, list) and changes:
                summary = "\n".join(
                    f"{c.get('kind', 'change')}: {c.get('path', '')}" for c in changes
                )
                return [HarnessEvent(type="text", content=summary, raw=item)]
            return []

        return []


# ------------------------------------------------------------------ one-shot (D2)


def build_oneshot_argv(ctx: OneShotContext) -> tuple[list[str], dict[str, Any]]:
    """Lean, non-interactive `codex exec --json` — no MCP, no developer
    instructions, no connectors. The JSON stream's final agent_message is the
    result (extracted by parse_oneshot_stdout)."""
    argv = [
        "codex",
        "exec",
        "--json",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
    ]
    if ctx.working_dir:
        argv += ["-C", ctx.working_dir]
    if ctx.model:
        argv += ["-m", ctx.model]
    argv += ["--", ctx.prompt]
    # What this turn adds; the runtime supplies the base (runtime-providers.md §4).
    env: dict[str, str] = {}
    _apply_home_dir(env, ctx.credential)
    return argv, {"cwd": ctx.working_dir or oneshot_cwd(ctx), "env": env}


def parse_oneshot_stdout(stdout: str) -> str:
    """Concatenate the agent_message text(s) from the codex event stream."""
    texts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                texts.append(item["text"])
    return "\n".join(texts)


# ------------------------------------------------------------------ fork (HISTORY_REPLAY)


async def _fork_prepare_replay(
    messages: list[Any],
    working_dir: str,
    resume_id_hint: str | None,
    fork_id: str,
) -> Any:
    """No on-disk work (session-rewind.md §5.3.2). Codex's resume state is
    internal to the binary and has no transcript codec, so the first fork turn
    instead carries the truncated history wrapped into its USER PROMPT (done in
    `SessionManager.send_message`). `thread.started` captures the real resume id
    on turn 1; turn 2+ uses native Codex resume. The `resume_id_hint` is
    ignored."""
    from .fork import ForkArtifact

    return ForkArtifact(resume_id=None, needs_replay=True)


async def _codex_sessions_dir(tenant: str | None, credential: Any) -> str:
    """CODEX_HOME/sessions — codex's rollout store (date-partitioned files named
    ``rollout-<ts>-<id>.jsonl``). The id is cwd-independent, so a copy resumes
    from anywhere. Uses the credential's CODEX_HOME, else the tenant runtime's
    default ``~/.codex`` (runtime-providers.md §5: the CLI's state is where the
    CLI ran)."""
    if credential is not None and getattr(credential, "home_dir", None):
        home = credential.home_dir
    else:
        home = posixpath.join(await get_runtime().home(tenant), ".codex")
    return posixpath.join(home, "sessions")


#: A rollout's first record (`session_meta`) carries the base instructions, so
#: it can run to tens of kilobytes; read in chunks up to this much for it.
_META_CHUNK = 64 * 1024
_META_LIMIT = 8 * 1024 * 1024


async def _rollout_meta_id(tenant: str | None, path: str) -> str | None:
    """The `session_meta.payload.id` of a rollout (its first line), or None."""
    rt = get_runtime()
    head = b""
    try:
        while b"\n" not in head and len(head) < _META_LIMIT:
            chunk = await rt.read_file(tenant, path, offset=len(head), length=_META_CHUNK)
            if not chunk:
                break
            head += chunk
        for line in head.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if d.get("type") == "session_meta":
                return (d.get("payload") or {}).get("id")
            return None  # session_meta is the first record
    except (OSError, json.JSONDecodeError):
        return None
    return None


async def _find_rollout(tenant: str | None, sessions_dir: str, resume_id: str) -> str | None:
    """Locate the rollout whose `session_meta.id` == resume_id. The filename
    usually embeds the id, but since this also drives DELETION we CONFIRM against
    session_meta before returning a match (Vera review) — never delete on a mere
    filename-substring hit."""
    rt = get_runtime()
    # Fast path: filename contains the id — confirm before trusting it.
    for p in await rt.glob(tenant, sessions_dir, f"**/*{resume_id}*.jsonl"):
        if await _rollout_meta_id(tenant, p) == resume_id:
            return p
    # Fallback: scan every rollout's session_meta.
    for p in await rt.glob(tenant, sessions_dir, "**/rollout-*.jsonl"):
        if await _rollout_meta_id(tenant, p) == resume_id:
            return p
    return None


def _canonical_rollout_path(sessions_dir: str, thread_id: str) -> str:
    """Where codex itself would put a rollout started now:
    ``sessions/YYYY/MM/DD/rollout-YYYY-MM-DDTHH-MM-SS-<id>.jsonl``, local time.

    Codex resolves `exec resume <id>` by listing that store, and from 0.164 it
    refuses a file whose name is not in exactly this form ("does not have a
    canonical rollout filename") — so a copy named anything else is a fork that
    cannot take its first turn."""
    now = datetime.now()
    return posixpath.join(
        sessions_dir,
        now.strftime("%Y"),
        now.strftime("%m"),
        now.strftime("%d"),
        f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{thread_id}.jsonl",
    )


def _rewrite_rollout(data: bytes, *, parent_resume_id: str, new_resume_id: str) -> bytes:
    """The parent's rollout as the fork's: `session_meta.id` -> the new id.
    A line that is not JSON is kept; blank lines are dropped."""
    out = []
    for raw in data.decode("utf-8", errors="surrogateescape").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            out.append(line)
            continue
        if d.get("type") == "session_meta" and isinstance(d.get("payload"), dict):
            if d["payload"].get("id") == parent_resume_id:
                d["payload"]["id"] = new_resume_id
        out.append(json.dumps(d))
    return ("\n".join(out) + "\n").encode("utf-8", errors="surrogateescape") if out else b""


async def _fork_copy(
    *,
    user_id: str | None,
    parent_working_dir: str,
    parent_resume_id: str | None,
    parent_credential: Any = None,
    dest_working_dir: str,  # unused: codex rollouts are keyed by id, not cwd
    new_resume_id: str,
) -> Any:
    """Full-copy fork (session-fork.md): copy the parent's rollout to a new
    rollout file under the SAME CODEX_HOME with `session_meta.id` rewritten to
    `new_resume_id`, so the fork resumes the whole conversation natively — no
    history replay. Codex resume is by id (cwd-independent), so the copied
    working dir is irrelevant here. Falls back to replay when the parent has no
    rollout yet (never ran a turn).

    Through the runtime's file operations (runtime-providers.md §10 step 9);
    `write_file` is atomic, so a crash mid-copy cannot leave half a rollout
    that later looks resumable."""
    from .fork import ForkArtifact

    if not parent_resume_id:
        return ForkArtifact(resume_id=None, needs_replay=True)
    rt = get_runtime()
    sessions = await _codex_sessions_dir(user_id, parent_credential)
    src = await _find_rollout(user_id, sessions, parent_resume_id)
    if src is None:
        return ForkArtifact(resume_id=None, needs_replay=True)
    copied = _rewrite_rollout(
        await rt.read_file(user_id, src),
        parent_resume_id=parent_resume_id,
        new_resume_id=new_resume_id,
    )
    await rt.write_file(user_id, _canonical_rollout_path(sessions, new_resume_id), copied)
    return ForkArtifact(resume_id=new_resume_id, needs_replay=False)


async def _fork_cleanup(
    working_dir: str,  # unused: rollouts live under CODEX_HOME, not the cwd
    resume_id_hint: str | None,
    fork_id: str,
    *,
    user_id: str | None,
    credential: Any = None,
) -> None:
    """Remove a copied rollout left by an incomplete full-copy saga. Rollouts
    live under CODEX_HOME (not the working dir), so this needs the credential to
    locate the store. No-op for /rewind (replay copies no rollout — nothing
    named by the hint exists)."""
    if not resume_id_hint:
        return
    rt = get_runtime()
    sessions = await _codex_sessions_dir(user_id, credential)
    # Target the COPY's deterministic name (`_fork_copy` wrote
    # rollout-<ts>-<id>.jsonl; builds before codex 0.164 wrote
    # rollout-fork-<id>.jsonl, which the same pattern matches) directly — NOT
    # the read-based `_find_rollout`, whose session_meta read could fail and
    # make a present-but-unreadable rollout look absent, so cleanup "succeeds"
    # and the row is deleted, leaking it (Vera review). A name match needs no
    # read.
    for copied in await rt.glob(user_id, sessions, f"**/rollout-*-{resume_id_hint}.jsonl"):
        try:
            await rt.remove(user_id, copied)  # False when already gone: idempotent
        except OSError:
            # RE-RAISE: a returning cleanup is read as success and the caller
            # then deletes the DB row, which would strand this rollout. Keep the
            # row by surfacing the failure for a later retry.
            logger.exception("fork %s: failed to remove copied rollout %s", fork_id, copied)
            raise


# ------------------------------------------------------------------ login driver


class _DeviceLoginDriver:
    """Codex's device-code login, wrapping the CodexLoginManager singleton.
    `codex login --device-auth` runs against a per-credential CODEX_HOME; the
    UI polls `get()` for the verification URL + code and for success. Owns the
    on-disk cleanup (CODEX_HOME) so the credentials router doesn't branch on
    kind."""

    method = LoginMethod.device_code

    async def start(
        self,
        label: str | None = None,
        *,
        reauth_credential_id: str | None = None,
        user_id: str | None,
    ):
        from ..codex_login import codex_login_manager

        return await codex_login_manager.start(
            (label or "").strip(),
            reauth_credential_id=reauth_credential_id,
            user_id=user_id,
        )

    async def submit_code(self, login_id: str, code: str):
        raise NotImplementedError("device_code login polls; it has no code to submit")

    def get(self, login_id: str):
        from ..codex_login import codex_login_manager

        return codex_login_manager.get(login_id)

    async def cancel(self, login_id: str) -> None:
        from ..codex_login import codex_login_manager

        await codex_login_manager.cancel(login_id)

    async def cleanup_credential(self, tenant: str | None, credential_id: str) -> None:
        # A Codex credential IS its CODEX_HOME dir (auth.json + token) — remove
        # it, in the owner's runtime, so deletion actually revokes access.
        from ..codex_login import remove_codex_home

        await remove_codex_home(tenant, credential_id)


def _credential_home(tenant: str | None, credential_id: str) -> str:
    """A Codex credential's CODEX_HOME (`codex_login.py`)."""
    from ..codex_login import codex_home_for

    return codex_home_for(tenant, credential_id)


# ------------------------------------------------------------------ profile


# Phrases Codex / the OpenAI backend emit when the stored ChatGPT auth has
# expired or been revoked (harness-credential-reauth.md §3). Codex surfaces
# these in `turn.failed` / `error` event text; we also scan its stderr.
_CODEX_AUTH_ERROR_PATTERNS = (
    "401 unauthorized",
    "error 401",
    "invalid authentication credentials",
    "invalid api key",
    "incorrect api key",
    "your authentication token has expired",
    "please run `codex login`",
    "please run codex login",
    "not logged in",
    # What a lapsed ChatGPT login actually says, verbatim, in `turn.failed`:
    # "Your access token could not be refreshed. Please log out and sign in
    # again." Without these the message only matched via the CLI's stderr
    # (which happens to carry a websocket "401 Unauthorized"), so the
    # structured error alone read as a generic failure and the user got no
    # Re-authorize prompt. Both phrases are auth-specific, per the note below.
    "access token could not be refreshed",
    "log out and sign in again",
    # NB: deliberately NOT a bare "unauthorized" / "token has expired" — those
    # appear in non-auth failures (an MCP/connector 401, a tool's "GitHub
    # Unauthorized") that escalate to a Codex `error`/`turn.failed`, and would
    # wrongly flag the harness credential dead. Patterns must be auth-specific.
)

# Transient provider-reliability failures worth an automatic retry
# (harness-transient-retry.md §3). Server-side 5xx / overload / dropped
# connection only — NO "rate limit" / "429" / "quota" (the user's limit) and
# no auth phrases (handled above).
_CODEX_TRANSIENT_ERROR_PATTERNS = (
    "overloaded",
    "error 500",
    "error 502",
    "error 503",
    "error 504",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "temporarily unavailable",
    "connection error",
    "connection reset",
    "connection refused",
    "stream error",
    "stream disconnected",
    "request timed out",
    "timed out",
    # Server-side throttle (NOT the user's usage limit) — retryable.
    "temporarily limiting requests",
    "not your usage limit",
)


# The request itself rejected (harness-errors.md §3). What a stale CLI got for
# a model the ChatGPT backend no longer serves, verbatim in `turn.failed`:
# "unexpected status 400 Bad Request: {"detail":"The 'gpt-5.5' model is not
# supported when using Codex with a ChatGPT account."}" — retried twice as
# "transient" because a models-refresh log line said "stream disconnected".
_CODEX_PERMANENT_ERROR_PATTERNS = (
    "status 400",
    "400 bad request",
    "status 404",
    "404 not found",
    "status 422",
    "model_not_found",
    "invalid_request_error",
    "model is not supported",
    "unsupported model",
)


# What Codex writes files with (ledger-and-agentboard.md §6): its `file_edit`
# / `file_write` items, surfaced as `Edit` / `Write` tool calls above, and its
# `file_change` items, surfaced as a text event listing `<kind>: <path>` per
# change. A shell command's writes are not guessed at.
_FILE_CHANGE_LINE = re.compile(r"^(add|update|delete|change): (\S.*)$")


def written_paths(event: HarnessEvent) -> list[str]:
    raw = event.raw or {}
    if event.type == "tool_use" and raw.get("type") in ("file_edit", "file_write"):
        path = raw.get("path")
        return [path] if isinstance(path, str) and path else []
    if event.type == "text" and raw.get("type") == "file_change":
        changes = raw.get("changes")
        if isinstance(changes, list):
            return [
                c["path"]
                for c in changes
                if isinstance(c, dict) and isinstance(c.get("path"), str) and c["path"]
            ]
    return []


def history_written_paths(row: dict[str, Any]) -> list[str]:
    """The same, from a stored row. The raw item is not stored, so a
    `file_change` is recognised by the summary it was persisted as: an
    assistant text every line of which is `<kind>: <path>`, the shape
    `_item_events` writes. A `file_read` was stored as a `Read` call and is
    not a write."""
    if row.get("type") == "tool_use" and row.get("tool_name") in ("Edit", "Write"):
        tool_input = row.get("tool_input")
        path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        return [path] if isinstance(path, str) and path else []
    if row.get("type") == "text" and row.get("role") == "assistant":
        content = row.get("content")
        if not isinstance(content, str) or not content.strip():
            return []
        matches = [_FILE_CHANGE_LINE.match(line) for line in content.splitlines()]
        if all(matches):
            return [m.group(2) for m in matches if m]
    return []


# How Codex hands a command to the shell: `/bin/bash -lc <script>`, or `-c`
# once login shells are off (`allow_login_shell=false`, build_turn_argv).
_SHELLS = ("bash", "sh", "zsh")
_SHELL_FLAGS = ("-c", "-lc")


def shell_command(tool_name: str | None, tool_input: Any) -> str | None:
    """A `command_execution`'s script, out of its shell wrapper (surfaced as
    a `Bash` call, `_item_events`). Codex reports the command as one string,
    the wrapper's argv joined and quoted; one not in that shape is not ours to
    read."""
    if tool_name != "Bash" or not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if (
        len(argv) == 3
        and argv[0].rsplit("/", 1)[-1] in _SHELLS
        and argv[1] in _SHELL_FLAGS
    ):
        return argv[2]
    return None


# -- usage (usage.md §4, §6.2) -----------------------------------------------

#: How much of a rollout's end is read for its latest `turn_context` before
#: falling back to the whole file.
_USAGE_TAIL = 256 * 1024


def _latest_model(text: str) -> str | None:
    model = None
    for line in text.splitlines():
        if '"turn_context"' not in line:
            continue
        try:
            d = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(d, dict) and d.get("type") == "turn_context":
            m = (d.get("payload") or {}).get("model")
            if isinstance(m, str) and m:
                model = m
    return model


async def _usage_model(tenant: str | None, credential: Any, resume_id: str) -> str | None:
    """The model of a Codex turn, which `turn.completed` does not name: the
    rollout's latest `turn_context.model`."""
    rt = get_runtime()
    path = await _find_rollout(tenant, await _codex_sessions_dir(tenant, credential), resume_id)
    if path is None:
        return None
    st = await rt.stat(tenant, path)
    size = st.size if st is not None else 0
    tail = await rt.read_file(tenant, path, offset=max(size - _USAGE_TAIL, 0))
    model = _latest_model(tail.decode("utf-8", errors="replace"))
    if model is None and size > _USAGE_TAIL:
        model = _latest_model((await rt.read_file(tenant, path)).decode("utf-8", errors="replace"))
    return model


def _usage_counts(u: dict[str, Any]) -> TokenCounts:
    def n(key: str) -> int:
        v = u.get(key)
        return v if isinstance(v, int) and v > 0 else 0

    cached, written = n("cached_input_tokens"), n("cache_write_input_tokens")
    return TokenCounts(
        input=max(n("input_tokens") - cached - written, 0),
        cache_write_5m=written,
        cache_read=cached,
        output=n("output_tokens"),
        reasoning=n("reasoning_output_tokens"),
    )


def rollout_usage(lines: Any, *, credential_id: str | None = None) -> list[HistoryUsage]:
    """One record per Codex turn of a rollout: each `token_count` event's
    growth of `total_token_usage` (the CLI repeats an event when nothing new
    was used), under the latest `turn_context.model`."""
    out: list[HistoryUsage] = []
    thread = cwd = model = None
    previous: TokenCounts | None = None
    for line in lines:
        try:
            d = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        kind, payload = d.get("type"), d.get("payload") or {}
        if kind == "session_meta":
            thread = payload.get("id")
            cwd = payload.get("cwd")
        elif kind == "turn_context":
            m = payload.get("model")
            model = m if isinstance(m, str) and m else model
            cwd = payload.get("cwd") or cwd
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info") or {}
            total = info.get("total_token_usage")
            if not isinstance(total, dict):
                continue
            now = _usage_counts(total)
            delta = now.minus(previous) if previous is not None else now
            previous = now
            if delta.is_negative() or not delta.total():
                continue
            out.append(HistoryUsage(
                source="codex_rollout",
                # Not the thread id: a fork copies a rollout under a new one
                # (`_fork_copy`), and the copied events are the same usage.
                source_key=f"{d.get('timestamp')}:{now.total()}:{now.output}",
                at=str(d.get("timestamp") or ""),
                model=model,
                counts=delta,
                engine_session=thread if isinstance(thread, str) else None,
                working_dir=cwd if isinstance(cwd, str) else None,
                credential_id=credential_id,
            ))
    return [r for r in out if r.at]


async def _usage_history(ctx: UsageHistoryContext) -> Any:
    """Every rollout in each sign-in's CODEX_HOME and the runtime's default."""
    rt = get_runtime()
    homes = list(ctx.homes) + [(None, posixpath.join(await rt.home(ctx.tenant), ".codex"))]
    seen: set[str] = set()
    for cred, home in homes:
        root = posixpath.join(home, "sessions")
        for path in await rt.glob(ctx.tenant, root, "**/rollout-*.jsonl"):
            if path in seen:
                continue
            seen.add(path)
            try:
                data = await rt.read_file(ctx.tenant, path)
            except OSError:
                continue
            for record in rollout_usage(
                data.decode("utf-8", errors="replace").splitlines(), credential_id=cred
            ):
                yield record


CODEX = RuntimeProfile(
    shell_note="",
    # Left empty deliberately: nothing in this repo establishes which names
    # `codex -m` accepts, and a guessed shortlist that silently fails is worse
    # than no shortlist. `/model <name>` works, and the picker still offers the
    # models this user's agents and sessions already run.
    models=(),
    backend="codex",
    binary="codex",
    display_name="Codex",
    sign_in_with="ChatGPT",
    npm_package="@openai/codex",
    image_pins=("CODEX_VERSION",),
    credential_style="home_dir",
    credential_home=_credential_home,
    credential_marker="auth.json",
    premature_exit_recovery=False,
    auth_error_patterns=_CODEX_AUTH_ERROR_PATTERNS,
    transient_error_patterns=_CODEX_TRANSIENT_ERROR_PATTERNS,
    permanent_error_patterns=_CODEX_PERMANENT_ERROR_PATTERNS,
    stdin_mode=StdinMode.CLOSE_AFTER_SPAWN,
    build_turn_argv=build_turn_argv,
    new_event_parser=CodexEventParser,
    build_oneshot_argv=build_oneshot_argv,
    parse_oneshot_stdout=parse_oneshot_stdout,
    written_paths=written_paths,
    history_written_paths=history_written_paths,
    shell_command=shell_command,
    # Codex has no usable native memory in exec, so it reads/writes the shared
    # per-agent markdown dir with file tools, driven by the injected blurb
    # (docs/plans/memory.md §3). Memory is decoupled from CODEX_HOME; the
    # canonical dir is ensured by session_manager.
    injects_memory_prompt=True,
    skills="listed",
    # Codex reads these only when a skill is named in the message (`$name`).
    own_skill_dirs=lambda home: [
        ("Codex's own, for this sign-in — used when named ($name)", f"{home or '~/.codex'}/skills")
    ],
    can_fork=True,  # /rewind: HISTORY_REPLAY; /fork: native rollout copy
    fork_prepare=_fork_prepare_replay,
    fork_copy=_fork_copy,
    usage_model=_usage_model,
    usage_history=_usage_history,
    fork_cleanup=_fork_cleanup,
    login=_DeviceLoginDriver(),
    transcript_codec=None,  # Codex has no handoff/pull transcript format
)

register(Harness(CODEX))
