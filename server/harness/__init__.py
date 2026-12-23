"""The harness layer — the single boundary for all model/runtime interaction.

One `Harness` class configured by a `RuntimeProfile` value per backend
kind (no per-framework subclasses). See docs/plans/harness-layer.md.

Profiles self-register on import; importing this package wires them up
(the claude_code/codex/antigravity imports below run their `register(...)` calls).
"""

from __future__ import annotations

from .events import (
    HarnessCredential,
    HarnessEvent,
    HarnessOneshotError,
    HistoryUsage,
    SubagentUpdate,
    TokenCounts,
    TurnUsage,
    UsageHistoryContext,
)
from .fork import (
    HISTORY_REPLAY,
    NATIVE_TRANSCRIPT,
    BackendForkNotSupported,
    ForkArtifact,
)
from .harness import Harness
from .login import LoginDriver, LoginMethod
from .profile import (
    EventParser,
    McpServerEntry,
    OneShotContext,
    ParseOutput,
    RuntimeProfile,
    StdinMode,
    TranscriptCodec,
    TurnContext,
)
from .registry import (
    DEFAULT_BACKEND,
    all_backends,
    available_backends,
    backend_display_name,
    get_harness,
    has_backend,
    register,
)
from .run import HarnessRun, RunConfig

__all__ = [
    "HarnessCredential",
    "HarnessEvent",
    "HistoryUsage",
    "SubagentUpdate",
    "TokenCounts",
    "TurnUsage",
    "UsageHistoryContext",
    "HarnessOneshotError",
    "Harness",
    "HarnessRun",
    "RunConfig",
    "RuntimeProfile",
    "StdinMode",
    "TurnContext",
    "OneShotContext",
    "McpServerEntry",
    "EventParser",
    "ParseOutput",
    "TranscriptCodec",
    "ForkArtifact",
    "BackendForkNotSupported",
    "NATIVE_TRANSCRIPT",
    "HISTORY_REPLAY",
    "LoginDriver",
    "LoginMethod",
    "register",
    "get_harness",
    "has_backend",
    "all_backends",
    "available_backends",
    "backend_display_name",
    "DEFAULT_BACKEND",
]

# Profile registration: importing the profile modules runs their
# `register(Harness(...))` side effects, in this order — the order every list
# of backends is shown in (the agent form's picker, the Harness page).
# isort: off
from . import claude_code  # noqa: E402,F401  (registers the claude-code harness)
from . import codex  # noqa: E402,F401  (registers the codex harness)
from . import antigravity  # noqa: E402,F401  (registers the antigravity harness)
# isort: on
