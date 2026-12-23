"""`HarnessRun` — the single subprocess + JSONL streaming engine.

One concrete class for both harnesses (no per-framework subclasses). It
owns the subprocess lifecycle, stdout/stderr readers, the normalized
event queue, and graceful shutdown — exactly the machinery that used to
live in `SubprocessJsonlBackend`. The two things that differ per harness
come from the `RuntimeProfile` it's constructed with: how to build argv
(`profile.build_turn_argv`) and how to normalize a stdout line
(`profile.new_event_parser()`), plus what stdin is for (`StdinMode`) — and,
for an Agent Client Protocol agent, the JSON-RPC conversation that replaces a
prompt in argv or on stdin (`acp.py`, antigravity-backend.md §2).
"""

from __future__ import annotations

import asyncio
import glob
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import uuid as uuid_module
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..aio import drain_cancelled
from ..child_env import agent_path
from ..octo_env import octo_env
from ..runtime import (
    ExecSpec,
    Execution,
    TenantId,
    get_runtime,
    terminate_process_group,
)
from ..runtime import StdinMode as RuntimeStdin
from . import acp, assembly, octo_call
from .events import HarnessCredential, HarnessEvent
from .octo_guide import render_octo_guide
from .profile import OneShotContext, RuntimeProfile, StdinMode, TurnContext

logger = logging.getLogger(__name__)

# Sentinel pushed onto the event queue to signal EOF on the stdout reader.
_STREAM_END = object()

# Per-line buffer cap for the asyncio StreamReader wrapping the CLI's
# stdout. asyncio's 64 KiB default is easily exceeded by a single
# stream-json event (e.g. a tool_result carrying a big Read output);
# overrun raises LimitOverrunError and crashes the reader. 4 MiB lets
# anything short of pathological emit cleanly; pipe backpressure keeps
# memory bounded.
_STDOUT_LINE_LIMIT_BYTES = 4 * 1024 * 1024

# How long an interrupted ACP turn may take to settle after `session/cancel`
# before the process is stopped regardless.
_ACP_CANCEL_GRACE_S = 3.0
# A prompt refused because the running one waits on our answer is sent again
# once we have answered; agy needs a moment to take the answer in, so each
# try waits this long after it, up to this many tries.
_ACP_BUSY_PAUSE_S = 0.1
_ACP_BUSY_TRIES = 50


