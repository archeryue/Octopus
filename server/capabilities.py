"""What an Agent may do through `octox` (octo-cli.md §8.2).

Seven capabilities, one per thing an agent can set in motion inside Octopus
(the seventh, `skills`, from skills.md §2.2).
Each is a `/api/v1` write scope a session gets only when its agent has the
capability. They replace the six built-in MCP namespaces an agent used to list
in `agents.mcp_servers`: `octox` is now the one way in, and what an agent may do
is a property of the agent, not of which tool schemas ride in its turns.

Reads are not capabilities. Every session reads across its account, through
`Caller.may_read_agent`.
"""

from __future__ import annotations

from collections.abc import Iterable

# In the order the agent page lists them.
CAPABILITIES: tuple[str, ...] = ("bg", "schedule", "delegate", "ask", "artifacts", "apps", "skills")

# What a new agent gets: every capability but writing skills, which its person
# turns on (skills.md §2.2). The system agent, Octo, has every one.
DEFAULT_CAPABILITIES: tuple[str, ...] = tuple(c for c in CAPABILITIES if c != "skills")

# The write scope each one grants a session (`api_v1/caller.py`).
CAPABILITY_SCOPES: dict[str, str] = {
    "bg": "bg:write",
    "schedule": "schedules:write",
    "delegate": "delegations:write",
    "ask": "questions:write",
    "artifacts": "artifacts:write",
    "apps": "apps:write",
    "skills": "skills:write",
}

# The built-in MCP namespace each one replaces, for the one-time migration of
# `agents.mcp_servers` (db/base.py). Only `ask_agent` was named differently.
_FROM_MCP_SERVER = {
    "bg": "bg",
    "schedule": "schedule",
    "ask_agent": "delegate",
    "ask": "ask",
    "artifacts": "artifacts",
    "apps": "apps",
}


def normalize(values: Iterable[str]) -> list[str]:
    """Known capabilities only, once each, in the canonical order.

    An unknown name is dropped rather than refused here; the API models refuse
    one at the edge (`models.AgentCreate`), so this only ever cleans what is
    already stored.
    """
    given = set(values)
    return [c for c in CAPABILITIES if c in given]


def from_mcp_servers(names: Iterable[str]) -> list[str]:
    """The capabilities an agent's old built-in MCP list amounts to.

    A name with no capability behind it (`viewer`, `research`, both long gone)
    is dropped: it gave the agent nothing then, and gives it nothing now.
    """
    return normalize(_FROM_MCP_SERVER[n] for n in names if n in _FROM_MCP_SERVER)
