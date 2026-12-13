"""Skills — an account's library, its versions, and who has them (skills.md §4).

The files of a version live in the account's runtime (`server/skills.py`);
these rows say which skills and versions exist, which Agents have which, and
what an Agent proposed for its person to decide.
"""

from __future__ import annotations

import json
from typing import Any

from .base import DatabaseBase

_SKILL_COLS = (
    "id, user_id, name, description, origin, origin_detail, version, archived, created_at, updated_at"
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
    # ------------------------------------------------------------- the library

    async def list_skills(self, user_id: str | None, *, archived: bool | None = False) -> list[dict[str, Any]]:
        await self._ensure_connected()
        sql = f"SELECT {_SKILL_COLS} FROM skills WHERE user_id IS ?"
        params: list[Any] = [user_id]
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

    async def get_skill_by_name(self, name: str, user_id: str | None) -> dict[str, Any] | None:
        """A live skill by its name: one per account."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT {_SKILL_COLS} FROM skills WHERE name = ? AND user_id IS ? AND archived = 0",
            (name, user_id),
        )
        row = await cursor.fetchone()
        return _skill(row) if row else None

    async def create_skill(
        self,
        *,
        skill_id: str,
        user_id: str | None,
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
            f"INSERT INTO skills ({_SKILL_COLS}) VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?)",
            (skill_id, user_id, name, description, origin, origin_detail, now, now),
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

    # ------------------------------------------------------------- who has them

    async def agent_skill_rows(self, agent_id: str) -> list[dict[str, Any]]:
        """The skills given to an Agent, live or archived, with whether each is on."""
        await self._ensure_connected()
        cols = ", ".join(f"s.{c.strip()}" for c in _SKILL_COLS.split(","))
        cursor = await self.conn.execute(
            f"SELECT {cols}, a.enabled FROM agent_skills a JOIN skills s ON s.id = a.skill_id "
            "WHERE a.agent_id = ? ORDER BY s.name COLLATE NOCASE",
            (agent_id,),
        )
        return [{**_skill(r[:10]), "enabled": bool(r[10])} for r in await cursor.fetchall()]

    async def skill_agent_rows(self, skill_id: str) -> list[dict[str, Any]]:
        """The Agents a skill is given to, with whether it is on for each."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT a.id, a.name, s.enabled FROM agent_skills s JOIN agents a ON a.id = s.agent_id "
            "WHERE s.skill_id = ? ORDER BY a.name COLLATE NOCASE",
            (skill_id,),
        )
        return [{"id": r[0], "name": r[1], "enabled": bool(r[2])} for r in await cursor.fetchall()]

    async def set_agent_skill(self, agent_id: str, skill_id: str, *, given: bool, enabled: bool) -> None:
        await self._ensure_connected()
        if given:
            await self.conn.execute(
                "INSERT INTO agent_skills (agent_id, skill_id, enabled) VALUES (?, ?, ?) "
                "ON CONFLICT (agent_id, skill_id) DO UPDATE SET enabled = excluded.enabled",
                (agent_id, skill_id, int(enabled)),
            )
        else:
            await self.conn.execute(
                "DELETE FROM agent_skills WHERE agent_id = ? AND skill_id = ?", (agent_id, skill_id)
            )
        await self.conn.commit()

    # ------------------------------------------------------------- proposals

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

    async def list_skill_proposals(self, user_id: str | None, *, state: str = "open") -> list[dict[str, Any]]:
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id, user_id, skill_id, agent_id, session_id, name, files, state, created_at "
            "FROM skill_proposals WHERE user_id IS ? AND state = ? ORDER BY created_at",
            (user_id, state),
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
