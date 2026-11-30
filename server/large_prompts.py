"""Spill oversize prompts to disk and hand the backend a pointer.

Linux's `MAX_ARG_STRLEN` ceiling (~128 KB / 32 pages) means `execve`
fails with `E2BIG` if any single argv element is larger. Octopus
passes the user prompt to `claude` as a positional argv after `--`
(the VM0 shape — see `docs/post-mortems/2026-05-18-bg-pipeline-hardening.md` §2),
so any prompt over the ceiling is unspawnable.

In the wild this fires most often on bg-task-result injection
(test-suite stdout, `cargo build` output, big greps), but it can
also trip on a user pasting a large block directly into the chat.

Strategy: any prompt whose UTF-8 size exceeds
LARGE_PROMPT_THRESHOLD_BYTES is written to a per-session spill file,
and the backend receives a small **pointer prompt** that tells the
model to `Read` the file in full before responding. The model's Read
tool supports offset/limit and Grep, so prompts much larger than the
model's own context window are still consumable — the model decides
what to ingest.

Spill files live in the session owner's runtime (runtime-providers.md §12),
at `<paths(owner).large_prompts>/<session_id>/<uuid>.txt` — the path in the
pointer is the one the agent's `Read` opens, wherever the runtime is. They are
wiped by `delete_session_large_prompts` when the session is deleted.
"""

from __future__ import annotations

import logging
import posixpath
import uuid

from .runtime import TenantId, get_runtime

logger = logging.getLogger(__name__)

# 100 KB UTF-8 bytes. Sits comfortably under the 131,072-byte
# MAX_ARG_STRLEN cap with room for the other argv elements
# (--mcp-config JSON, --append-system-prompt text, --resume id, etc.)
# that share the same exec call.
LARGE_PROMPT_THRESHOLD_BYTES = 100 * 1024

# Markers that must survive the spill — if the original prompt
# starts with one of these, the pointer prompt carries it forward
# at the front so downstream consumers that key off the marker
# (e.g. the frontend's "auto" badge for bg-task-result) keep working.
_PRESERVED_MARKERS = ("[bg-task-result]", "[octopus-large-prompt]")


def _session_dir(tenant: TenantId, session_id: str) -> str:
    """Per-session spill directory, as the runtime sees it (a write creates it).

    Guards against a malformed session_id scribbling outside the root
    — session ids are uuid4 hex prefixes in production, but defensive
    in case a future caller passes user input through.
    """
    if not session_id or "/" in session_id or "\\" in session_id or session_id in (".", ".."):
        raise ValueError(f"invalid session_id for large-prompt spill: {session_id!r}")
    return posixpath.join(str(get_runtime().paths(tenant).large_prompts), session_id)


def _extract_preserved_marker(prompt: str) -> str | None:
    """Return the leading marker if the prompt starts with one, else None.

    Used so a spilled bg-task-result prompt still begins with
    `[bg-task-result]` in what the backend sees — the frontend keys
    off that exact prefix for the auto badge.
    """
    for marker in _PRESERVED_MARKERS:
        if prompt.startswith(marker):
            return marker
    return None


async def spill_if_large(tenant: TenantId, session_id: str, prompt: str) -> str:
    """Return the prompt unchanged if it fits in argv; otherwise spill
    it to the owner's runtime and return a small pointer prompt.

    The pointer prompt:
      - preserves a recognized leading marker (so frontend/auto-badge
        logic that keys off `[bg-task-result]` keeps working)
      - states the absolute path to the spill file
      - explicitly instructs the model to Read it in full before
        responding (so it can't be missed)
    """
    data = prompt.encode("utf-8")
    byte_size = len(data)
    if byte_size <= LARGE_PROMPT_THRESHOLD_BYTES:
        return prompt

    path = posixpath.join(_session_dir(tenant, session_id), f"{uuid.uuid4().hex}.txt")
    # `write_file` is atomic: the model's Read never sees half the message.
    await get_runtime().write_file(tenant, path, data)

    marker = _extract_preserved_marker(prompt)
    prefix = f"{marker} " if marker else ""
    pointer = (
        f"{prefix}[octopus-large-prompt] The actual user message is "
        f"{byte_size:,} bytes — too large to deliver inline. "
        f"It's saved at {path}. Read that file in full to see the "
        f"message, then respond to it. Use Read with offset/limit and "
        f"Grep if it's larger than your context window."
    )
    logger.info("Spilled %d-byte prompt for session %s to %s", byte_size, session_id, path)
    return pointer


async def delete_session_large_prompts(tenant: TenantId, session_id: str) -> None:
    """Wipe the session's spill dir. No-op if missing. Best-effort —
    a failed removal shouldn't block session deletion, so it is logged."""
    try:
        await get_runtime().remove(tenant, _session_dir(tenant, session_id), recursive=True)
    except (OSError, ValueError):
        logger.warning("could not remove the spilled prompts of %s", session_id, exc_info=True)
