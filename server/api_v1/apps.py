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

  - `POST /apps`: a new app (octo-cli.md §8.10, the `create_apps` capability)
    — from a directory the agent already wrote (`from`), or built from a brief
    as the Applications page builds one (`brief`).

`{app}` is an app's id or its name, case-insensitively.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, model_validator

from ..app_manifest import InvalidTarget, normalize_target, read_manifest
from ..app_tools import AppToolError, OfferedTool, app_tool_manager
from ..applications import ApplicationError, app_files
from ..deps import SessionMgr
from ..models import (
    ApplicationRead,
    AppLink,
    AppSummary,
    AppToolCallResult,
    AppToolSummary,
)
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
        note="The user now sees this as a card; clicking it opens the app in the side panel.",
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


class AppCreateV1(BaseModel):
    """`octox apps create`: a name, what it is for, and where it comes from —
    a directory in the session's working directory, or a brief to build from."""

    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=500)
    icon: str | None = Field(None, max_length=16)
    source: str | None = Field(None, alias="from", max_length=1000)
    brief: str | None = Field(None, max_length=20_000)
    session: str | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _one_way(self) -> AppCreateV1:
        if (self.source is None) == (self.brief is None):
            raise ValueError("Give one of `from` (a directory you wrote) or `brief` (what to build).")
        return self


class AppCreated(BaseModel):
    application: ApplicationRead
    link: dict[str, str]
    backend: bool
    note: str


@router.post("", response_model=AppCreated, status_code=status.HTTP_201_CREATED)
async def create_app(
    req: AppCreateV1,
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("applications:write")],
) -> AppCreated:
    """A new application of the caller's account, made by the session's own
    agent — whose app it is, and who changes it later in its build session."""
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    session = session_manager.get_session(session_id, caller.user_id)
    if session is None or not session.agent_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    manager = applications_router._get_manager()
    try:
        if req.source is not None:
            row = await manager.register_from(
                name=req.name, description=req.description, icon=req.icon, agent_id=session.agent_id,
                working_dir=session.working_dir, source=req.source, user_id=caller.user_id,
            )
        else:
            row = await manager.create_application(
                name=req.name, description=req.description, icon=req.icon, agent_id=session.agent_id,
                instructions=req.brief or "", user_id=caller.user_id,
            )
    except ApplicationError as e:
        raise HTTPException(e.status_code, str(e)) from None
    app = await applications_router._read(row)
    # "absent": no start.sh; anything else, a backend that runs when it is opened.
    has_backend = app.backend.state != "absent"
    if row["status"] == "building":
        note = (
            f"Building {row['name']} from the brief in its own build session; the user sees it as a card "
            "and can undo it. `octox apps list` says when it is ready."
        )
    elif row["status"] == "ready":
        note = (
            f"Made the application {row['name']} from {req.source}. The user sees it as a card, can open it "
            "and can undo it"
            + ("; its backend (start.sh) runs when it is opened." if has_backend else ".")
            + " Later changes go through its build session, not the directory you made it from."
        )
    else:
        note = f"Made {row['name']}, but it cannot be opened: {row.get('error') or 'no entry page'}."
    return AppCreated(
        application=app,
        link={"app": row["id"], "target": "", "title": row["name"]},
        backend=has_backend,
        note=note,
    )


class AppUpdateV1(BaseModel):
    """`octox apps update`: any of a new version of the code (`from`, a
    directory in the session's working directory), a name, a description and
    an emoji. `icon: null` clears the emoji, so the app's own icon file shows;
    leaving `icon` out leaves it as it is."""

    source: str | None = Field(None, alias="from", max_length=1000)
    name: str | None = Field(None, min_length=1, max_length=80)
    description: str | None = Field(None, min_length=1, max_length=500)
    icon: str | None = Field(None, max_length=16)
    session: str | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _something(self) -> AppUpdateV1:
        if not ({"source", "name", "description", "icon"} & self.model_fields_set):
            raise ValueError("Nothing to change: give `from`, `name`, `description` or `icon`.")
        if "icon" in self.model_fields_set and self.icon is not None and not self.icon.strip():
            raise ValueError("`icon` is an emoji, or null to clear it.")
        return self


