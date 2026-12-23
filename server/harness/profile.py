"""The `RuntimeProfile` — one data record per harness kind.

This is the heart of the data-driven design (VM0's `Record<framework,…>`
shape in Python): there are no `ClaudeCodeHarness`/`CodexHarness`
subclasses. There is one `Harness` class, one `HarnessRun` engine, and
two `RuntimeProfile` *values* (`CLAUDE_CODE` in claude_code.py, `CODEX` in
codex.py) that supply the few genuinely per-framework pieces — argv
rendering, event parsing, one-shot, login, transcript codec — as data +
small collaborators.

The shared `assembly.py` pre-computes the neutral inputs (selected MCP
servers, composed system prompt) into a `TurnContext`; the profile's
`build_turn_argv` only renders that into a concrete CLI command.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from .events import HarnessCredential, HarnessEvent
from .login import LoginDriver


@dataclass
class McpServerEntry:
    """Backend-neutral MCP server spec: one connector installation's namespace.

    Built once by `assembly.select_mcp_servers`; each profile renders the
    list into its own config form (`--mcp-config` JSON for Claude,
    `-c mcp_servers.*` TOML for Codex).

    Every entry is streamable-HTTP: the CLI connects to a namespace the main
    app already serves, so nothing is spawned. `credential` is the
    per-session, per-installation bearer the server resolves an identity from.

    `key` is the namespace, and it is load-bearing: both CLIs derive the tool
    name from it (`mcp__<key>__<tool>`), so a key change renames every tool.
    """

    key: str
    url: str
    credential: str


@dataclass
class TurnContext:
    """Fully-assembled, neutral inputs for one turn — what `build_turn_argv`
    renders. The shared work (MCP selection, system-prompt composition,
    working-dir absolutization) already happened in `assembly.py`."""

    prompt: str
    working_dir: str                  # absolute
    resume_id: str | None
    system_prompt: str                # composed: persona + tools blurb + connectors
    model: str | None
    tool_allow: list[str] | None
    tool_deny: list[str] | None
    mcp_servers: list[McpServerEntry]  # one per enabled connector installation
    credential: HarnessCredential | None
    # Per-agent native memory (docs/plans/memory.md): the canonical markdown
    # dir both harnesses point at. None when there's no owning agent.
    memory_dir: str | None = None
    # Sub-agent definitions to register for this turn (native-subagents.md §6).
    # A profile without a surface for them simply doesn't render them.
    subagents: list[dict[str, Any]] = field(default_factory=list)
    # The Agent's skills directory, for a profile that loads it natively
    # (`skills == "plugin_dir"`). A profile that lists skills has them in
    # `system_prompt` already.
    skills_dir: str | None = None


@dataclass
class OneShotContext:
    """Inputs for a lean, tool-free single model call (`run_oneshot`)."""

    prompt: str
    model: str | None = None
    credential: HarnessCredential | None = None
    working_dir: str | None = None
    # Whose call this is — the tenant whose runtime runs it
    # (runtime-providers.md §3). None for the install itself.
    user_id: str | None = None


@dataclass
class ParseOutput:
    """Result of feeding one stdout JSON object to an `EventParser`."""

    events: list[HarnessEvent] = field(default_factory=list)
    end_of_stream: bool = False


class EventParser(ABC):
    """Per-turn stdout normalizer. A fresh instance is created for each run
    (`profile.new_event_parser()`), so it may hold the small per-turn state
    the protocols need — e.g. the captured session/thread id surfaced on
    `session_started` before `result` arrives."""

    @abstractmethod
    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        """Map one parsed stdout JSON object to zero+ events, flagging
        end-of-stream when the turn's terminal event (result) lands."""


class TranscriptCodec(Protocol):
    """Read/write a harness's on-disk transcript format (export/import).

    Present only for harnesses that support handoff/pull (Claude's JSONL);
    `None` on a profile means export/import is unsupported (Codex)."""

    def parse_file(self, path: str) -> Any: ...
    def write_file(
        self,
        path: str,
        messages: list[Any],
        session_id: str | None,
        working_dir: str | None,
    ) -> None: ...


