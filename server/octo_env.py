"""What a session's processes are given to reach `/api/v1` (octo-cli.md §2.2, §7.4).

Two variables, the same for every backend and every process a session starts
— its turns, the shells those run, and its bg tasks — so that whatever runs
`octox` inside a session is that session as far as the server can tell.

- `OCTO_TOKEN` is the session's MCP scope bearer: signed, expiring, naming
  the session and its owner. Minted per process, like the bearers the MCP
  entries carry.
- `OCTO_API_BASE` is the server as seen from where the session runs — the
  runtime's `callback_base`, so the same client works on this box and inside
  a tenant's VM (runtime-providers.md §7).
"""

from __future__ import annotations

from .mcp_identity import mint
from .runtime import get_runtime


def octo_env(session_id: str, user_id: str | None) -> dict[str, str]:
    return {
        "OCTO_TOKEN": mint(session_id, None, user_id),
        "OCTO_API_BASE": get_runtime().callback_base(user_id),
    }
