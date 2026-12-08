"""`/api/v1/apps` — the account's Applications, from inside a conversation
(octo-cli.md §8; apps-in-the-conversation.md §9; app-tools-and-cards.md §4–5).

  - `GET /apps`: each live app, the pages its `octopus.json` declares and the
    tools its backend runs;
  - `GET /apps/{app}/tools`: one app's tools with their input schemas;
  - `POST /apps/{app}/open`: a validated link, which the conversation draws as a
    card from the `octox apps open` call's own output;
  - `POST /apps/{app}/tools/{tool}`: run a tool for the calling session;
    `{text, card}`, the card drawn from the call's output and moved on later by
    the app's backend.

`{app}` is an app's id or its name, case-insensitively. An agent finds and
points at apps; building one is the Applications page's job.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, status

from ..app_manifest import InvalidTarget, normalize_target, read_manifest
from ..app_tools import AppToolError, OfferedTool, app_tool_manager
from ..applications import app_files
from ..deps import SessionMgr
from ..models import AppLink, AppSummary, AppToolCallResult, AppToolSummary
from ..routers import applications as applications_router
from .caller import Caller, own_session_only, require, session_for
from .models import AppCall, AppOpen, AppOpened

router = APIRouter(prefix="/apps", tags=["v1"])


async def _rows(caller: Caller) -> list[dict]:
    return await applications_router._get_manager().list_applications(user_id=caller.user_id)


def find_app(rows: list[dict], ref: str) -> dict:
    """An app by id, else by name (case-insensitive — names are unique among
    live apps that way, which create and rename enforce). The model usually
    knows the name the user said; an id from `list` is exact."""
    ref = ref.strip()
    by_id = next((r for r in rows if r["id"] == ref), None)
    if by_id is not None:
        return by_id
    by_name = next((r for r in rows if r["name"].strip().lower() == ref.lower()), None)
    if by_name is not None:
        return by_name
    names = ", ".join(repr(r["name"]) for r in rows) or "none"
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"No app {ref!r}. The apps there are: {names}")


@router.get("", response_model=list[AppSummary])
async def list_apps(caller: Annotated[Caller, require("apps:read")]):
    rows = await _rows(caller)
    offered = await app_tool_manager.offered(rows)
    out: list[AppSummary] = []
    for r in rows:
        files = app_files(r)
        manifest = await read_manifest(files.tenant, files.root, files=files.source)
        out.append(
            AppSummary(
                id=r["id"],
                name=r["name"],
                description=r.get("description") or "",
                status=r["status"],
                links=manifest.links,
                tools=app_tool_manager.summaries(offered, r["id"]),
            )
        )
    return out


@router.get("/{app}/tools", response_model=list[AppToolSummary])
async def list_app_tools(caller: Annotated[Caller, require("apps:read")], app: str):
    rows = await _rows(caller)
    row = find_app(rows, app)
    return app_tool_manager.summaries(await app_tool_manager.offered(rows), row["id"])


@router.post("/{app}/open", response_model=AppOpened)
async def open_app(
    caller: Annotated[Caller, require("apps:write")], app: str, req: AppOpen | None = None
):
    """A link into one of the account's apps, validated. Opening it is the
    person's click; nothing here moves their screen."""
    req = req or AppOpen()
    row = find_app(await _rows(caller), app)
    try:
        target = normalize_target(req.target)
    except InvalidTarget as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    title = (req.title or "").strip()
    link = AppLink(
        app=row["id"], target=target, title=title or row["name"], subtitle=row["name"] if title else None
    )
    return AppOpened(
        link=link.model_dump(mode="json"),
        note="The user now sees this as a card; clicking it opens the app beside the chat.",
    )


@router.post("/{app}/tools/{tool}", response_model=AppToolCallResult)
async def call_app_tool(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("apps:write")],
    app: str,
    tool: str,
    req: AppCall,
):
    """Run one of an app's tools on its backend, for a session: the card it
    draws belongs to that conversation. `tool` is the app's own name for it,
    or the qualified `<app>__<tool>` `octox apps tools` shows."""
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    if session_manager.get_session(session_id, caller.user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    rows = await _rows(caller)
    # Qualified names are made unique across the account's apps, so they are
    # worked out over all of them, as `list` does. `app` is the app's id, its
    # name, or its key (the `<app>` in a qualified `<app>__<tool>`); `tool` is
    # the app's own name for the tool or the qualified one.
    offered = await app_tool_manager.offered(rows)
    ref = app.strip().lower()

    def is_app(t: OfferedTool) -> bool:
        return (
            t.app["id"] == app.strip()
            or t.app["name"].strip().lower() == ref
            or t.qualified.startswith(f"{ref}__")
        )

    match = next(
        (t for t in offered if is_app(t) and tool in (t.spec.name, t.qualified)), None
    )
    if match is None:
        mine = [t for t in offered if is_app(t)]
        if not mine:
            find_app(rows, app)  # 404s naming the apps there are, if no such app
        names = ", ".join(t.spec.name for t in mine) or "none"
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"No tool {tool!r} in app {app!r}. Its tools are: {names}",
        )
    try:
        return await app_tool_manager.call(
            match, req.arguments, session_id=session_id, user_id=caller.user_id
        )
    except AppToolError as e:
        raise HTTPException(e.status_code, str(e)) from None