class AppUpdated(BaseModel):
    application: ApplicationRead
    changed: list[str]
    #: What the app's data directory held before and after: an update never
    #: touches it, and the answer says so with numbers, not a promise.
    data: dict[str, int | str] | None = None
    note: str


async def _data_census(row: dict) -> dict[str, int | str] | None:
    """Files and bytes under an app's data directory, or None if it has none."""
    from ..applications import app_data_dir
    from ..runtime import get_runtime

    rt, tenant, root = get_runtime(), row.get("user_id"), app_data_dir(row)
    st = await rt.stat(tenant, root)
    if st is None or st.kind != "dir":
        return None
    files = size = 0
    stack = [root]
    while stack:
        here = stack.pop()
        for e in await rt.list_dir(tenant, here):
            if e.kind == "dir":
                stack.append(f"{here}/{e.name}")
            else:
                files += 1
                size += e.size
    return {"files": files, "bytes": size}


@router.patch("/{app}", response_model=AppUpdated)
async def update_app(
    req: AppUpdateV1,
    app: str,
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("applications:write")],
) -> AppUpdated:
    """Change one of the account's applications: its code (from a directory
    the session wrote), name, description or emoji. Only the app's own Agent
    may — whose app it is, as its build session's."""
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    session = session_manager.get_session(session_id, caller.user_id)
    if session is None or not session.agent_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    row = find_app(await _rows(caller), app)
    manager = applications_router._get_manager()
    changed: list[str] = []
    before = after = None
    try:
        if row.get("bundled"):
            raise ApplicationError(
                f"{row['name']} ships with Octopus and has no Agent of its own; `octox apps update` changes "
                "an application an Agent made.", status_code=409,
            )
        await manager.require_own_agent(row, session.agent_id)
        meta = {k: getattr(req, k) for k in ("name", "description", "icon") if k in req.model_fields_set}
        if req.source is not None:
            before = await _data_census(row)
            row = await manager.update_from(
                row["id"], agent_id=session.agent_id, working_dir=session.working_dir,
                source=req.source, user_id=caller.user_id,
            )
            after = await _data_census(row)
            changed.append("code")
        if meta:
            row = await manager.update_application(row["id"], caller.user_id, **meta)
            changed += list(meta)
    except ApplicationError as e:
        raise HTTPException(e.status_code, str(e)) from None
    read = await applications_router._read(row)
    parts = []
    if "code" in changed:
        if row["status"] == "ready":
            parts.append(
                f"Replaced {row['name']}'s code with {req.source}"
                + ("; its backend restarts on the next request." if read.backend.state != "absent" else ".")
            )
        else:
            parts.append(f"Replaced {row['name']}'s code, but it cannot be opened: {row.get('error') or 'no entry page'}.")
        if before is None:
            parts.append("It has no data directory.")
        elif before == after:
            parts.append(f"Its data ($APP_DATA_DIR) was not touched: {after['files']} files, {after['bytes']} bytes, as before.")
        else:
            parts.append(f"Its data directory changed during the update (before {before}, after {after}) — check it.")
    if "icon" in changed:
        parts.append(
            "Cleared its emoji: the app's own icon file shows now." if req.icon is None
            else f"Its emoji is now {req.icon}; it shows instead of the app's own icon file."
        )
    for k in ("name", "description"):
        if k in changed:
            parts.append(f"Its {k} is now {getattr(req, k)!r}.")
    data = None
    if after is not None:
        data = {"path": "$APP_DATA_DIR", "files_before": before["files"] if before else 0,
                "files_after": after["files"], "bytes_before": before["bytes"] if before else 0,
                "bytes_after": after["bytes"]}
    return AppUpdated(application=read, changed=changed, data=data, note=" ".join(parts))


# ------------------------------------------- working inside an app (§8.13)


