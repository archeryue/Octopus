"""`/api/agents/{agent_id}/skills` — an Agent's skills, in its person's hands
(docs/plans/skills.md §3).

A skill belongs to one Agent and is managed from that Agent's config (Archer,
2026-12-13): see them, read one, write, import through a review, turn one off,
change it, read its history and put a version back, archive and restore, and
decide what the Agent proposed. An Agent writes through `/api/v1/skills`
(`octox skills`), never here: these are the person's.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..auth import verify_token
from ..deps import CallerScope, ScopeUser, SessionMgr
from ..skills import SkillError, SkillManager, files_from_json

router = APIRouter(prefix="/api/agents/{agent_id}/skills", tags=["skills"])

MAX_ZIP_BYTES = 4 * 1024 * 1024


class SkillWrite(BaseModel):
    """A skill's files: `{path: text}` or `{path: {"base64": …}}`, SKILL.md
    among them."""

    files: dict[str, Any] = Field(min_length=1)


class SkillImport(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


class SkillSwitch(BaseModel):
    enabled: bool


class Decision(BaseModel):
    accept: bool


async def _agent(
    agent_id: str, caller: Any, session_manager: Any, user_id: str | None
) -> tuple[SkillManager, dict[str, Any]]:
    """The skills of this Agent, the session manager's own manager (the one its
    turns lay them out from). Its person's to manage — or an Agent acting for
    them: no other agent's bearer gets past `person_routes.guard` to here
    (octo-cli.md §8.11); an agent's own skills are `octox skills`."""
    del caller  # who it is was settled by the guard
    agent = await session_manager.db.get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    return session_manager.skill_library, agent


async def _do(work: Any) -> Any:
    try:
        return await work
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e


async def _sync(fn: Any, *args: Any) -> Any:
    return fn(*args)


@router.get("")
async def list_skills(
    agent_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """Everything the Agent's config shows: its skills, the archived ones, what
    it proposed, the skills Octopus gives every Agent (platform-skills.md) and
    the skills its engine has of its own, read only (§2.3)."""
    manager, agent = await _agent(agent_id, caller, session_manager, user_id)
    return {
        "skills": await manager.listing(agent_id),
        "builtin": await manager.builtins(agent_id, user_id),
        "archived": await manager.listing(agent_id, archived=True),
        "proposals": await manager.proposals(agent_id),
        "engine": await manager.engine_skills(agent, user_id),
    }


@router.post("", status_code=201)
async def create_skill(
    agent_id: str, req: SkillWrite, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    files = await _do(_sync(files_from_json, req.files))
    skill = await _do(manager.create(agent_id, user_id, files, origin="person"))
    return await _do(manager.detail(skill["id"], user_id, agent_id))


@router.post("/import")
async def import_preview(
    agent_id: str, req: SkillImport, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """What is at `url`, for its person to read before it is added (§2.4).
    Octopus's own network is reachable for an admin alone, as for a custom
    Connector's address."""
    from ..connectors.resolve import may_go_inside

    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    inside = await may_go_inside(manager.db, user_id)
    return await _do(manager.preview_url(agent_id, user_id, req.url, inside=inside))


@router.post("/import/upload")
async def import_upload(
    agent_id: str, session_manager: SessionMgr, caller: CallerScope, file: UploadFile = File(...),
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    data = await file.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        raise HTTPException(413, "a skill's zip is at most 4 MB")
    return await _do(_sync(manager.preview_zip, agent_id, user_id, data, file.filename or "upload.zip"))


@router.post("/import/{draft}", status_code=201)
async def import_add(
    agent_id: str, draft: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    skill = await _do(manager.add_draft(agent_id, user_id, draft))
    return await _do(manager.detail(skill["id"], user_id, agent_id))


@router.get("/builtin/{name}")
async def read_builtin(
    agent_id: str, name: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """A skill Octopus gives every Agent, to be read (platform-skills.md)."""
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.builtin_detail(name))


@router.patch("/builtin/{name}")
async def switch_builtin(
    agent_id: str, name: str, req: SkillSwitch, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    """On or off for this Agent: a built-in skill is on for every Agent until
    its person switches it off."""
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    await _do(manager.set_builtin(agent_id, name, req.enabled))
    return {"builtin": await manager.builtins(agent_id, user_id)}


@router.post("/builtin/{name}/copy", status_code=201)
async def copy_builtin(
    agent_id: str, name: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """The built-in skill as this Agent's own, to change: it stands in for the
    built-in one until it is archived."""
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    skill = await _do(manager.copy_builtin(agent_id, user_id, name))
    return await _do(manager.detail(skill["id"], user_id, agent_id))


@router.get("/proposals/{proposal_id}")
async def read_proposal(
    agent_id: str, proposal_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.proposal(proposal_id, user_id, agent_id))


@router.post("/proposals/{proposal_id}")
async def decide_proposal(
    agent_id: str, proposal_id: str, req: Decision, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.decide(proposal_id, user_id, req.accept, agent_id))


@router.get("/{skill_id}")
async def read_skill(
    agent_id: str, skill_id: str, session_manager: SessionMgr, caller: CallerScope, version: int | None = None,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.detail(skill_id, user_id, agent_id, version))


@router.put("/{skill_id}")
async def update_skill(
    agent_id: str, skill_id: str, req: SkillWrite, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    files = await _do(_sync(files_from_json, req.files))
    await _do(manager.update(skill_id, user_id, files, agent_id=agent_id))
    return await _do(manager.detail(skill_id, user_id, agent_id))


@router.patch("/{skill_id}")
async def switch_skill(
    agent_id: str, skill_id: str, req: SkillSwitch, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    """On or off for its Agent: off keeps it, and its engine is not given it."""
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.set_enabled(skill_id, user_id, agent_id, req.enabled))


@router.post("/{skill_id}/versions/{version}/restore")
async def restore_skill(
    agent_id: str, skill_id: str, version: int, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    await _do(manager.restore(skill_id, user_id, version, agent_id=agent_id))
    return await _do(manager.detail(skill_id, user_id, agent_id))


@router.post("/{skill_id}/archive")
async def archive_skill(
    agent_id: str, skill_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.archive(skill_id, user_id, agent_id))


@router.post("/{skill_id}/unarchive")
async def unarchive_skill(
    agent_id: str, skill_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager, _agent_row = await _agent(agent_id, caller, session_manager, user_id)
    return await _do(manager.unarchive(skill_id, user_id, agent_id))
