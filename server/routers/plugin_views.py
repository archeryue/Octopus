"""The person's browser and a Plugin's page (mcp-apps-host.md §6).

Every request a page makes of Octopus comes here, sent on by the browser that
shows it; none comes from the page itself, which runs on another origin with
nothing of Octopus's in reach. The session is the person's, checked each time.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import verify_token
from ..deps import CallerScope, ScopeUser, SessionMgr
from ..plugin_views import PluginViews, ViewError, get_views
from ..public_url import request_origin

router = APIRouter(tags=["plugins"])


class ToolCall(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = {}


class ResourceRead(BaseModel):
    uri: str = Field(min_length=1, max_length=2000)


class Said(BaseModel):
    height: int | None = None
    model_context: dict[str, Any] | None = None


class PageMessage(BaseModel):
    content: list[dict[str, Any]]


class Trust(BaseModel):
    pages: bool = False
    send: bool = False


def _views(caller: Any) -> PluginViews:
    if caller is not None:
        raise HTTPException(403, "a page is the person's, not an agent's")
    views = get_views()
    if views is None:
        raise HTTPException(503, "pages are not initialized")
    return views


async def _do(work: Any) -> Any:
    try:
        return await work
    except ViewError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/api/sessions/{session_id}/views")
async def list_views(
    session_manager: SessionMgr, session_id: str, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> list[dict[str, Any]]:
    """The session's pages, placed by the browser under the calls they came
    with (lib/pluginViews.ts)."""
    views = _views(caller)
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(404, "Session not found")
    return await views.views(session_id)


@router.get("/api/views/{view_id}")
async def open_view(
    request: Request, view_id: str, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    # The origin this browser is on: the only one its frame will let show it.
    return await _do(_views(caller).open(view_id, user_id, request_origin(request)))


@router.post("/api/views/{view_id}/tools")
async def call_tool(
    view_id: str, req: ToolCall, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    return await _do(_views(caller).call(view_id, user_id, req.name, req.arguments))


@router.post("/api/views/{view_id}/resources")
async def read_resource(
    view_id: str, req: ResourceRead, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> dict[str, Any]:
    return await _do(_views(caller).read(view_id, user_id, req.uri))


@router.put("/api/views/{view_id}", status_code=204)
async def page_said(
    view_id: str, req: Said, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> None:
    views = _views(caller)
    if req.height is not None:
        await _do(views.set_height(view_id, user_id, req.height))
    if req.model_context is not None:
        await _do(views.set_context(view_id, user_id, req.model_context))


@router.post("/api/views/{view_id}/message", status_code=202)
async def page_message(
    view_id: str, req: PageMessage, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> None:
    await _do(_views(caller).message(view_id, user_id, req.content))


@router.put("/api/connectors/{installation_id}/mcp/trust", response_model=Trust)
async def set_trust(
    installation_id: str, req: Trust, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> Trust:
    from ..connector_manager import ConnectorError

    try:
        return Trust(**await _views(caller).trust(installation_id, user_id, req.model_dump()))
    except ConnectorError as e:
        raise HTTPException(404, str(e)) from e


@router.put("/api/views/{view_id}/trust", response_model=Trust)
async def set_view_trust(
    view_id: str, req: Trust, caller: CallerScope,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
) -> Trust:
    """What the pages of this view's provider may do unasked, set from one of
    its pages: the browser does not know or ask whose they are."""
    return Trust(**await _do(_views(caller).set_trust(view_id, user_id, req.model_dump())))
