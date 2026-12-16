"""Skills — each one an Agent's own, and its versions (skills.md §4).

A skill belongs to one Agent and is managed in that Agent's config (Archer,
2026-12-13). The files of a version live in the account's runtime
(`server/skills.py`); these rows say which skills and versions an Agent has,
whether each is on, and what an Agent proposed for its person to decide.
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_SKILL_COLS = (
    "id, user_id, name, description, origin, origin_detail, version, archived, created_at, updated_at, "
    "agent_id, enabled"
)


def _skill(r: Any) -> dict[str, Any]:
    return {
        "id": r[0],
        "user_id": r[1],
        "name": r[2],
        "description": r[3],
        "origin": r[4],
        "origin_detail": r[5],
        "version": r[6],
        "archived": bool(r[7]),
        "created_at": r[8],
        "updated_at": r[9],
        "agent_id": r[10],
        "enabled": bool(r[11]),
    }


def _version(r: Any) -> dict[str, Any]:
    return {
        "skill_id": r[0],
        "version": r[1],
        "author": r[2],
        "files": json.loads(r[3]),
        "note": r[4],
        "created_at": r[5],
    }


def _proposal(r: Any) -> dict[str, Any]:
    return {
        "id": r[0],
        "user_id": r[1],
        "skill_id": r[2],
        "agent_id": r[3],
        "session_id": r[4],
        "name": r[5],
        "files": json.loads(r[6]),
        "state": r[7],
        "created_at": r[8],
    }


class SkillsMixin(DatabaseBase):
    # ------------------------------------------------------------- an Agent's skills

    async def list_agent_skills(self, agent_id: str, *, archived: bool | None = False) -> list[dict[str, Any]]:
        await self._ensure_connected()
        sql = f"SELECT {_SKILL_COLS} FROM skills WHERE agent_id = ?"
        params: list[Any] = [agent_id]
        if archived is not None:
            sql += " AND archived = ?"
            params.append(int(archived))
        cursor = await self.conn.execute(sql + " ORDER BY name COLLATE NOCASE", params)
        return [_skill(r) for r in await cursor.fetchall()]

    async def get_skill(self, skill_id: str, user_id: str | None) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_SKILL_COLS} FROM skills WHERE id = ? AND user_id IS ?", (skill_id, user_id)
        )
        row = await cursor.fetchone()
        return _skill(row) if row else None

    async def get_agent_skill_by_name(self, agent_id: str, name: str) -> dict[str, Any] | None:
        """A live skill of this Agent's by its name: one per Agent."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_SKILL_COLS} FROM skills WHERE agent_id = ? AND name = ? AND archived = 0",
            (agent_id, name),
        )
        row = await cursor.fetchone()
        return _skill(row) if row else None

    async def create_skill(
        self,
        *,
        skill_id: str,
        user_id: str | None,
        agent_id: str,
        name: str,
        description: str,
        origin: str,
        origin_detail: str | None,
        author: str,
        files: list[dict[str, Any]],
        note: str,
        now: str,
    ) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            f"INSERT INTO skills ({_SKILL_COLS}) VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, 1)",
            (skill_id, user_id, name, description, origin, origin_detail, now, now, agent_id),
        )
        await self.conn.execute(
            "INSERT INTO skill_versions (skill_id, version, author, files, note, created_at) "
            "VALUES (?, 1, ?, ?, ?, ?)",
            (skill_id, author, json.dumps(files), note, now),
        )
        await self.conn.commit()

    async def add_skill_version(
        self,
        skill_id: str,
        *,
        version: int,
        name: str,
        description: str,
        author: str,
        files: list[dict[str, Any]],
        note: str,
        now: str,
    ) -> None:
        """A new newest version: its row, and the skill's name, description and
        number moved on with it, in one commit."""
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO skill_versions (skill_id, version, author, files, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (skill_id, version, author, json.dumps(files), note, now),
        )
        await self.conn.execute(
            "UPDATE skills SET version = ?, name = ?, description = ?, updated_at = ? WHERE id = ?",
            (version, name, description, now, skill_id),
        )
        await self.conn.commit()

    async def list_skill_versions(self, skill_id: str) -> list[dict[str, Any]]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT skill_id, version, author, files, note, created_at FROM skill_versions "
            "WHERE skill_id = ? ORDER BY version DESC",
            (skill_id,),
        )
        return [_version(r) for r in await cursor.fetchall()]

    async def get_skill_version(self, skill_id: str, version: int) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT skill_id, version, author, files, note, created_at FROM skill_versions "
            "WHERE skill_id = ? AND version = ?",
            (skill_id, version),
        )
        row = await cursor.fetchone()
        return _version(row) if row else None

    async def set_skill_archived(self, skill_id: str, archived: bool, now: str) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE skills SET archived = ?, updated_at = ? WHERE id = ?", (int(archived), now, skill_id)
        )
        await self.conn.commit()

    async def set_skill_enabled(self, skill_id: str, enabled: bool, now: str) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE skills SET enabled = ?, updated_at = ? WHERE id = ?", (int(enabled), now, skill_id)
        )
        await self.conn.commit()

    # ------------------------------------------------------------- from the library build

    async def legacy_skill_holders(self) -> list[dict[str, Any]]:
        """Skills of the account-library build not yet any Agent's, with the
        Agents they were given to (none, one or several), oldest grant first."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {', '.join('s.' + c.strip() for c in _SKILL_COLS.split(','))}, a.agent_id, a.enabled "
            "FROM skills s LEFT JOIN agent_skills a ON a.skill_id = s.id "
            "LEFT JOIN agents g ON g.id = a.agent_id "
            "WHERE s.agent_id IS NULL ORDER BY s.id, g.created_at"
        )
        out: dict[str, dict[str, Any]] = {}
        for r in await cursor.fetchall():
            skill = out.setdefault(r[0], {**_skill(r[:12]), "holders": []})
            if r[12] is not None:
                skill["holders"].append({"agent_id": r[12], "enabled": bool(r[13])})
        return list(out.values())

    async def claim_skill(self, skill_id: str, agent_id: str, enabled: bool) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "UPDATE skills SET agent_id = ?, enabled = ? WHERE id = ?", (agent_id, int(enabled), skill_id)
        )
        await self.conn.commit()

    async def copy_skill_rows(self, skill_id: str, new_id: str, agent_id: str, enabled: bool) -> None:
        """A skill and every version row, under a new id for another Agent (its
        files are copied by the caller)."""
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO skills (id, user_id, name, description, origin, origin_detail, version, archived, "
            "created_at, updated_at, agent_id, enabled) "
            "SELECT ?, user_id, name, description, origin, origin_detail, version, archived, created_at, "
            "updated_at, ?, ? FROM skills WHERE id = ?",
            (new_id, agent_id, int(enabled), skill_id),
        )
        await self.conn.execute(
            "INSERT INTO skill_versions (skill_id, version, author, files, note, created_at) "
            "SELECT ?, version, author, files, note, created_at FROM skill_versions WHERE skill_id = ?",
            (new_id, skill_id),
        )
        await self.conn.commit()

    async def skills_migration_done(self) -> bool:
        await self._ensure_connected()
        return await self._stamped("migrate:skills_per_agent")

    async def engine_skills_adopted(self) -> bool:
        await self._ensure_connected()
        return await self._stamped("migrate:adopt_engine_skills")

    async def mark_engine_skills_adopted(self) -> None:
        await self._ensure_connected()
        await self._stamp("migrate:adopt_engine_skills")
        await self.conn.commit()

    async def mark_skills_migration_done(self) -> None:
        await self._ensure_connected()
        await self._stamp("migrate:skills_per_agent")
        await self.conn.commit()

    # ------------------------------------------------------------- proposals

    async def builtin_skills_off(self, agent_id: str) -> set[str]:
        """The built-in skills this Agent's person switched off for it."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT name FROM agent_builtin_skills_off WHERE agent_id = ?", (agent_id,)
        )
        return {row[0] for row in await cursor.fetchall()}

    async def set_builtin_skill_enabled(self, agent_id: str, name: str, enabled: bool) -> None:
        await self._ensure_connected()
        if enabled:
            await self.conn.execute(
                "DELETE FROM agent_builtin_skills_off WHERE agent_id = ? AND name = ?", (agent_id, name)
            )
        else:
            await self.conn.execute(
                "INSERT OR IGNORE INTO agent_builtin_skills_off (agent_id, name) VALUES (?, ?)", (agent_id, name)
            )
        await self.conn.commit()

    async def save_skill_proposal(self, proposal: dict[str, Any]) -> None:
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO skill_proposals (id, user_id, skill_id, agent_id, session_id, name, files, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)",
            (
                proposal["id"], proposal["user_id"], proposal["skill_id"], proposal["agent_id"],
                proposal["session_id"], proposal["name"], json.dumps(proposal["files"]), proposal["created_at"],
            ),
        )
        await self.conn.commit()

    async def list_skill_proposals(self, agent_id: str, *, state: str = "open") -> list[dict[str, Any]]:
        """What an Agent proposed for its own skills, for its person to decide."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id, user_id, skill_id, agent_id, session_id, name, files, state, created_at "
            "FROM skill_proposals WHERE agent_id = ? AND state = ? ORDER BY created_at",
            (agent_id, state),
        )
        return [_proposal(r) for r in await cursor.fetchall()]

    async def get_skill_proposal(self, proposal_id: str, user_id: str | None) -> dict[str, Any] | None:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id, user_id, skill_id, agent_id, session_id, name, files, state, created_at "
            "FROM skill_proposals WHERE id = ? AND user_id IS ?",
            (proposal_id, user_id),
        )
        row = await cursor.fetchone()
        return _proposal(row) if row else None

    async def set_skill_proposal_state(self, proposal_id: str, state: str) -> None:
        await self._ensure_connected()
        await self.conn.execute("UPDATE skill_proposals SET state = ? WHERE id = ?", (state, proposal_id))
        await self.conn.commit()