class StdinMode(str, Enum):
    """What a backend's stdin is for (inline-steering.md §6).

    One enum rather than two booleans: "the prompt arrives on stdin" and
    "stdin is closed right after spawn" are mutually exclusive, and separate
    flags could express the combination that must never exist.
    """

    #: Prompt is in argv; stdin gets EOF immediately. Codex reads stdin even
    #: with a positional prompt and blocks forever waiting on EOF, so closing
    #: it is what lets the turn proceed.
    CLOSE_AFTER_SPAWN = "close_after_spawn"

    #: Prompt — and any mid-turn follow-up — are written as JSON lines on
    #: stdin, which therefore stays open for the life of the process.
    STREAM_JSON = "stream_json"

    #: The CLI is an Agent Client Protocol agent (`acp.py`): stdin and stdout
    #: carry JSON-RPC both ways for the life of the process, the prompt is a
    #: `session/prompt` request, and the agent's own requests (permission)
    #: are answered on the same pipe (antigravity-backend.md §2).
    ACP = "acp"

    @property
    def holds_process(self) -> bool:
        """Whether one process serves many turns — and so whether a turn can
        be steered while it runs: both need a channel that stays open after
        the prompt is delivered (inline-steering.md §8)."""
        return self is not StdinMode.CLOSE_AFTER_SPAWN


@dataclass(frozen=True)
class AcpBinding:
    """What an ACP profile supplies beside its argv (antigravity-backend.md
    §3). `turn` renders the session params, model and tool policy of a turn
    (an `acp.AcpTurnSpec`); `tool_identity` names the tool a permission
    request is for, in Octopus's vocabulary, with the argument a
    Claude-style policy entry matches (`Bash(git:*)`) — the same mapping the
    profile's parser uses for the transcript, so the policy and what the
    person reads agree. Typed loosely to keep `acp` out of this module."""

    turn: Callable[[TurnContext], Any]
    tool_identity: Callable[[dict[str, Any]], tuple[str, str | None]]
    # Whether a refused `session/prompt` was refused only because the running
    # prompt is waiting on an answer of the client's (a permission): the
    # prompt is sent again once that answer is given, not lost.
    busy_refusal: Callable[[int, str], bool] = lambda _code, _message: False


def _writes_nothing(_event: Any) -> list[str]:
    return []


def _no_shell(_tool_name: str | None, _tool_input: Any) -> str | None:
    return None


