"""`/api/skills` — the person's skills library (docs/plans/skills.md §3).

See, read, write, import through a review, give to Agents and turn off,
archive and restore, and the history of each skill. An Agent writes through
`/api/v1/skills` (`octox skills`), never here: these are the person's.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..auth import verify_token
from ..deps import CallerScope, ScopeUser, SessionMgr
from ..skills import SkillError, SkillManager, files_from_json

router = APIRouter(tags=["skills"])

MAX_ZIP_BYTES = 4 * 1024 * 1024


class SkillWrite(BaseModel):
    """A skill's files: `{path: text}` or `{path: {"base64": …}}`, SKILL.md
    among them."""

    files: dict[str, Any] = Field(min_length=1)


class SkillImport(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


class Given(BaseModel):
    given: bool = True
    enabled: bool = True


class Decision(BaseModel):
    accept: bool


def _skills(caller: Any, session_manager: Any) -> SkillManager:
    """The library, the session manager's own (the one its turns lay skills
    out from), for the person alone."""
    if caller is not None:
        raise HTTPException(403, "the skills library is the person's: an agent uses `octox skills`")
    return session_manager.skill_library


async def _do(work: Any) -> Any:
    try:
        return await work
    except SkillError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/api/skills")
async def list_skills(
    session_manager: SessionMgr, caller: CallerScope, archived: bool = False, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> list[dict[str, Any]]:
    return await _skills(caller, session_manager).listing(user_id, archived=archived)


@router.post("/api/skills", status_code=201)
async def create_skill(
    req: SkillWrite, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    files = await _do(_sync(files_from_json, req.files))
    skill = await _do(manager.create(user_id, files, origin="person"))
    return await _do(manager.detail(skill["id"], user_id))


@router.get("/api/skills/proposals")
async def list_proposals(
    session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> list[dict[str, Any]]:
    manager = _skills(caller, session_manager)
    out = []
    for p in await manager.db.list_skill_proposals(user_id):
        out.append({k: p[k] for k in ("id", "skill_id", "agent_id", "session_id", "name", "state", "created_at")})
    return out


@router.get("/api/skills/proposals/{proposal_id}")
async def read_proposal(
    proposal_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    return await _do(_skills(caller, session_manager).proposal(proposal_id, user_id))


@router.post("/api/skills/proposals/{proposal_id}")
async def decide_proposal(
    proposal_id: str, req: Decision, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    return await _do(_skills(caller, session_manager).decide(proposal_id, user_id, req.accept))


@router.post("/api/skills/import")
async def import_preview(
    req: SkillImport, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    """What is at `url`, for its person to read before it is added (§2.4).
    Octopus's own network is reachable for an admin alone, as for a custom
    Connector's address."""
    from ..connectors.resolve import may_go_inside

    manager = _skills(caller, session_manager)
    inside = await may_go_inside(manager.db, user_id)
    return await _do(manager.preview_url(user_id, req.url, inside=inside))


@router.post("/api/skills/import/upload")
async def import_upload(
    session_manager: SessionMgr, caller: CallerScope, file: UploadFile = File(...), user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    data = await file.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        raise HTTPException(413, "a skill's zip is at most 4 MB")
    return await _do(_sync(manager.preview_zip, user_id, data, file.filename or "upload.zip"))


@router.post("/api/skills/import/{draft}", status_code=201)
async def import_add(
    draft: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    skill = await _do(manager.add_draft(user_id, draft))
    return await _do(manager.detail(skill["id"], user_id))


@router.get("/api/skills/{skill_id}")
async def read_skill(
    skill_id: str, session_manager: SessionMgr, caller: CallerScope, version: int | None = None, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    return await _do(_skills(caller, session_manager).detail(skill_id, user_id, version))


@router.put("/api/skills/{skill_id}")
async def update_skill(
    skill_id: str, req: SkillWrite, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    files = await _do(_sync(files_from_json, req.files))
    await _do(manager.update(skill_id, user_id, files))
    return await _do(manager.detail(skill_id, user_id))


@router.post("/api/skills/{skill_id}/versions/{version}/restore")
async def restore_skill(
    skill_id: str, version: int, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    await _do(manager.restore(skill_id, user_id, version))
    return await _do(manager.detail(skill_id, user_id))


@router.post("/api/skills/{skill_id}/archive")
async def archive_skill(
    skill_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    return await _do(_skills(caller, session_manager).archive(skill_id, user_id))


@router.post("/api/skills/{skill_id}/unarchive")
async def unarchive_skill(
    skill_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None, _: str = Depends(verify_token)
) -> dict[str, Any]:
    return await _do(_skills(caller, session_manager).unarchive(skill_id, user_id))


@router.get("/api/agents/{agent_id}/skills")
async def agent_skills(
    agent_id: str, session_manager: SessionMgr, caller: CallerScope, user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """The skills given to an Agent from the library, and those its engine has
    of its own, read only (§2.3, §3)."""
    manager = _skills(caller, session_manager)
    agent = await session_manager.db.get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    return {
        "given": await manager.agent_skills(agent_id, user_id),
        "engine": await manager.engine_skills(agent, user_id),
    }


@router.put("/api/agents/{agent_id}/skills/{skill_id}")
async def give_skill(
    agent_id: str, skill_id: str, req: Given, session_manager: SessionMgr, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    manager = _skills(caller, session_manager)
    agent = await session_manager.db.get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    await _do(manager.give(agent, skill_id, user_id, given=req.given, enabled=req.enabled))
    return {
        "given": await manager.agent_skills(agent_id, user_id),
        "engine": await manager.engine_skills(agent, user_id),
    }


async def _sync(fn: Any, *args: Any) -> Any:
    return fn(*args)
