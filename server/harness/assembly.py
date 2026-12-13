"""Shared per-turn context assembly — the de-duplicated middle.

Both harnesses need the same two things computed before rendering argv: the
MCP servers a turn is given — one per connector installation the agent has
(octo-cli.md §8: Octopus's own interface is `octox`, not MCP) — and the composed
system prompt (persona + the `octox` guide for the agent's capabilities + the
connectors blurb + memory and fork notes). This module owns both, so a change
to either is one edit rather than one per profile. The profile's
`build_turn_argv` only *renders* the neutral result.
"""

from __future__ import annotations

from typing import Any

from .profile import McpServerEntry


def callback_identity(user_id: str | None) -> str:
    """What every connector entry's URL and bearer are derived from: the
    server as the tenant's runtime reaches it, and the key bearers are signed
    with. Part of a held process's spawn signature — a process reused after
    either moved would call a socket that is not there, or present bearers
    nothing verifies."""
    from ..config import settings as _settings  # local import: avoid cycle at load
    from ..runtime import get_runtime

    return f"{get_runtime().callback_base(user_id)}|{_settings.auth_token}"


def select_mcp_servers(
    connectors: list[tuple[Any, Any]],
    session_id: str | None,
    *,
    user_id: str | None,
) -> list[McpServerEntry]:
    """One streamable-HTTP entry per enabled connector installation, pointing
    at the namespace this app serves for its kind — nothing is spawned
    (polish-2026-09.md §4 B1).

    A connector's tools need the installation's token, which only a
    session-scoped bearer can fetch, so without a session there are none.
    """
    if not session_id:
        return []
    from ..mcp_http import mount_path
    from ..mcp_identity import mint
    from ..runtime import get_runtime

    # Where the CLI, running in the tenant's runtime, reaches this server.
    base = get_runtime().callback_base(user_id)
    # Connector keys stay per-installation even though all installations of a
    # kind share one URL: the key is what both CLIs build tool names from, so
    # it stays stable while the mount is shared, and which installation a call
    # belongs to comes from its bearer instead. The bearer also carries whose
    # call this is (multi-tenancy.md §7), so a tool body has an owner without
    # a round trip and the signature covers it.
    return [
        McpServerEntry(
            key=connector.mcp_key(installation),
            url=f"{base}{mount_path(_connector_namespace(connector))}/mcp",
            credential=mint(session_id, _installation_id(installation), user_id),
        )
        for connector, installation in connectors
    ]


def _installation_id(installation: Any) -> str | None:
    """The installation's id, however it arrives.

    `ConnectorInstallation` is a model with an `.id`, which is what the
    connector framework passes and what `mcp_key` itself reads — but the same
    pair is a plain row in places that load it straight from the database.
    Reading only one shape silently produced `None`, which would have left a
    connector call unable to say *which* account it was for while still looking
    correct in every other respect.
    """
    got = getattr(installation, "id", None)
    if got:
        return str(got)
    if isinstance(installation, dict):
        raw = installation.get("id")
        return str(raw) if raw else None
    return None


def _connector_namespace(connector: Any) -> str:
    """Which mount serves this connector — the kind says (`mcp_namespace`):
    a built-in's own module, the generic `actions` one for a kind with
    host-executed actions (endlexapi-connector.md §4), or `remote` for a custom
    Connector (plugins.md §2)."""
    return connector.mcp_namespace


def render_memory_blurb(memory_dir: str) -> str:
    """Instructions for an agent's durable, cross-session markdown memory
    (docs/plans/memory.md §3). Injected only for harnesses without native
    memory (Codex); Claude relies on its own auto-injected MEMORY.md. The
    format mirrors Claude's native memory (frontmatter facts + a MEMORY.md
    index) so the two are interchangeable on a backend switch."""
    return f"""\
== Long-term memory ==

You have a durable, cross-session memory for this agent, stored as Markdown \
files at:
  {memory_dir}

At the START of a task, read `{memory_dir}/MEMORY.md` (if it exists) to recall \
what you already know about this user and their projects. When you learn a \
durable fact worth keeping for future sessions — a stable preference, a \
project constraint, how the user wants things done — record it:
  - write/update a focused file `{memory_dir}/<slug>.md` with YAML frontmatter \
(`name`, `description`, `metadata.type` = user|feedback|project|reference) \
followed by the fact in prose;
  - add/update a one-line pointer in `{memory_dir}/MEMORY.md`: \
`- [Title](<slug>.md) — short hook`.
Keep entries durable and de-duplicated: update an existing file rather than \
adding a near-duplicate, and delete a file (and its MEMORY.md line) when it \
becomes wrong. Don't record secrets, throwaway details, or this session's \
transient state. Use your normal file-read/-write tools for these files."""


def render_skills_blurb(skills: list[dict[str, str]]) -> str:
    """An Agent's skills, for an engine that is told them (skills.md §5): what
    a native skill list gives a model — a name and when to use it — and where
    the rest is, read only when it applies."""
    lines = "\n".join(f"- {s['name']}: {s['description']} -> {s['path']}" for s in skills)
    return (
        "# Your skills\n"
        "Skills are instructions for particular tasks, kept by your person. When a "
        "task matches a skill's description, read its SKILL.md first (with your "
        "file-reading tool) and follow it; read the other files it names only when "
        "it says to. Do not change these files: they are rewritten from your "
        "person's library.\n"
        f"{lines}"
    )


def compose_system_prompt(
    persona: str | None,
    octo_guide: str,
    connectors: list[tuple[Any, Any]],
    memory_dir: str | None = None,
    inject_memory: bool = False,
    fork_note: str | None = None,
    skills: list[dict[str, str]] | None = None,
) -> str:
    """persona (if any) ahead of the `octox` guide, then the
    connectors blurb (if any), then the memory blurb (when the harness has no
    native memory and an agent memory dir exists), then the fork first-turn
    note (session-rewind.md §5.6.4 — framing the model needs to read the
    forked world correctly). Re-sent every turn — the CLIs don't persist system
    prompts across resume."""
    from ..connectors.base import render_connectors_blurb

    out = octo_guide
    if persona:
        out = f"{persona}\n\n{octo_guide}"
    if connectors:
        out = f"{out}\n\n{render_connectors_blurb(connectors)}"
    if inject_memory and memory_dir:
        out = f"{out}\n\n{render_memory_blurb(memory_dir)}"
    if skills:
        out = f"{out}\n\n{render_skills_blurb(skills)}"
    if fork_note:
        out = f"{out}\n\n{fork_note}"
    return out
