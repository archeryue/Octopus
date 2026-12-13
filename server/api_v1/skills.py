"""`/api/v1/skills` — an Agent's side of the skills library (skills.md §6).

Reads span the account: an Agent sees the library and which skills are its
own. Writing needs the `skills` capability: `write` makes a new skill, given to
the writing Agent alone, or a new version of one an Agent wrote that is given
to it; anything else is `propose`d, and its person decides. Each answer is what
the conversation draws as a card, read back from the `octox skills` call's own
output, with the way to undo it.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from ..deps import SessionMgr
from ..skills import SkillError, SkillManager, files_from_json
from .caller import Caller, require

router = APIRouter(prefix="/skills", tags=["v1"])


class SkillFilesV1(BaseModel):
    """A skill's files: `{path: text}` or `{path: {"base64": …}}`."""

    files: dict[str, Any] = Field(min_length=1)


def _library(session_manager: Any) -> SkillManager:
    """The library its turns lay skills out from."""
    return session_manager.skill_library


def _agent(caller: Caller) -> str:
    if caller.kind != "session" or not caller.agent_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "an agent writes skills from its session; a person uses the Skills page"
        )
    return caller.agent_id


@router.get("")
async def list_skills(session_manager: SessionMgr, caller: Annotated[Caller, require("skills:read")]) -> list[dict[str, Any]]:
    library = _library(session_manager)
    mine: dict[str, bool] = {}
    if caller.agent_id:
        mine = {s["id"]: s["enabled"] for s in await library.db.agent_skill_rows(caller.agent_id)}
    out = []
    for s in await library.db.list_skills(caller.user_id):
        if not _readable(caller, s, mine):
            continue
        row = {k: s[k] for k in ("id", "name", "description", "origin", "version", "updated_at")}
        row["author"] = s["origin_detail"] if s["origin"] == "agent" else None
        row["yours"] = s["id"] in mine
        row["on"] = mine.get(s["id"], False)
        row["you_may_change"] = bool(caller.agent_id) and library.agent_may_change(s, caller.agent_id, set(mine))
        out.append(row)
    return out


def _readable(caller: Caller, skill: dict[str, Any], mine: dict[str, bool]) -> bool:
    """A skill an Agent wrote is that Agent's work (ledger-and-agentboard.md
    §5): another Agent's session sees it only when it may read that Agent —
    or when it was given the skill, which it then carries anyway."""
    if skill["origin"] != "agent" or skill["id"] in mine:
        return True
    return caller.may_read_agent(skill["origin_detail"])


@router.get("/{name}")
async def show_skill(name: str, session_manager: SessionMgr, caller: Annotated[Caller, require("skills:read")]) -> dict[str, Any]:
    library = _library(session_manager)
    skill = await library.db.get_skill_by_name(name, caller.user_id)
    mine: dict[str, bool] = {}
    if caller.agent_id:
        mine = {s["id"]: s["enabled"] for s in await library.db.agent_skill_rows(caller.agent_id)}
    if skill is None or not _readable(caller, skill, mine):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No skill named {name}")
    try:
        detail = await library.detail(skill["id"], caller.user_id)
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e
    return {k: detail[k] for k in ("id", "name", "description", "origin", "version", "skill_md", "files")}


@router.post("", status_code=status.HTTP_201_CREATED)
async def write_skill(
    req: SkillFilesV1, session_manager: SessionMgr, caller: Annotated[Caller, require("skills:write")]
) -> dict[str, Any]:
    agent_id = _agent(caller)
    library = _library(session_manager)
    try:
        files = files_from_json(req.files)
        done = await library.agent_write(agent_id, caller.user_id, files)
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
    agent_id = _agent(caller)
    library = _library(session_manager)
    try:
        files = files_from_json(req.files)
        done = await library.propose(agent_id, caller.session_id, caller.user_id, files)
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e
    return {
        **done,
        "note": f"Proposed {done['name']} to the user; they see it as a card and decide. It changes nothing until they accept.",
    }
