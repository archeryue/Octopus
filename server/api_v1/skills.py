"""`/api/v1/skills` — an Agent's own skills, from its side (skills.md §6).

A skill belongs to one Agent (Archer, 2026-12-13). A session reads its own
Agent's skills; naming another Agent (`agent=`) reads that Agent's, as its
work, only through `Caller.may_read_agent`. A person names the Agent. Writing
needs the `skills` capability and reaches only the writing Agent's own skills:
`write` makes a new one, or a new version of one an Agent wrote; one its person
wrote or brought in is `propose`d, and its person decides. Each answer is what
the conversation draws as a card, read back from the `octox skills` call's own
output, with the way to undo it.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..deps import SessionMgr
from ..skills import SkillError, SkillManager, files_from_json
from .agents import readable_agent
from .caller import Caller, require

router = APIRouter(prefix="/skills", tags=["v1"])

AgentRef = Query(None, description="An agent's id or exact name; inside a session, its own by default")


class SkillFilesV1(BaseModel):
    """A skill's files: `{path: text}` or `{path: {"base64": …}}`."""

    files: dict[str, Any] = Field(min_length=1)


def _skills(session_manager: Any) -> SkillManager:
    """The manager its turns lay skills out from."""
    return session_manager.skill_library


async def _whose(caller: Caller, agent: str | None) -> str:
    """The Agent whose skills are read: the one named — as its work, so only one
    this caller may read — else a session's own."""
    if agent:
        return (await readable_agent(agent, caller))["id"]
    if caller.kind == "session" and caller.agent_id:
        return caller.agent_id
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name the agent whose skills (`--agent`).")


def _writer(caller: Caller) -> str:
    if caller.kind != "session" or not caller.agent_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "an agent writes its skills from its session; a person uses the Agent's config"
        )
    return caller.agent_id


@router.get("")
async def list_skills(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("skills:read")],
    agent: str | None = AgentRef,
) -> list[dict[str, Any]]:
    skills = _skills(session_manager)
    whose = await _whose(caller, agent)
    own = caller.kind == "session" and whose == caller.agent_id
    out = []
    for s in await skills.db.list_agent_skills(whose):
        row = {k: s[k] for k in ("id", "name", "description", "origin", "version", "updated_at")}
        row["on"] = s["enabled"]
        row["author"] = s["origin_detail"] if s["origin"] == "agent" else None
        row["you_may_change"] = own and skills.agent_may_change(s, whose)
        out.append(row)
    # The skills Octopus gives every Agent (platform-skills.md): listed as
    # built in, never the Agent's to change — writing one of its own by the
    # same name stands in for it.
    agent_row = await skills.db.get_agent(whose, caller.user_id)
    for b in await skills.builtins(whose, (agent_row or {}).get("user_id", caller.user_id)):
        if b["replaced_by"] is not None:
            continue
        out.append({
            "id": None,
            "name": b["name"],
            "description": b["description"],
            "origin": "built in",
            "version": None,
            "updated_at": None,
            "on": b["enabled"] and b["available"],
            "author": None,
            "you_may_change": False,
        })
    return out


@router.get("/{name}")
async def show_skill(
    name: str,
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("skills:read")],
    agent: str | None = AgentRef,
) -> dict[str, Any]:
    skills = _skills(session_manager)
    whose = await _whose(caller, agent)
    skill = await skills.db.get_agent_skill_by_name(whose, name)
    if skill is None:
        from .. import bundled_skills

        if bundled_skills.shipped(name) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No skill named {name}")
        agent_row = await skills.db.get_agent(whose, caller.user_id)
        mine = next(
            b for b in await skills.builtins(whose, (agent_row or {}).get("user_id", caller.user_id))
            if b["name"] == name
        )
        detail = await skills.builtin_detail(name)
        return {
            "id": None,
            "name": detail["name"],
            "description": detail["description"],
            "origin": "built in",
            "version": None,
            "enabled": mine["enabled"] and mine["available"],
            "skill_md": detail["skill_md"],
            "files": detail["files"],
        }
    try:
        detail = await skills.detail(skill["id"], caller.user_id, whose)
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e
    return {k: detail[k] for k in ("id", "name", "description", "origin", "version", "enabled", "skill_md", "files")}


@router.post("", status_code=status.HTTP_201_CREATED)
async def write_skill(
    req: SkillFilesV1, session_manager: SessionMgr, caller: Annotated[Caller, require("skills:write")]
) -> dict[str, Any]:
    agent_id = _writer(caller)
    skills = _skills(session_manager)
    try:
        files = files_from_json(req.files)
        done = await skills.agent_write(agent_id, caller.user_id, files)
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e
    name = done["skill"]["name"]
    if done["change"] == "new":
        note = f"Kept {name} as a new skill of yours; it is loaded from your next turn. The user sees it as a card and can undo it."
    elif done["change"] == "changed":
        note = f"{name} is now version {done['version']}; loaded from your next turn. The user sees the change as a card and can undo it."
    else:
        note = f"{name} was already exactly this; nothing changed."
    return {**done, "note": note}


@router.post("/proposals", status_code=status.HTTP_201_CREATED)
async def propose_skill(
    req: SkillFilesV1, session_manager: SessionMgr, caller: Annotated[Caller, require("skills:write")]
) -> dict[str, Any]:
    agent_id = _writer(caller)
    skills = _skills(session_manager)
    try:
        files = files_from_json(req.files)
        done = await skills.propose(agent_id, caller.session_id, caller.user_id, files)
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e
    return {
        **done,
        "note": f"Proposed {done['name']} to the user; they see it as a card and decide. It changes nothing until they accept.",
    }
