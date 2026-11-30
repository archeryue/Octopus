"""Per-agent native-memory provisioning (docs/plans/memory.md).

Memory is each harness's NATIVE, agent-written markdown memory, persisted and
scoped per agent under ``<agents_dir>/<agent_id>/memory/`` — one canonical
directory both harnesses point at:

- **Claude** sets ``CLAUDE_COWORK_MEMORY_PATH_OVERRIDE`` to this dir, which
  relocates only its auto-memory dir. ``CLAUDE_CONFIG_DIR`` is left at the host
  default, so Claude's session transcripts (``--resume`` data) and auth are
  untouched.
- **Codex** gets the dir's absolute path in its ``developer_instructions`` and
  reads/writes it with file tools. ``CODEX_HOME`` is unchanged.

Memory is thus fully decoupled from both harnesses' config/auth dirs. Pure path
helpers + idempotent provisioning, through the owner's runtime; no global
state. Paths are read at call time so a test's settings override is seen.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .runtime import get_runtime

logger = logging.getLogger(__name__)


def _agents_root(user_id: str | None) -> Path:
    """Where agents' state lives — this account's, or the install's — as the
    owner's runtime sees it (multi-tenancy.md §6, runtime-providers.md §12).
    `user_id=None` is the install's `agents_dir`, which is both what a
    pre-accounts install has and what an upgraded one keeps until §9 moves it.
    """
    return get_runtime().paths(user_id).agents


def agent_state_dir(agent_id: str, user_id: str | None) -> Path:
    """``<agents_root>/<agent_id>/`` — the agent's durable state root."""
    if not agent_id or "/" in agent_id or agent_id in (".", ".."):
        raise ValueError(f"invalid agent id: {agent_id!r}")
    return _agents_root(user_id) / agent_id


def agent_memory_dir(agent_id: str, user_id: str | None) -> Path:
    """The canonical per-agent memory dir (native markdown, shared by both
    harnesses)."""
    return agent_state_dir(agent_id, user_id) / "memory"


async def ensure_agent_dirs(agent_id: str, user_id: str | None) -> None:
    """Create the canonical ``memory/`` dir in the owner's runtime
    (idempotent)."""
    await get_runtime().make_dirs(user_id, str(agent_memory_dir(agent_id, user_id)))


async def remove_agent_dir(agent_id: str, user_id: str | None) -> None:
    """Delete the agent's entire state tree. Called on hard agent delete;
    archiving keeps the files. Best-effort: the row is already gone, so a
    failure is logged rather than raised."""
    try:
        await get_runtime().remove(user_id, str(agent_state_dir(agent_id, user_id)), recursive=True)
    except OSError:
        logger.warning("could not remove the state of agent %s", agent_id, exc_info=True)
