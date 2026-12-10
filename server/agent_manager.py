"""AgentManager — stateless CRUD + business rules over the `agents` table.

Agents are the durable definition of an assistant (agent-refactor.md §5.1):
pure DB rows, no in-memory subprocess. This layer enforces name uniqueness,
`is_system` protection, and the delete/archive guards for the routes.
SessionManager reads agent rows directly through the Database at spawn time
(so editing an agent affects its open sessions on their next turn); it does
not go through this manager.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from . import agent_memory
from .database import Database


class AgentError(Exception):
    """Agent business-rule violation. Routes map this to a 400/409."""


class AgentManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def list_agents(
        self, *, include_archived: bool = False, user_id: str | None
    ) -> list[dict[str, Any]]:
        return await self.db.load_agents(
            include_archived=include_archived, user_id=user_id
        )

    async def get_agent(
        self, agent_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """One agent, scoped when a scope is given. `None` covers "belongs to
        someone else" as well as "does not exist", which a caller must not be
        able to tell apart."""
        return await self.db.get_agent(agent_id, user_id=user_id)

    async def get_default_agent(
        self, user_id: str | None
    ) -> dict[str, Any] | None:
        """This account's protected Default Agent (is_system=1)."""
        return await self.db.get_system_agent(user_id)

    async def create_agent(
        self,
        *,
        name: str,
        description: str = "",
        avatar: str | None = None,
        system_prompt: str = "",
        model: str | None = None,
        credential_id: str | None = None,
        user_id: str | None,
        backend: str = "claude-code",
        capabilities: list[str] | None = None,
        tool_allow: str = "",
        tool_deny: str = "",
        subagents: list[dict[str, Any]] | None = None,
        ledger_sees_others: bool = True,
        ledger_shared: bool = True,
        channels_may_read: bool = True,
    ) -> dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise AgentError("Agent name is required")
        if await self.db.get_agent_by_name(name, user_id=user_id) is not None:
            raise AgentError(f"An agent named {name!r} already exists")
        await self._check_credential(credential_id, backend, user_id)
        agent_id = uuid.uuid4().hex[:12]
        now = datetime.now(UTC).isoformat()
        await self.db.save_agent(
            agent_id=agent_id,
            name=name,
            created_at=now,
            updated_at=now,
            description=description,
            avatar=avatar,
            system_prompt=system_prompt,
            model=model,
            credential_id=credential_id,
            backend=backend,
            capabilities=capabilities,
            tool_allow=tool_allow,
            tool_deny=tool_deny,
            subagents=subagents,
            is_system=False,
            user_id=user_id,
            ledger_sees_others=ledger_sees_others,
            ledger_shared=ledger_shared,
            channels_may_read=channels_may_read,
        )
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        assert agent is not None
        # Provision the agent's canonical memory/ dir up front; also ensured
        # lazily per turn. Under the owner's root (multi-tenancy.md §6), so two
        # accounts' agents cannot read each other's memory.
        await agent_memory.ensure_agent_dirs(agent_id, user_id)
        return agent

    async def update_agent(
        self, agent_id: str, user_id: str | None, **fields: Any
    ) -> dict[str, Any]:
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if "name" in fields and fields["name"] is not None:
            new_name = fields["name"].strip()
            if not new_name:
                raise AgentError("Agent name cannot be empty")
            clash = await self.db.get_agent_by_name(
                new_name, user_id=agent.get("user_id")
            )
            if clash is not None and clash["id"] != agent_id:
                raise AgentError(f"An agent named {new_name!r} already exists")
            fields["name"] = new_name
        if "credential_id" in fields or "backend" in fields:
            await self._check_credential(
                fields.get("credential_id", agent.get("credential_id")),
                fields.get("backend") or agent.get("backend") or "claude-code",
                agent.get("user_id"),
            )
        await self.db.update_agent(agent_id, **fields)
        updated = await self.db.get_agent(agent_id, user_id=user_id)
        assert updated is not None
        return updated

    async def _check_credential(
        self, credential_id: str | None, backend: str, user_id: str | None
    ) -> None:
        """An agent may only be bound to its owner's credential, of its own
        backend (multi-tenancy-gaps.md H2/S5). Another account's id is "not
        found", like an id that does not exist — refused at write rather than
        stored to fail, or worse to work, at the next turn."""
        if not credential_id:
            return
        row = await self.db.get_credential(credential_id, user_id)
        if row is None:
            raise AgentError("Credential not found")
        if row["backend"] != backend:
            raise AgentError(
                f"Credential backend {row['backend']!r} does not match agent "
                f"backend {backend!r}"
            )

    async def archive_agent(
        self, agent_id: str, user_id: str | None
    ) -> dict[str, Any]:
        """Archive one of this account's agents and return it. Resolved through
        the owner *before* anything changes (multi-tenancy-gaps.md X2): it
        used to archive first and look up after, so another account's agent
        was archived and the caller was told 404."""
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["is_system"]:
            raise AgentError("The Default Agent cannot be archived")
        await self.db.archive_agent(agent_id)
        archived = await self.db.get_agent(agent_id, user_id=user_id)
        assert archived is not None
        return archived

    async def unarchive_agent(
        self, agent_id: str, user_id: str | None
    ) -> dict[str, Any]:
        """Bring an archived agent back. Refuses if a live agent has taken the
        name in the meantime — the unique index only covers live rows, so two
        live agents could otherwise share one."""
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if not agent["archived"]:
            return agent
        clash = await self.db.get_agent_by_name(
            agent["name"], user_id=agent.get("user_id")
        )
        if clash is not None and clash["id"] != agent_id:
            raise AgentError(
                f"An agent named {agent['name']!r} already exists — rename it "
                f"before restoring this one"
            )
        await self.db.unarchive_agent(agent_id)
        # Restoring is choosing to use it again: it comes back to the sidebar
        # (where it was, if it was pinned when it left).
        await self.db.set_agent_pinned(agent_id, True)
        await agent_memory.ensure_agent_dirs(agent_id, agent.get("user_id"))
        restored = await self.db.get_agent(agent_id, user_id=user_id)
        assert restored is not None
        return restored

    async def set_pinned(
        self, agent_id: str, pinned: bool, user_id: str | None
    ) -> dict[str, Any]:
        """Pin an agent to the sidebar or unpin it (sidebar-pins.md).

        Only where it is *shown* changes: an unpinned agent is still listed
        on the Agents page, still reachable by delegation, and its schedules
        still fire. The Default Agent stays pinned — it is where a fresh
        session goes when nothing else is chosen, so it can't go missing.
        """
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["archived"]:
            raise AgentError("Restore the agent before pinning it")
        if agent["is_system"] and not pinned:
            raise AgentError("The Default Agent is always pinned")
        await self.db.set_agent_pinned(agent_id, pinned)
        updated = await self.db.get_agent(agent_id, user_id=user_id)
        assert updated is not None
        return updated

    async def reorder_pins(
        self, ordered_ids: list[str], user_id: str | None
    ) -> list[dict[str, Any]]:
        """Set the sidebar order of the pinned agents; returns every live
        agent. Every id must name a pinned, live agent of this account's,
        once — an id from another account is "not a pinned agent" rather than
        a row this reorders."""
        if len(set(ordered_ids)) != len(ordered_ids):
            raise AgentError("An agent appears twice in the order")
        pinned = {
            a["id"]
            for a in await self.db.load_agents(user_id=user_id)
            if a["pinned"]
        }
        stray = [i for i in ordered_ids if i not in pinned]
        if stray:
            raise AgentError(f"Not a pinned agent: {', '.join(stray)}")
        await self.db.reorder_agent_pins(ordered_ids)
        return await self.db.load_agents(user_id=user_id)

    async def delete_agent(
        self, agent_id: str, user_id: str | None
    ) -> dict[str, Any]:
        """Delete one of this account's session-less agents and return the row
        it was. Scoped like `archive_agent`, for the same reason (X2)."""
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["is_system"]:
            raise AgentError("The Default Agent cannot be deleted")
        if await self.db.count_sessions_for_agent(agent_id) > 0:
            raise AgentError(
                "Agent still has sessions; archive it instead of deleting"
            )
        owner_id = agent.get("user_id")
        await self.db.delete_agent(agent_id)
        # Hard delete also removes the agent's memory dir. Archiving keeps it,
        # mirroring archived-session history.
        await agent_memory.remove_agent_dir(agent_id, owner_id)
        return agent