@dataclass(frozen=True)
class RuntimeProfile:
    """Everything that differs between harness kinds, as one record."""

    backend: str                 # "claude-code" | "codex" | "antigravity" (the persisted field)
    binary: str                  # "claude" | "codex" | "agy"
    # What the person reads: "Claude Code", "Codex", "Antigravity".
    display_name: str
    # Whose account the person signs in with: "Anthropic", "ChatGPT",
    # "Google". Shown by the sign-in chooser; "" for a CLI with no sign-in.
    sign_in_with: str
    # What the `octox` guide's background-task section adds for this CLI: how
    # its own shell tool treats a long command (octo_guide.py). "" for nothing.
    shell_note: str
    credential_style: str        # "env_secret" | "home_dir"
    # Internal Claude-CLI bug workaround flag (not a product capability):
    # the session_manager run loop respawns with "continue" after a
    # premature mid-turn exit only when this is set.
    premature_exit_recovery: bool
    # How the CLI is fed its prompt, and therefore what stdin is for
    # (inline-steering.md §6).
    stdin_mode: StdinMode
    # Renderers / parsers (module functions in the profile's file):
    build_turn_argv: Callable[[TurnContext], tuple[list[str], dict[str, Any]]]
    new_event_parser: Callable[[], EventParser]
    build_oneshot_argv: Callable[[OneShotContext], tuple[list[str], dict[str, Any]]]
    parse_oneshot_stdout: Callable[[str], str]
    # Lowercased substrings that identify an auth-credential rejection in
    # THIS backend's CLI error output (harness-credential-reauth.md §3). A
    # failed turn whose combined error text contains any of them is treated
    # as an expired/invalid credential; `Harness.is_auth_error` matches them.
    # Empty tuple = no reactive auth detection for this backend.
    auth_error_patterns: tuple[str, ...] = ()
    # Lowercased substrings that identify a TRANSIENT provider-reliability
    # failure (5xx / overloaded / dropped connection / timeout) in this
    # backend's CLI error output (harness-transient-retry.md §3). A failed
    # turn matching these is retried with backoff. Must stay free of auth
    # phrases (handled separately) and quota/credit phrases (never retried).
    transient_error_patterns: tuple[str, ...] = ()
    # Lowercased substrings that identify a PERMANENT rejection of the request
    # itself — a 400, an unknown model, a malformed request — in this
    # backend's terminal error (harness-errors.md §3). Never retried, checked
    # before the stale-session and transient classifiers, and matched against the terminal event
    # only, so a log line can't make a retryable failure look permanent or the
    # other way round.
    permanent_error_patterns: tuple[str, ...] = ()

    # Phrases meaning "the resume id this session is pinned to no longer
    # exists on this engine" — its local transcript was rotated, cleaned or
    # written by another machine. Distinct from auth (the credential is fine)
    # and from transient (retrying the same id fails forever): the only way
    # out is to drop the id and start a fresh engine-side conversation, which
    # `SessionManager._run_backend` does exactly once per turn.
    stale_session_patterns: tuple[str, ...] = ()
    # Whether the composed system prompt should carry the agent-memory blurb
    # (docs/plans/memory.md §3). Codex: True (no native memory — it reads/
    # writes the canonical dir with file tools by instruction). Claude: False
    # (native memory, pointed at the canonical dir via an env override).
    injects_memory_prompt: bool = False
    # How the engine is given its Agent's skills (skills.md §5), confirmed on
    # real runs: "plugin_dir" — the Agent's skills directory, laid out as a
    # plugin, loaded natively (Claude Code, `--plugin-dir`); "listed" — each
    # skill's name, description and SKILL.md path in the run's system prompt,
    # read when one applies (Codex, Antigravity). None: cannot be given skills.
    skills: str | None = None
    # Where the engine finds skills of its own, outside what Octopus gives it
    # (skills.md §2.3): `own_skill_dirs(home)` — `home` the sign-in's home for
    # a `home_dir` credential, else None — is (where they come from, the
    # directory; `~` is the runtime's home). Shown on an Agent's Skills, read
    # only. `workdir_skills` is the folder a working directory's own go in.
    own_skill_dirs: Callable[[str | None], list[tuple[str, str]]] = lambda _home: []
    workdir_skills: str = ""
    # Whether this backend can be forked (session-rewind.md §3). A
    # backend supplies `prepare_fork` + a working resume strategy
    # (NATIVE_TRANSCRIPT or HISTORY_REPLAY). Both v1 backends set True; a
    # future backend with no strategy leaves it False and the "Fork from
    # here" affordance renders disabled. Surfaced via `SessionInfo.can_fork`.
    can_fork: bool = False
    # Model names this harness's CLI is known to accept, offered by `/model`.
    # A *shortlist*, not a whitelist: the route stores whatever string it is
    # given, because both CLIs take names this list cannot know about and a
    # model released next week must not need an Octopus release. Empty is
    # fine — `/model <name>` still works, and the picker also offers whatever
    # models the user's own agents and sessions already use.
    models: tuple[str, ...] = ()
    # The npm package this harness's CLI is published as, so the health check
    # (harness-errors.md §5) can say whether the installed one is current.
    # None = no registry to ask; the check still reports missing/broken.
    npm_package: str | None = None
    # Where a CLI that is not on npm publishes its current release: a JSON
    # manifest with a `version` (agy's updater manifest). Same use.
    release_manifest: str | None = None
    # The `ARG`s of Octopus's Dockerfile that pin this CLI in the image, the
    # version's first. The image is the only place a CLI is upgraded — never in
    # place (harness-errors.md §5.1) — so an update is a release that moves
    # these; `tests/test_cli_updates.py` fails for a name the Dockerfile lacks.
    image_pins: tuple[str, ...] = ()
    # Collaborators (optional features):
    login: LoginDriver | None = None
    transcript_codec: TranscriptCodec | None = None
    # Fork strategy collaborators (session-rewind.md §3). `fork_prepare`
    # synthesizes backend-specific resume state and returns a `ForkArtifact`;
    # `fork_cleanup` sweeps any partial artifacts left by an incomplete saga.
    # Both async. None on a backend with no fork strategy (can_fork stays
    # False). Typed as Any to avoid importing the fork DTOs into this module.
    fork_prepare: Callable[..., Any] | None = None
    fork_cleanup: Callable[..., Any] | None = None
    # Full-copy fork (session-fork.md): copy the backend's NATIVE
    # transcript (the parent's real conversation file) into a fresh resumable id
    # at the fork's location, so a `/fork` duplicate continues with real context
    # instead of replaying the whole history into the first prompt. Returns a
    # `ForkArtifact`; falls back to `needs_replay=True` when the parent has no
    # native transcript yet. None on a backend with no native-copy strategy
    # (callers then fall back to replay). Async; Any to avoid importing DTOs.
    fork_copy: Callable[..., Any] | None = None
    # Which paths an event writes (ledger-and-agentboard.md §6) — which tool
    # calls edit files is a fact about the CLI, so it is named here and
    # nowhere else. `written_paths` reads a live event; `history_written_paths`
    # reads one stored history row (`MessageContent` as a dict), for the
    # Ledger's backfill. Both answer [] for anything that writes nothing.
    written_paths: Callable[[HarnessEvent], list[str]] = _writes_nothing
    history_written_paths: Callable[[dict[str, Any]], list[str]] = _writes_nothing
    # The command line a shell tool call runs, from its (tool name, input) —
    # live or stored — or None for any other call (octo-cli.md §8.4). Which
    # tool is the shell, and how the CLI wraps the command, are facts about
    # the CLI; `octo_call` reads the command itself.
    shell_command: Callable[[str | None, Any], str | None] = _no_shell
    # Set exactly when `stdin_mode` is ACP.
    acp: AcpBinding | None = None
    # What every process of this CLI is given, whatever it is run for — a
    # turn, a one-shot, a sign-in, a version check. Antigravity: its
    # self-updater switched off, so the verified build is the one that runs.
    cli_env: dict[str, str] = field(default_factory=dict)
    # A `home_dir` credential is a directory the CLI keeps its sign-in in.
    # `credential_home(tenant, credential_id)` is where, in the owner's
    # runtime; `credential_marker` is the file, relative to it, whose presence
    # means the sign-in completed (Codex: `auth.json`). Both None/"" for
    # `env_secret`.
    credential_home: Callable[[str | None, str], str] | None = None
    credential_marker: str = ""
    # Usage (usage.md §4, §6). `usage_model(tenant, credential, resume_id)`
    # names the model a turn ran on when the engine's turn event does not
    # (Codex: the rollout's latest `turn_context`) — async, None when it
    # cannot tell; None where the parser already knows. `usage_history(ctx)`
    # reads what the engine kept of earlier turns in a runtime, as an async
    # iterator of `HistoryUsage`; None for an engine that keeps nothing.
    usage_model: Callable[..., Any] | None = None
    usage_history: Callable[..., Any] | None = None

    def __post_init__(self) -> None:
        if (self.stdin_mode is StdinMode.ACP) != (self.acp is not None):
            raise ValueError(
                f"{self.backend}: an ACP profile needs an AcpBinding, and only it"
            )
        directory = (self.credential_home is not None, bool(self.credential_marker))
        if directory != ((True, True) if self.credential_style == "home_dir" else (False, False)):
            raise ValueError(
                f"{self.backend}: a home_dir credential needs credential_home and "
                "credential_marker, and only it"
            )
