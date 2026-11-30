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
    """Backend-neutral MCP server spec.

    Built once by `assembly.select_mcp_servers`; each profile renders the
    list into its own config form (`--mcp-config` JSON for Claude,
    `-c mcp_servers.*` TOML for Codex).

    Two transports, distinguished by whether `url` is set:

    - **stdio** (`command` + `args` + `env`): the CLI spawns the server as a
      subprocess. Built-in namespaces only, for argv inspection without a
      session; production always uses HTTP.
    - **streamable-HTTP** (`url` + `credential`): the CLI connects to a server
      the main app already hosts, so nothing is spawned. `credential` is the
      per-session bearer the server resolves an identity from — with stdio it
      travelled in `env`, which an HTTP server has no equivalent of.

    `key` is the namespace either way, and it is load-bearing: both CLIs derive
    the tool name from it (`mcp__<key>__<tool>`), so a key change renames every
    tool and invalidates every prompt that documents them.
    """

    key: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    credential: str = ""

    @property
    def is_http(self) -> bool:
        """Whether this entry is served over streamable-HTTP rather than
        spawned. Derived from the data, so no caller has to track a mode flag
        (the same reasoning as the profile's derived capabilities)."""
        return bool(self.url)


@dataclass(frozen=True)
class WebCapability:
    """How a backend does web search/fetch, for native deep research
    (native-deep-research.md §4). A profile with `web = None` has no web tools,
    so deep research is unavailable on it (gated like `can_fork`).

    `tool_names` are the backend's native web tool identifiers (Claude:
    WebSearch/WebFetch; Codex: web_search) — used to allow them on a research
    leaf and to recognize web activity in the event stream. `combined` marks a
    single search-and-read tool (Codex) vs separate search + fetch (Claude)."""

    tool_names: tuple[str, ...]
    combined: bool = False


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
    mcp_servers: list[McpServerEntry]  # selected built-ins + connectors
    credential: HarnessCredential | None
    # Per-agent native memory (docs/plans/memory.md): the canonical markdown
    # dir both harnesses point at. None when there's no owning agent.
    memory_dir: str | None = None
    # Native-deep-research web leaf (native-deep-research.md §4): when True, the
    # profile renders a SCOPED, read-only-ish turn that enables the backend's
    # web tools and forbids destructive/fan-out tools (no Bash/Write/subagents),
    # so a throwaway research leaf can search the web but can't touch the box.
    web_research: bool = False
    # Sub-agent definitions to register for this turn (native-subagents.md §6).
    # A profile without a surface for them simply doesn't render them.
    subagents: list[dict[str, Any]] = field(default_factory=list)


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


@dataclass(frozen=True)
class RuntimeProfile:
    """Everything that differs between harness kinds, as one record."""

    backend: str                 # "claude-code" | "codex" (matches the persisted field)
    binary: str                  # "claude" | "codex"
    tools_prompt: str            # in-app-tools blurb (per-framework wording)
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
    # Web search/fetch capability for native deep research (§4); None = the
    # backend has no web tools, so research is gated off on it.
    web: WebCapability | None = None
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