class AppExecV1(BaseModel):
    """`octox apps exec`: a shell command, run in the app's code directory or,
    with `where: "data"`, its data directory (`$APP_DATA_DIR`)."""

    command: str = Field(min_length=1, max_length=20_000)
    where: Literal["code", "data"] = "code"
    timeout: float = Field(120.0, gt=0, le=600)


class AppExecuted(BaseModel):
    exit_code: int | None
    output: str
    truncated: bool
    timed_out: bool
    where: str
    cwd: str
    note: str


class AppBackendState(BaseModel):
    state: str | None
    error: str | None = None
    lines: list[str] = []
    source: str | None = None
    note: str


async def _workable(caller: Caller, app: str) -> dict:
    """The app, if this caller may work inside it: its person, an Agent acting
    for its person (`person:act`), or its own Agent while it may make or use
    apps — octo-cli.md §8.13. (`exec` and `restart` also declare `apps:write`,
    as every route that changes something declares a write scope.)"""
    row = find_app(await _rows(caller), app)
    try:
        if caller.kind == "session":
            acting = "person:act" in caller.scopes
            if not acting and not ({"applications:write", "apps:write"} & set(caller.scopes)):
                raise ApplicationError(
                    "Working inside an app takes making or using apps; this Agent may do neither.",
                    status_code=403,
                )
            await applications_router._get_manager().may_work_on(
                row, caller.agent_id or "", acts_for_person=acting
            )
        elif row.get("bundled"):
            raise ApplicationError(f"{row['name']} ships with Octopus and is read-only.", status_code=409)
    except ApplicationError as e:
        raise HTTPException(e.status_code, str(e)) from None
    return row


@router.post("/{app}/exec", response_model=AppExecuted)
async def exec_in_app(
    req: AppExecV1, app: str, caller: Annotated[Caller, require("apps:write")]
) -> AppExecuted:
    """Run a shell command inside an application's code or data directory, as
    an Agent once worked there directly: its own scripts, `git` in its data,
    reading what it wrote. Its own Agent's, or one acting for its person."""
    row = await _workable(caller, app)
    try:
        done = await applications_router._get_manager().exec_in(
            row, req.command, where=req.where, timeout=req.timeout
        )
    except ApplicationError as e:
        raise HTTPException(e.status_code, str(e)) from None
    if done["timed_out"]:
        note = f"Stopped after {req.timeout:.0f}s; its output so far is above."
    elif done["exit_code"] == 0:
        note = f"Ran in {row['name']}'s {req.where} directory."
    else:
        note = f"Exited {done['exit_code']} in {row['name']}'s {req.where} directory."
    if req.where == "code":
        note += " A change to its code shows on its next load; a backend's, after `octox apps restart`."
    return AppExecuted(**done, note=note)


@router.post("/{app}/restart", response_model=AppBackendState)
async def restart_app_backend(app: str, caller: Annotated[Caller, require("apps:write")]) -> AppBackendState:
    """Stop an application's backend and start it again on its current code."""
    row = await _workable(caller, app)
    try:
        state = await applications_router._get_manager().restart_backend(row)
    except ApplicationError as e:
        raise HTTPException(e.status_code, str(e)) from None
    ok = state.get("state") == "running"
    return AppBackendState(
        state=state.get("state"),
        error=state.get("error"),
        lines=list(state.get("log_tail") or [])[-20:],
        source="running backend",
        note=(
            f"{row['name']}'s backend restarted and is running."
            if ok
            else f"{row['name']}'s backend did not come up: {state.get('error') or state.get('state')}. "
            "Its log is above; `octox apps logs` has more."
        ),
    )


@router.get("/{app}/logs", response_model=AppBackendState)
async def app_backend_logs(
    app: str, caller: Annotated[Caller, require("apps:read")], lines: int = 200
) -> AppBackendState:
    """An application's backend output, newest last."""
    row = await _workable(caller, app)
    got = await applications_router._get_manager().backend_logs(row, lines)
    return AppBackendState(**got, note=f"{len(got['lines'])} lines of {row['name']}'s backend, from its {got['source']}.")