def _fallback_path_dirs() -> list[str]:
    """Per-user install dirs a systemd-style service PATH typically strips:
    ~/.local/bin, npm-global, Homebrew, and every nvm node version's bin."""
    home = os.path.expanduser("~")
    extras = [
        os.path.join(home, ".local/bin"),
        os.path.join(home, ".npm-global/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    extras += sorted(glob.glob(os.path.join(home, ".nvm/versions/node/*/bin")))
    return extras


def _which_with_fallback(binary: str) -> str | None:
    """shutil.which, then retry against PATH + common per-user install dirs.

    systemd's default PATH excludes ~/.local/bin and node/npm global bins,
    so a CLI installed for the invoking user is invisible to the service
    unless we add those dirs ourselves."""
    found = shutil.which(binary)
    if found is not None:
        return found
    extra_path = os.pathsep.join(_fallback_path_dirs())
    full_path = os.pathsep.join(p for p in (os.environ.get("PATH", ""), extra_path) if p)
    return shutil.which(binary, path=full_path)


def augmented_path(base: str | None = None, extra_dir: str | None = None) -> str:
    """A PATH that includes the per-user install dirs (and optionally the
    resolved CLI's own dir) ahead of the base PATH. Critical for node-based
    CLIs: `claude`/`codex` are `#!/usr/bin/env node` scripts, so the child
    must find `node` at exec time; the service PATH usually omits the nvm
    bin where node lives (else: exit 127)."""
    if base is None:
        # The agent's PATH, not the server's: it carries the `octox` shim
        # (octo-cli.md §7.3), which a turn's shells must find.
        base = agent_path(os.environ.get("PATH", ""))
    dirs = ([extra_dir] if extra_dir else []) + _fallback_path_dirs()
    return os.pathsep.join([d for d in dirs if d] + ([base] if base else []))


def absolute_dir(working_dir: str) -> str:
    """`working_dir` normalised, refusing a relative one. It names a directory
    in the tenant's runtime, so it cannot be resolved against this process's
    cwd or its disk's symlinks; confinement made it absolute already
    (`Runtime.confine`), and a relative one reaching here is a caller's bug."""
    if not posixpath.isabs(working_dir):
        raise ValueError(f"a working directory must be absolute, got {working_dir!r}")
    return posixpath.normpath(working_dir)


def prepare_spawn(
    argv: list[str], kwargs: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    """Resolve a bare binary name to an absolute path (PATH + per-user
    fallback dirs) and augment the child's PATH so its node shebang resolves.
    Shared by the streaming engine and `Harness.run_oneshot`."""
    if argv and not os.path.isabs(argv[0]):
        resolved = _which_with_fallback(argv[0])
        if resolved is None:
            raise FileNotFoundError(
                f"{argv[0]} not found on PATH — install the CLI first"
            )
        argv = [resolved, *argv[1:]]
    # The profile's additions only; the runtime lays them over its base
    # environment (runtime-providers.md §4).
    env = dict(kwargs.get("env") or {})
    cli_dir = os.path.dirname(argv[0]) if argv and os.path.isabs(argv[0]) else None
    env["PATH"] = augmented_path(env.get("PATH"), cli_dir)
    # Own process group (session leader) so the whole tree the CLI spawns —
    # MCP servers, nested subagents (Claude `Task`/Workflow) — is reapable as a
    # unit via killpg, instead of orphaning on stop()/interrupt()
    # (turn-safety.md §2). Shared by the streaming engine and run_oneshot.
    # bg_tasks / codex_login already do this.
    return argv, {**kwargs, "env": env, "start_new_session": True}


async def ensure_cwd(tenant: str | None, kwargs: dict[str, Any]) -> None:
    """Make the spawn's working directory, in the tenant's runtime.

    It must exist, or the exec fails on the *cwd* — a failure that reads like
    "the CLI is missing" but is not. An account is provisioned with its
    workspace when it is created (users._insert), so in normal operation it
    already exists; this is the safety net for every other way it could be
    absent (a dir removed under a live session, an older account created
    before provisioning), so a turn never dies on a missing directory.
    Confinement has already vetted the path by the time it reaches here."""
    cwd = kwargs.get("cwd")
    if cwd:
        await get_runtime().make_dirs(tenant, str(cwd))


def oneshot_cwd(ctx: OneShotContext) -> str:
    """Where a one-shot runs when its caller names no directory: the tenant's
    workspace, in its runtime. It used to be this process's own cwd — the
    server's checkout handed to a child, and on a remote runtime a path that
    does not exist there."""
    return str(get_runtime().paths(ctx.user_id).workspace)


_BEARER = re.compile(r"(Bearer\s+)[^\s\"']+")
_MAX_LOGGED_ARG = 200


def loggable_argv(argv: list[str]) -> list[str]:
    """`argv` fit for a log line: every bearer redacted, long arguments cut.

    The full command line used to be logged, and it carries the MCP scope
    bearers in `--mcp-config` — the credential every tool call of the turn
    presents. The system prompt rides there too, several kilobytes of it on
    every spawn; the start of it is enough to tell turns apart.
    """
    out = []
    for arg in argv:
        arg = _BEARER.sub(r"\1[redacted]", arg)
        if len(arg) > _MAX_LOGGED_ARG:
            arg = f"{arg[:_MAX_LOGGED_ARG]}…[{len(arg) - _MAX_LOGGED_ARG} more chars]"
        out.append(arg)
    return out


def spawn_spec(
    tenant: TenantId,
    argv: list[str],
    kwargs: dict[str, Any],
    *,
    stdin: RuntimeStdin,
    line_limit: int | None = None,
) -> ExecSpec:
    """The `ExecSpec` for what `prepare_spawn` returned.

    A profile's spawn kwargs are `cwd` and `env` and nothing else; anything
    more would be a spawn option the runtime contract does not carry, so it is
    refused here rather than silently dropped."""
    unknown = set(kwargs) - {"cwd", "env", "start_new_session"}
    if unknown:
        raise TypeError(f"spawn kwargs the runtime cannot carry: {sorted(unknown)}")
    return ExecSpec(
        tenant=tenant,
        argv=argv,
        env=kwargs["env"],
        base="agent",
        cwd=kwargs.get("cwd"),
        stdin=stdin,
        process_group=bool(kwargs.get("start_new_session", True)),
        line_limit=line_limit,
    )


def _terminate_process_group(proc: Execution | asyncio.subprocess.Process, sig: int) -> bool:
    """Signal the whole process group led by `proc` (so nested CLI children die
    with it), falling back to the direct child if the group can't be resolved.
    Returns True if a group signal was sent. Idempotent / best-effort —
    swallows the races where the process already exited (turn-safety.md §2).

    An `Execution` signals through its runtime; a bare local process (what a
    test spawns itself) through the same code LocalRuntime uses."""
    if isinstance(proc, asyncio.subprocess.Process):
        return terminate_process_group(proc, sig)
    return proc.signal(sig, group=True)


def parse_json_line(line: str) -> dict[str, Any] | None:
    """Parse a JSONL line, returning None on parse error (logs a warning)."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError as e:
        logger.warning("Skipping unparseable harness line: %s — %s", line[:200], e)
        return None
    if not isinstance(obj, dict):
        logger.warning("Unexpected non-object harness line: %s", line[:200])
        return None
    return obj


@dataclass
class RunConfig:
    """Agent-derived per-run configuration (resolved fresh each turn by
    session_manager). Distinct from the start() args (prompt/working_dir/
    resume_id/credential), which arrive per invocation."""

    session_id: str | None = None
    # Whose turn this is (multi-tenancy.md §7). Travels into the MCP bearer, so
    # a tool call carries an owner without a round trip and the signature
    # covers it.
    user_id: str | None = None
    system_prompt: str | None = None   # agent persona
    model: str | None = None
    # What the agent may do through `octox` (server/capabilities.py): the guide
    # its turns carry covers these, and its session's bearer grants them.
    capabilities: list[str] = field(default_factory=list)
    tool_allow: list[str] | None = None
    tool_deny: list[str] | None = None
    connectors: list[tuple[Any, Any]] = field(default_factory=list)
    # Per-agent native memory (docs/plans/memory.md). None when there's no
    # owning agent (legacy/tests) → memory wiring is fully inert.
    memory_dir: str | None = None
    # Fork first-turn context note (session-rewind.md §5.6.4): framing
    # appended to the system addendum on a fork's first turn only. None
    # otherwise. NOT the replay transcript (that lives in the user channel).
    fork_note: str | None = None
    # Sub-agents the owning agent brings with it (native-subagents.md §6).
    # Rendered by the profile if it has a surface for them; ignored otherwise,
    # so an agent that defines some still works on a harness that can't take
    # them (the CLI's built-in sub-agents remain available either way).
    subagents: list[dict[str, Any]] = field(default_factory=list)
    # The Agent's skills (skills.md §5): the directory they are laid out in,
    # and per skill its name, description and SKILL.md path. Given to the
    # engine as its profile's `skills` says; none when the Agent has none.
    skills_dir: str | None = None
    skills: list[dict[str, str]] = field(default_factory=list)


class HarnessRun:
    """One streamed turn. Lifecycle: `start()`, iterate `stream()` until a
    terminal event closes it, then `stop()`. `interrupt()` cancels in-flight."""

    def __init__(self, profile: RuntimeProfile, config: RunConfig | None = None) -> None:
        self._profile = profile
        self._config = config or RunConfig()
        self._parser = profile.new_event_parser()
        self._process: Execution | None = None
        self._event_queue: asyncio.Queue[HarnessEvent | object] = asyncio.Queue()
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_lines: list[str] = []
        self._stream_closed: bool = False
        # The uuid of this run's opening prompt frame, remembered so S3 can
        # tell the CLI's echo of our own prompt from a genuine user message.
        #
        # Every frame uuid MUST be unique: the CLI reports it back as
        # `command_uuid` on `command_lifecycle` and deduplicates on it, so
        # reusing one silently drops the command and the turn hangs waiting
        # for a reply that will never come. A derived id (session + turn
        # counter) is exactly the kind of thing that repeats — this is
        # random per frame, and we simply remember what we sent.
        self._initial_uuid: str | None = None
        # Events that arrive with no turn in flight (native-subagents.md §7):
        # an asynchronous sub-agent finishing, the follow-up turn the CLI
        # wakes to report it, a native cron tick. Without a handler they are
        # dropped, which is what the CLI's own "Async agent launched
        # successfully" path used to look like from the UI: a card that never
        # finished and an answer that never arrived.
        self._idle_handler: Callable[[HarnessEvent], Awaitable[None]] | None = None
        # ACP state (StdinMode.ACP only). The connection lives as long as the
        # process; the session id is the agent's, opened once per process
        # (`session/new` or `session/load`); `_acp_prompts` counts the
        # `session/prompt` requests of the current turn still unanswered —
        # a steer is another one, and the turn ends when the last settles.
        self._acp: acp.AcpConnection | None = None
        self._acp_spec: acp.AcpTurnSpec | None = None
        self._acp_session: str | None = None
        self._acp_ready = asyncio.Event()
        self._acp_opening_failed = False
        self._acp_replaying = False
        self._acp_prompts = 0
        # Set the moment the turn's last prompt is answered, before the turn's
        # end is even handled: from then on a steer belongs to the next turn.
        self._acp_settled = False
        self._acp_last: dict[str, Any] | None = None
        self._acp_error: acp.AcpError | None = None
        self._acp_tasks: set[asyncio.Task[Any]] = set()
        # The agent's own requests (permissions) still being answered: a
        # prompt the agent refuses while one is open is sent again after.
        self._acp_owed = 0
        self._acp_owed_none = asyncio.Event()
        self._acp_owed_none.set()

    @property
    def profile(self) -> RuntimeProfile:
        return self._profile

    # ------------------------------------------------------------------ lifecycle

    def _make_context(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None,
        credential: HarnessCredential | None,
    ) -> TurnContext:
        """Run the shared assembly (MCP selection, system-prompt composition,
        working-dir absolutization) into a neutral TurnContext. Side-effect
        free, so both `build_argv` (argv inspection) and `start()` use it."""
        # Resolve working_dir to ABSOLUTE before handing it to the CLI: MCP
        # grandchildren inherit cwd, so a relative path would be double-resolved.
        abs_wd = absolute_dir(working_dir)
        mcp_servers = assembly.select_mcp_servers(
            self._config.connectors,
            self._config.session_id,
            user_id=self._config.user_id,
        )
        system_prompt = assembly.compose_system_prompt(
            self._config.system_prompt,
            render_octo_guide(self._config.capabilities, shell_note=self._profile.shell_note),
            self._config.connectors,
            memory_dir=self._config.memory_dir,
            inject_memory=self._profile.injects_memory_prompt,
            fork_note=self._config.fork_note,
            skills=self._config.skills if self._profile.skills == "listed" else None,
        )
        return TurnContext(
            prompt=prompt,
            working_dir=abs_wd,
            resume_id=resume_id,
            system_prompt=system_prompt,
            model=self._config.model,
            tool_allow=self._config.tool_allow,
            tool_deny=self._config.tool_deny,
            mcp_servers=mcp_servers,
            credential=credential,
            memory_dir=self._config.memory_dir,
            subagents=self._config.subagents,
            skills_dir=self._config.skills_dir if self._profile.skills == "plugin_dir" else None,
        )

    def build_argv(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None = None,
        credential: HarnessCredential | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        """The pre-spawn half of a turn: assemble the context and let the
        profile render the argv. Returns `(argv, kwargs)` without spawning and
        without FS side effects — `start()` calls this then spawns; tests call
        it to inspect the command/env a turn would use."""
        ctx = self._make_context(prompt, working_dir, resume_id, credential)
        return self._render(ctx)

    def _render(self, ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
        """The profile's argv and env, with the session's `octox` identity
        laid under the env (octo-cli.md §7.4). Under, so a profile's own
        variable of the same name would win — none has one — and here, once,
        so no profile has to know `octox` exists."""
        argv, kwargs = self._profile.build_turn_argv(ctx)
        if self._config.session_id:
            env = {
                **octo_env(self._config.session_id, self._config.user_id),
                **(kwargs.get("env") or {}),
            }
            kwargs = {**kwargs, "env": env}
        return argv, kwargs

    async def start(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None = None,
        credential: HarnessCredential | None = None,
    ) -> None:
        if self._process is not None:
            raise RuntimeError("HarnessRun already started")

        ctx = self._make_context(prompt, working_dir, resume_id, credential)
        argv, kwargs = self._render(ctx)
        argv, kwargs = prepare_spawn(argv, kwargs)
        await ensure_cwd(self._config.user_id, kwargs)

        logger.info(
            "Spawning harness %s: %s (cwd=%s)",
            self._profile.backend, loggable_argv(argv), kwargs.get("cwd"),
        )
        self._process = await get_runtime().exec(
            spawn_spec(
                self._config.user_id,
                argv,
                kwargs,
                stdin="pipe",
                line_limit=_STDOUT_LINE_LIMIT_BYTES,
            )
        )
        self._stdout_task = asyncio.create_task(
            self._read_stdout(), name=f"{self._profile.backend}-stdout"
        )
        self._stderr_task = asyncio.create_task(
            self._read_stderr(), name=f"{self._profile.backend}-stderr"
        )

        if self._profile.stdin_mode is StdinMode.ACP:
            assert self._profile.acp is not None
            self._acp = acp.AcpConnection(self._write_stdin)
            self._acp_spec = self._profile.acp.turn(ctx)
            self._acp_track(self._acp_open(prompt, resume_id))
            return

        # CLOSE_AFTER_SPAWN: the prompt is in argv and the CLI must not wait
        # on stdin. Codex reads stdin even with a positional prompt and blocks
        # forever waiting on EOF, so the close is what lets the turn proceed.
        # STREAM_JSON leaves the pipe open — the prompt is written to it.
        if (
            self._profile.stdin_mode is StdinMode.CLOSE_AFTER_SPAWN
            and self._process.stdin is not None
        ):
            try:
                self._process.stdin.close()
            except Exception:
                logger.debug("closing stdin failed", exc_info=True)
        elif self._profile.stdin_mode is StdinMode.STREAM_JSON:
            # Write the prompt immediately. The pipe must never sit open and
            # idle: that is what made the CLI stall ~3s per turn waiting for
            # input that wasn't coming (inline-steering.md §10).
            self._initial_uuid = await self.send_user_frame(prompt)

    async def send_user_frame(self, text: str, *, frame_uuid: str | None = None) -> str:
        """Write one user message to the CLI's stdin as a JSON line.

        This is the whole input channel under `STREAM_JSON`: the opening
        prompt goes through it, and (S3) so does anything the user says while
        the turn is running. Returns the frame's uuid so the caller can match
        the CLI's echo of it.

        A failed write is terminal for the turn — if we can't reach the CLI's
        stdin the prompt simply hasn't been delivered, and pretending otherwise
        would hang the turn waiting for a reply to a question never asked.
        """
        if self._profile.stdin_mode is StdinMode.ACP:
            await self._acp_send_prompt(text)
            return frame_uuid or str(uuid_module.uuid4())
        if self._profile.stdin_mode is not StdinMode.STREAM_JSON:
            raise RuntimeError(
                f"{self._profile.backend} does not take input on stdin"
            )
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise RuntimeError("CLI stdin is not open")
        frame_uuid = frame_uuid or str(uuid_module.uuid4())
        line = json.dumps(
            {
                "type": "user",
                "uuid": frame_uuid,
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": text},
            }
        ) + "\n"
        proc.stdin.write(line.encode())
        await proc.stdin.drain()
        return frame_uuid

    def spawn_signature(
        self, working_dir: str, credential: HarnessCredential | None
    ) -> str:
        """Identity of the *process* a turn would need.

        Everything a `STREAM_JSON` process bakes in at spawn — system prompt,
        model, tool policy, capabilities, connectors, memory dir, credential, working dir —
        lives in argv or env and cannot be changed afterwards. A held process
        may therefore only be reused for a turn whose signature matches;
        edit the agent's persona or swap its credential and the next turn
        must respawn, or it would silently run under the old configuration.

        `resume_id` is deliberately absent: a live process already holds the
        conversation, and that's what makes reuse worth having.
        """
        parts = [
            self._profile.backend,
            self._config.system_prompt or "",
            self._config.model or "",
            # What the agent may do through `octox`: the guide in the system
            # prompt is rendered from it.
            ",".join(self._config.capabilities),
            # WHERE the connector namespaces are served, and the key their
            # bearers are signed with — baked into argv at spawn. A held
            # process reused after the port moved is pointed at a socket that
            # is not there: it reports every namespace as unreachable and the
            # model loses its tools mid-conversation, with nothing in our logs
            # to say why. (Hashed like everything else here, so the token is
            # not held in readable form.)
            assembly.callback_identity(self._config.user_id),
            ",".join(sorted(self._config.tool_allow or [])),
            ",".join(sorted(self._config.tool_deny or [])),
            self._config.memory_dir or "",
            self._config.fork_note or "",
            # Which skills, at which versions: a held process loaded them when
            # it started, so a change means a new one.
            ",".join(f"{s['name']}={s.get('version', '')}" for s in self._config.skills),
            # (kind, installation id) — content, not object identity. A
            # connector object's default repr carries its memory address, which
            # changes between turns and would make every signature differ, so
            # reuse would silently never happen for an agent with connectors.
            ",".join(
                sorted(
                    f"{getattr(conn, 'kind', '?')}:{getattr(inst, 'id', '?')}"
                    for conn, inst in self._config.connectors
                )
            ),
            absolute_dir(working_dir),
            (credential.auth_type + ":" + (credential.secret or "")) if credential else "",
        ]
        return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()

    def is_alive(self) -> bool:
        """Whether the subprocess is up and could serve another turn."""
        return self._process is not None and self._process.returncode is None

    @property
    def reusable(self) -> bool:
        """Whether this backend can serve more than one turn per process.

        `STREAM_JSON` and `ACP` can: a backend whose prompt lives in argv is,
        by construction, one process per turn.
        """
        return self._profile.stdin_mode.holds_process

    async def send_turn(self, prompt: str) -> None:
        """Run another turn on the process already up.

        This is the whole point of keeping it: spawning the CLI costs ~1.5s
        that a live process doesn't pay, and its prompt cache stays warm
        (inline-steering.md §3). The per-turn stream state is reset so
        `stream()` can be iterated again; the process, its parser (which holds
        the engine's session id) and its MCP children all carry over.
        """
        if not self.reusable:
            raise RuntimeError(f"{self._profile.backend} cannot reuse a process")
        if not self.is_alive():
            raise RuntimeError("CLI process is not running")
        # A fresh queue rather than draining the old one: anything still in it
        # belongs to the turn that just ended, and replaying that into the new
        # turn would duplicate messages.
        self._event_queue = asyncio.Queue()
        self._stream_closed = False
        if self._profile.stdin_mode is StdinMode.ACP:
            self._acp_last = None
            self._acp_error = None
            self._acp_settled = False
            await self._acp_send_prompt(prompt)
            return
        self._initial_uuid = await self.send_user_frame(prompt)

    async def stream(self) -> AsyncIterator[HarnessEvent]:
        while True:
            item = await self._event_queue.get()
            if item is _STREAM_END:
                return
            assert isinstance(item, HarnessEvent)
            yield item

    async def stop(self) -> None:
        """Terminate the subprocess, drain reader tasks. Idempotent."""
        proc = self._process
        if proc is None:
            return

        if self._acp is not None:
            self._acp.close("the agent was stopped")
        for pending in list(self._acp_tasks):
            await drain_cancelled(pending, "acp request")

        # Closing stdin lets the CLI exit gracefully (flush its result first).
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError, ValueError) as e:
                # A transport that is already gone, or an event loop that has
                # closed under us during interpreter shutdown. Neither is worth
                # failing a teardown over, but neither is worth hiding either.
                logger.debug("closing stdin failed: %s", e)

        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                # Escalate to the whole process GROUP so nested CLI children
                # (MCP servers, subagents) die too, not just the direct child
                # (turn-safety.md §2).
                logger.warning("CLI didn't exit on stdin close, terminating group")
                _terminate_process_group(proc, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    logger.warning("CLI didn't exit on SIGTERM, killing group")
                    _terminate_process_group(proc, signal.SIGKILL)
                    await proc.wait()

        for task, name in (
            (self._stdout_task, "stdout reader"),
            (self._stderr_task, "stderr reader"),
        ):
            await drain_cancelled(task, name)

        if not self._stream_closed:
            self._stream_closed = True
            try:
                self._event_queue.put_nowait(_STREAM_END)
            except asyncio.QueueFull:
                pass

        self._process = None
        self._stdout_task = None
        self._stderr_task = None

    async def interrupt(self) -> None:
        """Best-effort cancel of the in-flight turn. stop() does
        stdin-close → SIGTERM → SIGKILL escalation, which is sufficient;
        MCP-server children die with their parent.

        An ACP agent is asked first (`session/cancel`) and given a moment to
        settle: it then records the turn as cancelled in its own history, so
        the next `session/load` resumes a conversation that says so, instead
        of one cut off mid-tool-call."""
        if (
            self._acp is not None
            and self._acp_session is not None
            and self._acp_prompts > 0
            and self.is_alive()
        ):
            try:
                await self._acp.notify("session/cancel", {"sessionId": self._acp_session})
                async with asyncio.timeout(_ACP_CANCEL_GRACE_S):
                    while self._acp_prompts > 0 and self.is_alive():
                        await asyncio.sleep(0.05)
            except (TimeoutError, RuntimeError, OSError) as e:
                logger.info("acp cancel did not settle the turn: %s", e)
        await self.stop()

    # ------------------------------------------------------------------ helpers

    def _emit(self, event: HarnessEvent) -> None:
        if self._stream_closed:
            return
        self._event_queue.put_nowait(event)

    def _close_stream(self) -> None:
        """Signal end-of-stream to `stream()` consumers at a logical boundary
        (the terminal `result` event) before the subprocess actually exits."""
        if self._stream_closed:
            return
        self._stream_closed = True
        try:
            self._event_queue.put_nowait(_STREAM_END)
        except asyncio.QueueFull:
            pass

    @property
    def stderr_text(self) -> str:
        return "\n".join(self._stderr_lines)

    # ------------------------------------------------------------------ readers

    def set_idle_handler(
        self, handler: Callable[[HarnessEvent], Awaitable[None]] | None
    ) -> None:
        """Where events go when no turn is in flight.

        A held process keeps working after a turn ends — an async sub-agent
        is still running, and the CLI wakes the agent to report it when it
        lands. Those events belong to the session, not to the turn that
        happened to be open, so the session manager takes them here.
        """
        self._idle_handler = handler

    async def _handle_line(self, line: str) -> None:
        obj = parse_json_line(line)
        if obj is None:
            return
        if self._acp is not None:
            await self._handle_acp_inbound(obj)
            return
        await self._handle_obj(obj)

    async def _handle_obj(self, obj: dict[str, Any]) -> None:
        out = self._parser.parse(obj)
        for event in out.events:
            event.paths_written = self._profile.written_paths(event)
            event.octo = octo_call.of_event(self._profile, event)
            if self._stream_closed and self._idle_handler is not None:
                # Out of turn: hand it to the session rather than dropping it.
                try:
                    await self._idle_handler(event)
                except Exception:
                    logger.exception("idle event handler failed")
            else:
                self._emit(event)
        if out.end_of_stream:
            self._close_stream()

    async def _read_stdout(self) -> None:
        assert self._process and self._process.stdout
        try:
            async for raw in self._process.stdout:
                line = raw.decode(errors="replace").rstrip("\r\n")
                if not line:
                    continue
                try:
                    await self._handle_line(line)
                except Exception:
                    logger.exception(
                        "%s event parse crashed on: %s", self._profile.backend, line[:200]
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("stdout reader crashed")
        finally:
            if self._acp is not None:
                await self._acp_channel_closed()
            if not self._stream_closed:
                self._stream_closed = True
                try:
                    self._event_queue.put_nowait(_STREAM_END)
                except asyncio.QueueFull:
                    pass

    async def _read_stderr(self) -> None:
        assert self._process and self._process.stderr
        try:
            async for raw in self._process.stderr:
                line = raw.decode(errors="replace").rstrip("\r\n")
                if line:
                    self._stderr_lines.append(line)
                    logger.debug("CLI stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("stderr reader crashed")

    # ------------------------------------------------------------------ ACP

    async def _write_stdin(self, data: bytes) -> None:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise RuntimeError("CLI stdin is not open")
        proc.stdin.write(data)
        await proc.stdin.drain()

    def _acp_track(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._acp_tasks.add(task)
        task.add_done_callback(self._acp_tasks.discard)

    async def _acp_open(self, prompt: str, resume_id: str | None) -> None:
        """Open the agent's session and send the turn's prompt.

        `session/load` replays the whole conversation as updates before it
        answers (antigravity-backend.md §1); those are history the transcript
        already has, so they are not this turn's events and are dropped.
        """
        assert self._acp is not None and self._acp_spec is not None
        spec = self._acp_spec
        try:
            await self._acp.request(
                "initialize",
                {
                    "protocolVersion": acp.PROTOCOL_VERSION,
                    "clientCapabilities": acp.CLIENT_CAPABILITIES,
                },
            )
            if resume_id:
                self._acp_replaying = True
                try:
                    opened = await self._acp.request(
                        "session/load", {"sessionId": resume_id, **spec.session_params}
                    )
                finally:
                    self._acp_replaying = False
                session_id = resume_id
            else:
                opened = await self._acp.request("session/new", spec.session_params)
                session_id = str((opened or {}).get("sessionId") or "")
                if not session_id:
                    raise acp.AcpError("session/new", 0, "the agent opened no session")
            self._acp_session = session_id
            await self._handle_obj(acp.session_opened(session_id, opened))
            if spec.model and spec.model != acp.current_model(opened):
                await self._acp.request(
                    "session/set_model", {"sessionId": session_id, "modelId": spec.model}
                )
                await self._handle_obj(acp.model_set(session_id, spec.model))
        except acp.AcpError as e:
            self._acp_opening_failed = True
            self._acp_ready.set()
            await self._acp_fail(e)
            return
        self._acp_ready.set()
        try:
            await self._acp_send_prompt(prompt)
        except (acp.AcpError, RuntimeError, OSError) as e:
            await self._acp_fail(
                e if isinstance(e, acp.AcpError)
                else acp.AcpError("session/prompt", acp.CONNECTION_CLOSED, str(e))
            )

    async def _acp_send_prompt(self, text: str) -> None:
        """Send one `session/prompt` and settle the turn when it is the last.

        Returns once the request is written — what `send_user_frame` promises
        a steer — and waits for the answer in the background. Sent while a
        prompt is still running, the agent folds it into that turn: the
        earlier request answers at once and this one carries the turn on
        (antigravity-backend.md §1), which is why the turn ends on the last
        answer, not the first.
        """
        assert self._acp is not None
        if (self._stream_closed or self._acp_settled) and self._acp_prompts == 0:
            # The turn has ended, or its last answer is in and its end is
            # being handled: a prompt now would start an agent turn whose
            # answer nobody reads. The caller queues it as the next turn.
            raise RuntimeError("the turn has ended")
        # A steer can arrive while the session is still opening. `_acp_ready`
        # is set when it opens *or* fails to, so it never waits on nothing.
        await self._acp_ready.wait()
        session_id = self._acp_session
        if session_id is None or self._acp_opening_failed:
            raise RuntimeError("the agent's session did not open")
        self._acp_prompts += 1
        try:
            pending = await self._acp.start_request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
            )
        except BaseException:
            self._acp_prompts -= 1
            raise
        self._acp_track(self._acp_await_prompt(pending, session_id, text))

    async def _acp_await_prompt(self, pending: asyncio.Future[Any], session_id: str, text: str) -> None:
        """Wait for one prompt's answer; settle the turn if it was the last.

        A prompt the agent refuses only because the running one waits on an
        answer of ours (a steer that lands while a permission is being
        answered) is sent again once that answer is given, and stays counted
        meanwhile, so the turn waits for it rather than losing it."""
        binding = self._profile.acp
        tries = 0
        try:
            while True:
                try:
                    self._acp_last = await pending
                    break
                except acp.AcpError as e:
                    if (
                        binding is None
                        or not binding.busy_refusal(e.code, e.message)
                        or tries >= _ACP_BUSY_TRIES
                        or self._acp is None
                    ):
                        self._acp_error = e
                        break
                tries += 1
                await self._acp_owed_none.wait()
                await asyncio.sleep(_ACP_BUSY_PAUSE_S)
                try:
                    pending = await self._acp.start_request(
                        "session/prompt",
                        {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
                    )
                except (acp.AcpError, RuntimeError, OSError) as e:
                    self._acp_error = (
                        e if isinstance(e, acp.AcpError)
                        else acp.AcpError("session/prompt", acp.CONNECTION_CLOSED, str(e))
                    )
                    break
        finally:
            self._acp_prompts -= 1
        if self._acp_prompts > 0:
            return
        # Settled before anything is awaited, so no steer slips in between the
        # last answer and the turn's end and goes unread.
        self._acp_settled = True
        if self._acp_error is not None:
            await self._acp_fail(self._acp_error)
        else:
            await self._handle_obj(acp.turn_end(self._acp_session or "", self._acp_last))

    async def _acp_fail(self, error: acp.AcpError) -> None:
        if self._stream_closed:
            return
        await self._handle_obj(acp.turn_failed(self._acp_session, error))

    async def _handle_acp_inbound(self, obj: dict[str, Any]) -> None:
        assert self._acp is not None
        kind = acp.classify(obj)
        if kind == "response":
            if not self._acp.resolve(obj):
                logger.debug("acp: response to nothing outstanding: %s", str(obj)[:200])
        elif kind == "request":
            # Answered off the reader: an answer is a write, and the reader
            # must keep reading while it happens.
            self._acp_owed += 1
            self._acp_owed_none.clear()
            self._acp_track(self._acp_answer(obj))
        elif kind == "notification":
            if self._acp_replaying and obj.get("method") == "session/update":
                return
            await self._handle_obj(obj)
        else:
            logger.warning("acp: not JSON-RPC: %s", str(obj)[:200])

    async def _acp_answer(self, request: dict[str, Any]) -> None:
        """Answer one of the agent's own requests.

        Only permission is ours to give, and it is given by the agent's tool
        policy (antigravity-backend.md §4). Octopus offered no files and no
        terminal (`acp.CLIENT_CAPABILITIES`), so anything else is refused as
        unknown rather than answered with something made up.
        """
        assert self._acp is not None and self._acp_spec is not None
        method = request.get("method")
        params = request.get("params") or {}
        try:
            if method == "session/request_permission" and self._profile.acp is not None:
                tool_call = params.get("toolCall") or {}
                name, argument = self._profile.acp.tool_identity(tool_call)
                allowed = self._acp_spec.policy.permits(name, argument)
                if not allowed:
                    logger.info(
                        "%s: %s denied by the agent's tool policy",
                        self._profile.backend, name,
                    )
                await self._acp.respond(
                    request.get("id"),
                    result=acp.permission_answer(params.get("options") or [], allowed),
                )
            else:
                await self._acp.respond(
                    request.get("id"),
                    error=(acp.METHOD_NOT_FOUND, f"the client does not offer {method}"),
                )
        except (RuntimeError, OSError) as e:
            logger.info("acp: could not answer %s: %s", method, e)
        finally:
            self._acp_owed -= 1
            if self._acp_owed == 0:
                self._acp_owed_none.set()

    async def _acp_channel_closed(self) -> None:
        """The agent's stdout closed. Whatever it still owed is failed now,
        so a turn in flight ends with an error that says so — not a stream
        that simply stops."""
        assert self._acp is not None
        owed = self._acp_prompts > 0 or not self._acp_ready.is_set()
        self._acp.close("the agent exited")
        if not self._acp_ready.is_set():
            self._acp_opening_failed = True
            self._acp_ready.set()
        if owed and not self._stream_closed:
            tail = " | ".join(self._stderr_lines[-3:])
            await self._acp_fail(
                acp.AcpError(
                    "session/prompt",
                    acp.CONNECTION_CLOSED,
                    "the agent exited" + (f": {tail}" if tail else ""),
                )
            )


async def acp_exchange(
    tenant: TenantId,
    argv: list[str],
    kwargs: dict[str, Any],
    body: Callable[[acp.AcpConnection], Awaitable[Any]],
    *,
    timeout: float,
) -> Any:
    """A short ACP conversation outside any turn — what a native fork is
    (`session/load` then `session/fork`). `body` gets the connection and its
    result is returned; the process is stopped afterwards whatever happened.

    Nothing of a model runs here, so nothing may be granted: a permission
    request is refused, and anything else the agent asks is unknown.
    """
    argv, kwargs = prepare_spawn(argv, kwargs)
    await ensure_cwd(tenant, kwargs)
    proc = await get_runtime().exec(
        spawn_spec(tenant, argv, kwargs, stdin="pipe", line_limit=_STDOUT_LINE_LIMIT_BYTES)
    )
    stderr_tail: list[str] = []

    async def write(data: bytes) -> None:
        if proc.stdin is None or proc.stdin.is_closing():
            raise RuntimeError("the agent's stdin is closed")
        proc.stdin.write(data)
        await proc.stdin.drain()

    conn = acp.AcpConnection(write)

    async def read_stdout() -> None:
        assert proc.stdout is not None
        try:
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                obj = parse_json_line(line) if line else None
                if obj is None:
                    continue
                kind = acp.classify(obj)
                if kind == "response":
                    conn.resolve(obj)
                elif kind == "request":
                    params = obj.get("params") or {}
                    if obj.get("method") == "session/request_permission":
                        await conn.respond(
                            obj.get("id"),
                            result=acp.permission_answer(params.get("options") or [], False),
                        )
                    else:
                        await conn.respond(
                            obj.get("id"),
                            error=(acp.METHOD_NOT_FOUND, f"the client does not offer {obj.get('method')}"),
                        )
        finally:
            conn.close("the agent exited" + (f": {' | '.join(stderr_tail[-3:])}" if stderr_tail else ""))

    async def read_stderr() -> None:
        if proc.stderr is None:
            return
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if line:
                stderr_tail.append(line)
                del stderr_tail[:-20]

    readers = [
        asyncio.create_task(read_stdout(), name="acp-exchange-stdout"),
        asyncio.create_task(read_stderr(), name="acp-exchange-stderr"),
    ]
    try:
        async with asyncio.timeout(timeout):
            return await body(conn)
    finally:
        if proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError, ValueError) as e:
                logger.debug("closing the agent's stdin failed: %s", e)
        try:
            # agy exits on stdin EOF in well under a second (probe 6).
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except TimeoutError:
            _terminate_process_group(proc, signal.SIGKILL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                logger.warning("acp exchange: the agent did not exit after SIGKILL")
        for task in readers:
            await drain_cancelled(task, "acp exchange reader")
