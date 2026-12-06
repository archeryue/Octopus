"""REST + static-file routes for applications (docs/plans/applications.md §3/§5).

Two routers live here:

  * ``router`` — ``/api/applications``: the CRUD the sidebar and the create
    pane talk to. Bearer auth like every other API route.
  * ``static_router`` — ``/apps/{app_id}/{path}``: the application itself,
    streamed out of its directory. This one can't use plain bearer auth: an
    ``<iframe>`` sends no ``Authorization`` header, and neither do the app's
    own ``<script src>`` / ``fetch`` sub-requests. It accepts the bearer
    header, a ``?token=`` query param, or the ``octopus_app_token`` cookie the
    SPA sets (same-origin, ``path=/apps``) right before mounting the frame.
"""

from __future__ import annotations

import json
import mimetypes
from collections.abc import AsyncIterator
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from .. import deps
from ..app_agent import AppAgentError, app_agent_manager
from ..app_backends import ABSENT, RUNNING, backend_supervisor
from ..app_manifest import InvalidTarget, normalize_target, read_manifest
from ..app_tools import AppToolError, app_tool_manager
from ..applications import (
    ApplicationError,
    ApplicationManager,
    app_files,
    is_app_scope_token,
    resolve_within,
)
from ..auth import verify_token
from ..connector_actions import ActionRefused, get_actions
from ..deps import CallerScope, ScopeUser, SessionMgr
from ..models import (
    AppAgentInfo,
    AppAgentReply,
    AppAgentTurnRequest,
    AppCardRecord,
    AppCardUpdate,
    AppConnectorInfo,
    AppConnectorsResponse,
    AppConversation,
    AppConversationDetail,
    ApplicationBackend,
    ApplicationBuildRequest,
    ApplicationCreate,
    ApplicationFork,
    ApplicationRead,
    ApplicationUpdate,
    AppLink,
    AppManifest,
    AppOpenRequest,
    AppSummary,
    AppToolCallRequest,
    AppToolCallResult,
    ConnectorActionRequest,
    ConnectorActionResponse,
    ConnectorActionSpec,
    PinOrderRequest,
    SetAppConnectorsRequest,
)
from ..sessions import SessionManager
from .responses import runtime_file_response

router = APIRouter(prefix="/api/applications", tags=["applications"])
static_router = APIRouter(tags=["applications"])
session_router = APIRouter(prefix="/api/sessions", tags=["applications"])

# The cookie the SPA sets before mounting an application's iframe. Scoped to
# /apps so it never rides along with API or SPA requests.
APP_TOKEN_COOKIE = "octopus_app_token"

# Injected at startup (mirrors the agents/connectors routers).
_manager: ApplicationManager | None = None


def set_manager(mgr: ApplicationManager) -> None:
    global _manager
    _manager = mgr


def _get_manager() -> ApplicationManager:
    if _manager is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "applications not available"
        )
    return _manager


async def _read(row: dict) -> ApplicationRead:
    """One application row as the API shape, with its live backend state.

    The backend isn't a column — it's a running process the supervisor knows
    about — so every response has to merge it in. A helper rather than five
    copies of the same merge, because the one that gets forgotten is the one
    the UI reads.
    """
    if row.get("bundled"):
        # A bundled app is static by definition: it has no directory of the
        # account's to run a `start.sh` from (apps-in-the-conversation.md §7).
        return ApplicationRead(**row, backend=ApplicationBackend())
    return ApplicationRead(
        **row,
        backend=ApplicationBackend(
            **await backend_supervisor.describe(row["id"], row["app_dir"], row.get("user_id"))
        ),
    )


def _http_error(e: ApplicationError) -> HTTPException:
    return HTTPException(e.status_code, e.message)


# --------------------------------------------------------------------- API


@router.get("", response_model=list[ApplicationRead])
async def list_applications(
    archived: bool = False,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Live applications by default; `?archived=true` returns only the
    archived ones (the Applications page's Archived section)."""
    rows = await _get_manager().list_applications(
        only_archived=archived, user_id=user_id
    )
    return [await _read(a) for a in rows]


@router.post("", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
async def create_application(
    req: ApplicationCreate,
    session_manager: SessionMgr,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    # The owner comes from the agent, so the agent has to be the caller's — the
    # same rule a session follows, and for the same reason.
    if await session_manager.db.get_agent(req.agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    try:
        app_row = await _get_manager().create_application(
            **req.model_dump(), user_id=user_id
        )
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(app_row)


@router.put("/pin-order", response_model=list[ApplicationRead])
async def reorder_application_pins(
    req: PinOrderRequest, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """The sidebar order of the pinned applications (sidebar-pins.md).
    Returns every live application, so the caller replaces its list."""
    try:
        rows = await _get_manager().reorder_pins(req.ids, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    return [await _read(a) for a in rows]


@router.get("/{app_id}", response_model=ApplicationRead)
async def get_application(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    try:
        return await _read(await _get_manager().get_application(app_id, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.patch("/{app_id}", response_model=ApplicationRead)
async def update_application(
    app_id: str,
    req: ApplicationUpdate,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    # exclude_unset so omitting a field leaves it untouched while explicitly
    # passing null clears a nullable one (icon).
    try:
        row = await _get_manager().update_application(
            app_id, user_id, **req.model_dump(exclude_unset=True)
        )
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(row)


@router.post("/{app_id}/build", response_model=ApplicationRead)
async def build_application(
    app_id: str,
    req: ApplicationBuildRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Run another build turn in the application's build session."""
    try:
        row = await _get_manager().request_build(app_id, req.prompt, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(row)


@router.post(
    "/{app_id}/fork", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED
)
async def fork_application(
    app_id: str,
    req: ApplicationFork,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Copy an application that ships with Octopus into an ordinary one this
    account owns and can change (apps-in-the-conversation.md §7)."""
    try:
        row = await _get_manager().fork(
            app_id, name=req.name, agent_id=req.agent_id, user_id=user_id
        )
    except ApplicationError as e:
        raise _http_error(e)
    return await _read(row)


@router.post("/{app_id}/archive", response_model=ApplicationRead)
async def archive_application(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    try:
        return await _read(await _get_manager().set_archived(app_id, True, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/unarchive", response_model=ApplicationRead)
async def unarchive_application(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    try:
        return await _read(await _get_manager().set_archived(app_id, False, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/pin", response_model=ApplicationRead)
async def pin_application(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Put the application in the sidebar, at the bottom of the pinned ones."""
    try:
        return await _read(await _get_manager().set_pinned(app_id, True, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.post("/{app_id}/unpin", response_model=ApplicationRead)
async def unpin_application(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Take the application out of the sidebar. It keeps serving."""
    try:
        return await _read(await _get_manager().set_pinned(app_id, False, user_id))
    except ApplicationError as e:
        raise _http_error(e)


@router.delete("/{app_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_application(
    app_id: str,
    keep_files: bool = False,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    try:
        await _get_manager().delete_application(
            app_id, keep_files=keep_files, user_id=user_id
        )
    except ApplicationError as e:
        raise _http_error(e)


# ------------------------------------------------------------- connectors
#
# Which of its owner's connector installations an application may run actions
# of (endlexapi-connector.md §6). Enabling is the owner's, like an agent's.


@router.get("/{app_id}/connectors", response_model=AppConnectorsResponse)
async def list_application_connectors(
    session_manager: SessionMgr,
    app_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    try:
        row = await _get_manager().get_application(app_id, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    return AppConnectorsResponse(
        installation_ids=await session_manager.db.get_app_connector_ids(row["id"])
    )


@router.put("/{app_id}/connectors", response_model=AppConnectorsResponse)
async def set_application_connectors(
    session_manager: SessionMgr,
    app_id: str,
    req: SetAppConnectorsRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Replace the app's enabled installations. Each must be the app owner's
    and of a kind with actions — the only way an app uses a connector. The
    user's to do: an agent's tool call cannot grant an app a connector."""
    if caller is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "enabling a connector is the user's to do")
    db = session_manager.db
    try:
        row = await _get_manager().get_application(app_id, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    from ..connectors.custom import resolve_connector

    ids = sorted(set(req.installation_ids))
    for iid in ids:
        inst = await db.get_connector_installation(iid, row.get("user_id"))
        if inst is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"connector installation not found: {iid}")
        connector = await resolve_connector(db, inst["kind"])
        if connector is None or not connector.actions:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"{inst['label']} has no actions an application can run",
            )
    await db.set_app_connector_ids(row["id"], ids)
    return AppConnectorsResponse(installation_ids=ids)


@router.get("/{app_id}/manifest", response_model=AppManifest)
async def application_manifest(
    app_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """The app's `octopus.json` as read (apps-in-the-conversation.md §4.2) —
    the side panel asks it how to move an open app to a new page."""
    try:
        row = await _get_manager().get_application(app_id, user_id)
    except ApplicationError as e:
        raise _http_error(e)
    files = app_files(row)
    return await read_manifest(files.tenant, files.root, files=files.source)


# ------------------------------------------------- an agent's view (§9)
#
# Session-scoped, like an agent's own schedules: the caller is the MCP shim
# inside a turn, and the session is the one thing it is trusted with — the
# account whose apps it sees is the session's, never a parameter.


def _session_or_404(session_manager: SessionManager, session_id: str, user_id: str | None) -> None:
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found")


def _find_app(rows: list[dict], ref: str) -> dict:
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
    raise HTTPException(
        status.HTTP_404_NOT_FOUND, f"No app {ref!r}. The apps there are: {names}"
    )


@session_router.get("/{session_id}/apps", response_model=list[AppSummary])
async def list_session_apps(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """The account's live applications, each with the pages its manifest
    declares and the tools its backend runs — what `mcp__apps__list` shows
    the model, and what the namespace offers as `mcp__apps__<app>__<tool>`."""
    _session_or_404(session_manager, session_id, user_id)
    rows = await _get_manager().list_applications(user_id=user_id)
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


@session_router.post(
    "/{session_id}/apps/{app_ref}/tools/{tool}", response_model=AppToolCallResult
)
async def call_session_app_tool(
    session_manager: SessionMgr,
    session_id: str,
    app_ref: str,
    tool: str,
    req: AppToolCallRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Run one of an app's tools on its backend (app-tools-and-cards.md §5):
    text for the model, and the card the app drew, if it drew one. `app_ref`
    is the app's id, its name, or the `<app>` part of a qualified tool name;
    `tool` is the bare name or the qualified one."""
    _session_or_404(session_manager, session_id, user_id)
    rows = await _get_manager().list_applications(user_id=user_id)
    offered = await app_tool_manager.offered(rows)
    match = next(
        (
            t
            for t in offered
            if t.qualified == tool
            or (
                t.spec.name == tool
                and (
                    t.app["id"] == app_ref
                    or t.app["name"].strip().lower() == app_ref.strip().lower()
                    or t.qualified.startswith(f"{app_ref}__")
                )
            )
        ),
        None,
    )
    if match is None:
        names = ", ".join(t.qualified for t in offered) or "none"
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"No tool {tool!r} in app {app_ref!r}. The app tools there are: {names}",
        )
    try:
        return await app_tool_manager.call(
            match, req.arguments, session_id=session_id, user_id=user_id
        )
    except AppToolError as e:
        raise HTTPException(e.status_code, str(e))


@session_router.get("/{session_id}/cards", response_model=list[AppCardRecord])
async def list_session_cards(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Every drawn card in the session, at its current version — what a
    browser reads on load and after a reconnect, between which it follows
    `app_card_updated`."""
    _session_or_404(session_manager, session_id, user_id)
    return await app_tool_manager.cards(session_id)


@session_router.post("/{session_id}/apps/open", response_model=AppLink)
async def open_session_app(
    session_manager: SessionMgr,
    session_id: str,
    req: AppOpenRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """A link into one of the account's apps, validated — what the
    conversation renders as a card. Opening it is the user's click; nothing
    here moves their screen."""
    _session_or_404(session_manager, session_id, user_id)
    rows = await _get_manager().list_applications(user_id=user_id)
    row = _find_app(rows, req.app)
    try:
        target = normalize_target(req.target)
    except InvalidTarget as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))
    title = (req.title or "").strip()
    return AppLink(
        app=row["id"],
        target=target,
        title=title or row["name"],
        subtitle=row["name"] if title else None,
    )


# ------------------------------------------------------------ static serving


# Sentinel: this credential opens exactly this application and nothing else, so
# the row is fetched by id with no owner filter. Distinct from `None`, which
# here would mean "the pre-accounts install, where nobody owns anything".
_APP_ITSELF = "app-scope-token"


def _presented_token(request: Request) -> str:
    """The bearer this request carries, from any of the three places one can
    travel on `/apps/*`: the header, `?token=` (an iframe can't set headers)
    and the cookie.

    The cookie is percent-decoded, because the client writes it with
    `encodeURIComponent` — it has to, or a token containing `;` or `,` would
    truncate the header. Starlette's cookie parser strips quoting but does not
    decode escapes, so a token with any character JS encodes (`@` in a real
    one) arrived here as `%40` and failed to match. Every token without such a
    character is unaffected either way, which is why that survived until
    somebody rotated to a token that had one.
    """
    auth = request.headers.get("authorization") or ""
    presented = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return (
        presented
        or request.query_params.get("token")
        or unquote(request.cookies.get(APP_TOKEN_COOKIE) or "")
    )


async def _viewer(request: Request, app_id: str) -> str | None:
    """Whose application this request may reach, or 401.

    Three credentials open `/apps/*`, and the answer is which account's rows to
    look in:

    * the application's own **scoped token** (`X-Octopus-App-Token`, or as the
      bearer) — the credential a backend script is given so it can reach the
      agent API without ever holding a user's (app-agent-access.md §4). It is
      checked against `app_id`, so app A's token opens nothing of app B's, and
      it needs no owner filter because it already names one application;
    * an account's session bearer — scoped to that account, so one person's
      application id is not a URL another person can open;
    * the install's own token, while this install still has no accounts, which
      is `None`: nobody owns anything yet (multi-tenancy.md §9).
    """
    scoped = request.headers.get("x-octopus-app-token") or _presented_token(request)
    if is_app_scope_token(app_id, scoped):
        return _APP_ITSELF
    allowed, user_id = await deps.scope_user_id_for(_presented_token(request))
    if not allowed:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return user_id


async def _serve(request: Request, app_id: str, path: str) -> Response:
    viewer = await _viewer(request, app_id)
    try:
        row = await _get_manager().get_application(
            app_id, None if viewer == _APP_ITSELF else viewer
        )
    except ApplicationError as e:
        raise _http_error(e)

    # The app's files are in its owner's runtime (runtime-providers.md §12),
    # or, for a bundled app, the install's (apps-in-the-conversation.md §7).
    files = app_files(row)
    owner, rt = files.tenant, files.source
    target = await resolve_within(owner, files.root, path or "", files=rt)
    # A traversal attempt is a 404, not a 403: refusing differently would
    # confirm what exists outside the application directory.
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    st = await rt.stat(owner, target)
    if st is not None and st.kind == "dir":
        target = await resolve_within(owner, target, row["entrypoint"], files=rt)
        if target is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        st = await rt.stat(owner, target)
    if st is None or st.kind != "file":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")

    media_type = mimetypes.guess_type(target)[0] or "application/octet-stream"
    # App content is `no-store`: the whole point is that a rebuild shows up on
    # reload, and a cached index.html would show yesterday's app.
    #
    # The discovered icon is the exception. It's fetched on every render of
    # every sidebar row, so `no-store` means a re-download and a visible
    # flicker each time. It's allowed to be briefly stale instead — and the
    # client appends `?v=<last_built_at>`, so a rebuild busts it immediately.
    cache = "no-store"
    if row.get("icon_src") and path.lstrip("/") == row["icon_src"].lstrip("/"):
        cache = "public, max-age=300"
    return await runtime_file_response(
        request, owner, target, media_type=media_type, stat=st,
        headers={"Cache-Control": cache}, files=rt,
    )


# Methods a backend may see. Everything a web app needs; nothing that would
# let a request method itself be a surprise.
_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# Hop-by-hop headers belong to one connection and must not be forwarded, plus
# the ones we set ourselves.
_SKIP_REQUEST_HEADERS = {
    "host", "connection", "keep-alive", "transfer-encoding", "upgrade",
    "proxy-authorization", "proxy-connection", "te", "trailer",
    # The app cookie authenticates the request to US. A backend has no use for
    # it, and forwarding it hands the Octopus token to app code.
    "cookie", "authorization",
}
_SKIP_RESPONSE_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "upgrade", "trailer",
    "content-length", "content-encoding",
}


@static_router.api_route(
    "/apps/{app_id}/api/{path:path}",
    methods=_PROXY_METHODS,
    # Not part of the typed client API: the only caller is an application's own
    # page, calling `api/…` relative to itself. Keeping it out of the schema
    # also avoids FastAPI giving all seven methods of a multi-method route the
    # same operationId, which makes the generated TypeScript uncompilable.
    include_in_schema=False,
)
async def proxy_application_api(request: Request, app_id: str, path: str):
    """`/apps/{id}/api/…` → the application's own backend
    (application-backends.md §7).

    A fixed prefix rather than "serve a static file if one exists, else proxy":
    fallback routing makes whether a request reaches your backend depend on
    whether a file happens to share its path, so renaming a file silently
    changes routing.
    """
    viewer = await _viewer(request, app_id)
    try:
        row = await _get_manager().get_application(
            app_id, None if viewer == _APP_ITSELF else viewer
        )
    except ApplicationError as e:
        raise _http_error(e)

    if row.get("bundled"):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "This application has no backend (it ships with Octopus)",
        )
    state = await backend_supervisor.ensure_running(
        app_id, row["app_dir"], tenant=row.get("user_id")
    )
    if state.state == ABSENT:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "This application has no backend (no executable start.sh)",
        )
    if state.state != RUNNING or not state.dial:
        # 503 rather than 500: the app is fine, its backend isn't up. The
        # message carries the reason because a dead backend with no output is
        # the thing this feature exists to avoid.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            state.error or f"backend is {state.state}",
        )

    url = f"http://{state.dial}/api/{path}"
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _SKIP_REQUEST_HEADERS
    }
    # A long read timeout because a backend may legitimately be slow (a clone,
    # a build); a short connect timeout because a backend we just confirmed is
    # listening should answer the socket immediately.
    client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0))
    try:
        upstream = client.build_request(
            request.method,
            url,
            headers=headers,
            params=dict(request.query_params),
            content=await request.body(),
        )
        resp = await client.send(upstream, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"backend did not answer: {exc}"
        )

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        body(),
        status_code=resp.status_code,
        headers={
            k: v for k, v in resp.headers.items()
            if k.lower() not in _SKIP_RESPONSE_HEADERS
        },
        media_type=resp.headers.get("content-type"),
    )


# ------------------------------------------------------------- agent access
#
# An application talking to one of the user's agents (app-agent-access.md §2).
# Mounted under the app's own path so the page reaches it at `agent/…`
# relative to itself — no base URL to configure, no CORS — and reachable from
# the app's backend with the scoped token in `OCTOPUS_APP_TOKEN`.
#
# These MUST stay above the `/apps/{app_id}/{path:path}` catch-all: FastAPI
# matches in registration order, and the catch-all would otherwise swallow
# them. `agent/` and `api/` are therefore reserved prefixes inside an app.


async def _app_for_agent_api(request: Request, app_id: str) -> dict:
    viewer = await _viewer(request, app_id)
    try:
        return await _get_manager().get_application(
            app_id, None if viewer == _APP_ITSELF else viewer
        )
    except ApplicationError as e:
        raise _http_error(e)


@static_router.put("/apps/{app_id}/octopus/cards/{card_id}", response_model=AppCardRecord)
async def update_app_card(request: Request, app_id: str, card_id: str, req: AppCardUpdate):
    """A new version of one of this app's cards (app-tools-and-cards.md §7),
    from its backend with the scoped token it was started with. `octopus/` is
    a reserved prefix inside an app, so no page of the app's is shadowed."""
    viewer = await _viewer(request, app_id)
    try:
        row = await _get_manager().get_application(
            app_id, None if viewer == _APP_ITSELF else viewer
        )
    except ApplicationError as e:
        raise _http_error(e)
    try:
        return await app_tool_manager.update(
            card_id,
            row["id"],
            req.card.model_dump(exclude_none=True),
            req.version,
            owner=None if viewer == _APP_ITSELF else viewer,
            any_owner=viewer == _APP_ITSELF,
        )
    except AppToolError as e:
        raise HTTPException(e.status_code, str(e))


def _agent_error(e: AppAgentError) -> HTTPException:
    return HTTPException(e.status_code, e.message)


@static_router.get(
    "/apps/{app_id}/agent/agents", response_model=list[AppAgentInfo]
)
async def list_app_agents(request: Request, app_id: str):
    """Who this app can address. Name is the address."""
    row = await _app_for_agent_api(request, app_id)
    try:
        return await app_agent_manager.list_agents(row.get("user_id"))
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.get(
    "/apps/{app_id}/agent/conversations", response_model=list[AppConversation]
)
async def list_app_conversations(request: Request, app_id: str):
    row = await _app_for_agent_api(request, app_id)
    try:
        return app_agent_manager.list_conversations(app_id, owner=row.get("user_id"))
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.get(
    "/apps/{app_id}/agent/conversations/{conversation_id}",
    response_model=AppConversationDetail,
)
async def get_app_conversation(
    request: Request, app_id: str, conversation_id: str
):
    """One thread with its messages — what an app renders after a reload."""
    row = await _app_for_agent_api(request, app_id)
    try:
        return await app_agent_manager.get_conversation(app_id, conversation_id, owner=row.get("user_id"))
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.delete(
    "/apps/{app_id}/agent/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_app_conversation(
    request: Request, app_id: str, conversation_id: str
):
    row = await _app_for_agent_api(request, app_id)
    try:
        await app_agent_manager.delete_conversation(app_id, conversation_id, owner=row.get("user_id"))
    except AppAgentError as e:
        raise _agent_error(e)


@static_router.post("/apps/{app_id}/agent/ask", response_model=AppAgentReply)
async def app_agent_ask(
    request: Request, app_id: str, body: AppAgentTurnRequest
):
    """One question, one answer. The shape a backend script wants."""
    row = await _app_for_agent_api(request, app_id)
    try:
        return await app_agent_manager.ask(row, **body.model_dump())
    except AppAgentError as e:
        raise _agent_error(e)


def _sse(events) -> AsyncIterator[bytes]:
    """Frame the manager's event dicts as Server-Sent Events.

    The type goes in the SSE `event:` field *and* inside the JSON, so a client
    can use `addEventListener("delta", …)` or a single `onmessage` handler —
    both are normal, and picking one for the app would be picking wrong half
    the time.
    """

    async def gen() -> AsyncIterator[bytes]:
        async for event in events:
            payload = json.dumps(event, ensure_ascii=False)
            yield f"event: {event['type']}\ndata: {payload}\n\n".encode()

    return gen()


@static_router.post("/apps/{app_id}/agent/chat", include_in_schema=False)
async def app_agent_chat(
    request: Request, app_id: str, body: AppAgentTurnRequest
):
    """The same turn as `ask`, streamed (`text/event-stream`).

    Not in the schema: the response is a stream of events, which an OpenAPI
    response model can't describe, and a lie in the spec is worse than a gap.
    The event vocabulary is documented in app-agent-access.md §2 and in the
    build prompt every application's agent reads.
    """
    row = await _app_for_agent_api(request, app_id)
    try:
        turn = await app_agent_manager.begin_turn(row, **body.model_dump())
    except AppAgentError as e:
        raise _agent_error(e)
    return StreamingResponse(
        _sse(app_agent_manager.stream_turn(turn)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            # Nginx and friends buffer proxied responses by default, which
            # turns a stream into one lump at the end.
            "X-Accel-Buffering": "no",
        },
    )


# ------------------------------------------------------- connector actions
#
# An application running its enabled connectors' actions
# (endlexapi-connector.md §6). Under the app's own path, like `agent/`, so the
# page reaches it relatively; `connectors/` is a reserved prefix inside an app.
# Above the catch-all, which would otherwise swallow the GET.


async def _connector_caller(request: Request, app_id: str) -> tuple[str, dict]:
    """("app_backend" | "app_page", the app's row).

    An agent's MCP scope bearer is not a page: it opens `/apps/*` as its owner
    for other reasons, but here it would turn an agent's call into the owner's
    own click and skip the confirmation. Agents use their own connector tools.
    """
    presented = _presented_token(request)
    if await deps.verified_scope(presented) is not None and not is_app_scope_token(
        app_id, request.headers.get("x-octopus-app-token") or presented
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "an agent runs connector actions through its own connector tools",
        )
    viewer = await _viewer(request, app_id)
    try:
        row = await _get_manager().get_application(
            app_id, None if viewer == _APP_ITSELF else viewer
        )
    except ApplicationError as e:
        raise _http_error(e)
    return ("app_backend" if viewer == _APP_ITSELF else "app_page"), row


@static_router.get("/apps/{app_id}/connectors", response_model=list[AppConnectorInfo])
async def list_app_connectors(request: Request, app_id: str):
    """The installations this app may use, with what each can run."""
    _caller, row = await _connector_caller(request, app_id)
    from ..connectors.custom import resolve_connector

    db = deps.get_session_manager().db
    out: list[AppConnectorInfo] = []
    for inst in await db.get_enabled_connectors_for_app(row["id"]):
        connector = await resolve_connector(db, inst["kind"])
        if connector is None:
            continue
        out.append(
            AppConnectorInfo(
                id=inst["id"],
                kind=inst["kind"],
                label=inst["label"],
                needs_reconnect=bool(inst.get("needs_reconnect")),
                actions=[
                    ConnectorActionSpec(
                        name=a.name,
                        description=a.description,
                        input_schema=a.input_schema,
                        confirm=a.confirm,
                    )
                    for a in connector.actions
                ],
            )
        )
    return out


@static_router.post(
    "/apps/{app_id}/connectors/{installation_id}/actions/{name}",
    response_model=ConnectorActionResponse,
)
async def run_app_connector_action(
    request: Request, app_id: str, installation_id: str, name: str, req: ConnectorActionRequest
):
    """Run one action of an enabled installation. From the page (the owner),
    any action; from the backend, not one marked `confirm` — an agent can
    reach a backend through the app's tools."""
    caller, row = await _connector_caller(request, app_id)
    db = deps.get_session_manager().db
    if installation_id not in await db.get_app_connector_ids(row["id"]):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "that connector is not enabled for this application"
        )
    try:
        text = await get_actions().run(
            installation_id=installation_id,
            name=name,
            args=req.args,
            user_id=row.get("user_id"),
            caller=caller,
        )
    except ActionRefused as e:
        raise HTTPException(e.status_code, e.message)
    return ConnectorActionResponse(text=text)


@static_router.get("/apps/{app_id}")
async def serve_application_root(request: Request, app_id: str):
    """Redirect the bare app URL to a trailing slash so the document's own
    relative URLs (`./app.js`, `style.css`) resolve inside the app instead of
    against `/apps/`."""
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"/apps/{app_id}/{query}")


@static_router.get("/apps/{app_id}/{path:path}")
async def serve_application_file(request: Request, app_id: str, path: str):
    return await _serve(request, app_id, path)
