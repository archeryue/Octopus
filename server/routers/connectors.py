"""REST endpoints for connectors (connectors.md §5.5).

An installation belongs to one account (one OAuth-authorized provider account
each); enablement is agent-scoped via the agent_connectors join. Secrets are
never returned over the wire — the only consumer of a token is a connector
tool call, which fetches it from the internal `/token` route for its own
installation.

The OAuth callback is the one UNauthenticated route here: the third party
redirects the user's browser to it, so it can't carry our bearer. `state`
(login_id + random half) ties it to a login, and the bind cookie `oauth/start`
set ties it to the browser that started it (multi-tenancy-gaps.md C3).
"""

from __future__ import annotations

import html
import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse

from ..auth import verify_token
from ..connector_actions import ActionRefused, get_actions
from ..connector_manager import ConnectorError, ConnectorManager, ConnectorUnavailable
from ..connectors.discovery import CLIENT_DOCUMENT_PATH, client_document
from ..connectors.oauth import ConnectorLoginError, ConnectorLoginManager
from ..connectors.registry import get_connector
from ..connectors.remote import KIND as REMOTE_KIND
from ..connectors.remote import RemoteConnector
from ..connectors.resolve import connector_of
from ..deps import CallerScope, OperatorUser, ScopeUser, SessionMgr
from ..models import (
    AgentConnectorsResponse,
    ConnectorActionRequest,
    ConnectorActionResponse,
    ConnectorActionSpec,
    ConnectorCatalogEntry,
    ConnectorConfirmationRequest,
    ConnectorConfirmationResponse,
    ConnectorDisconnectResponse,
    ConnectorFieldsInstallRequest,
    ConnectorFieldsResponse,
    ConnectorFieldsUpdateRequest,
    ConnectorInstallationInfo,
    ConnectorOAuthCancelRequest,
    ConnectorOAuthClientInfo,
    ConnectorOAuthStartRequest,
    ConnectorOAuthStartResponse,
    ConnectorOAuthStatusResponse,
    ConnectorTokenResponse,
    McpConnectorAddRequest,
    McpConnectorAddResponse,
    McpConnectorSignInRequest,
    McpConnectorTools,
    McpServerInfo,
    McpToolsOffRequest,
    SetAgentConnectorsRequest,
    SetConnectorOAuthClientRequest,
    ToggleAgentConnectorRequest,
    UpdateConnectorRequest,
)
from ..public_url import public_origin
from ..remote_connectors import RemoteConnectors, set_remote

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/connectors", tags=["connectors"])
# Agent-scoped enable routes share the /api/agents space (FastAPI merges
# routers on the same prefix; the deeper /connectors paths don't collide with
# the agents router's /{agent_id}).
agent_router = APIRouter(prefix="/api/agents", tags=["connectors"])
public_router = APIRouter(tags=["connectors"])

_manager: ConnectorManager | None = None
# In-memory OAuth state — owned here, like credentials' oauth_login_manager.
_login_mgr = ConnectorLoginManager()
_remotes: RemoteConnectors | None = None


def set_manager(mgr: ConnectorManager) -> RemoteConnectors:
    """Returns the custom Connectors over it: one set, for these routes and for
    the turns that use them, closed by whoever called this."""
    global _manager, _remotes
    _manager = mgr
    _remotes = RemoteConnectors(mgr, _login_mgr)
    set_remote(_remotes)
    return _remotes


def _remote() -> RemoteConnectors:
    if _remotes is None:
        raise HTTPException(status_code=503, detail="connectors not initialized")
    return _remotes


def _require_manager() -> ConnectorManager:
    if _manager is None:
        raise HTTPException(status_code=503, detail="connectors not initialized")
    return _manager


_BIND_COOKIE = "octopus_oauth_bind"


def _http_error(e: ConnectorError) -> HTTPException:
    if isinstance(e, ConnectorUnavailable):
        return HTTPException(status_code=503, detail=str(e))
    msg = str(e).lower()
    code = 404 if ("not found" in msg or "unknown" in msg) else 400
    return HTTPException(status_code=code, detail=str(e))


def _to_info(row: dict) -> ConnectorInstallationInfo:
    return ConnectorInstallationInfo(
        id=row["id"],
        kind=row["kind"],
        label=row["label"],
        auth_type=row.get("auth_type") or "oauth",
        external_account_id=row.get("external_account_id"),
        scopes=row.get("scopes") or [],
        needs_reconnect=bool(row.get("needs_reconnect", False)),
        token_expires_at=row.get("token_expires_at"),
        last_refresh_error_code=row.get("last_refresh_error_code"),
        created_at=row["created_at"],
    )


async def _info_of(row: dict) -> ConnectorInstallationInfo:
    """`_to_info`, with a custom Connector's server."""
    info = _to_info(row)
    if row["kind"] == REMOTE_KIND:
        c = await connector_of(_require_manager().db, row)
        if isinstance(c, RemoteConnector):
            off = {t["name"] for t in c.server["tools"]} & set(c.server["off_tools"])
            info.server = McpServerInfo(
                url=c.url, auth=c.server["auth"], tools=len(c.tools), off=len(off)
            )
    return info


def _bind_browser(response: Response, bind: str, redirect_uri: str) -> None:
    """Bound to this browser (C3): the callback must come back with this cookie.
    SameSite=Lax is exactly right — the provider's redirect back is a top-level
    GET, which Lax sends, and nothing cross-site can read it."""
    response.set_cookie(
        _BIND_COOKIE, bind, max_age=15 * 60, httponly=True,
        secure=redirect_uri.startswith("https://"), samesite="lax",
        path="/api/connectors/oauth",
    )


def _callback_page(title: str, body: str) -> HTMLResponse:
    title, body = html.escape(title), html.escape(body)
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title></head>
<body style="font-family:system-ui;padding:2rem;text-align:center">
<h2>{title}</h2><p>{body}</p>
<script>setTimeout(function(){{window.close()}},800)</script>
</body></html>"""
    )


async def _own_agent(
    session_manager: SessionMgr, agent_id: str, user_id: str | None
) -> None:
    """404 unless this account owns the agent (multi-tenancy.md §5).

    Enabling a connector on an agent is a write to that agent's configuration,
    so it needs the same check the agents router makes — and without it, an
    agent id was enough to attach somebody's Gmail to your own agent.
    """
    if await session_manager.db.get_agent(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")


# --- catalog + installations ----------------------------------------------


@router.get("/catalog", response_model=list[ConnectorCatalogEntry])
async def list_catalog(_: str = Depends(verify_token)):
    """What this install can connect to — the kinds and whether each one has an
    OAuth client registered. Install-level and the same for everybody, which is
    why it carries no account scope: you cannot decide whether to connect GitHub
    without being told this box has a GitHub app."""
    return [ConnectorCatalogEntry(**e) for e in await _require_manager().catalog()]


@router.get("/{kind}/oauth-client", response_model=ConnectorOAuthClientInfo)
async def get_oauth_client(
    kind: str, request: Request, _: str = Depends(verify_token)
):
    # Readable by any account: you cannot decide whether to connect GitHub
    # without knowing whether this install has a GitHub app registered. The
    # secret itself is never in the response.
    try:
        return ConnectorOAuthClientInfo(
            **await _require_manager().client_config(kind, public_origin(request))
        )
    except ConnectorError as e:
        raise _http_error(e)


@router.put("/{kind}/oauth-client", response_model=ConnectorOAuthClientInfo)
async def set_oauth_client(
    kind: str,
    req: SetConnectorOAuthClientRequest,
    request: Request,
    _operator: OperatorUser,
):
    """The operator's, not an account's: an OAuth client is this install's
    registration with the provider, shared by everybody (multi-tenancy.md §5).
    An admin once accounts exist; the token-holder before then."""
    mgr = _require_manager()
    try:
        await mgr.set_client_creds(kind, req.client_id, req.client_secret)
        return ConnectorOAuthClientInfo(
            **await mgr.client_config(kind, public_origin(request))
        )
    except ConnectorError as e:
        raise _http_error(e)


@router.delete("/{kind}/oauth-client", status_code=status.HTTP_204_NO_CONTENT)
async def delete_oauth_client(kind: str, _operator: OperatorUser):
    await _require_manager().clear_client_creds(kind)


# --- custom Connectors: an MCP server, by its address (plugins.md §2) -------


def _persons(caller) -> None:
    """Adding a custom Connector, or signing one in, carries its secrets: the
    person's alone (`person_routes.PERSON_ONLY` refuses an agent first)."""
    if caller is not None:
        raise HTTPException(status_code=403, detail="connecting a service is the user's to do")


async def _connect_mcp(
    request: Request, response: Response, user_id: str | None, **given
) -> McpConnectorAddResponse:
    origin = public_origin(request)
    bind = secrets.token_urlsafe(32)
    client_id = (given.pop("client_id") or "").strip()
    client_secret = (given.pop("client_secret") or "").strip()
    try:
        added = await _remote().add(
            origin=origin, user_id=user_id, bind_secret=bind,
            client=(client_id, client_secret) if client_id else None, **given,
        )
    except ConnectorError as e:
        raise _http_error(e)
    if added.installation is not None:
        return McpConnectorAddResponse(installation=await _info_of(added.installation))
    if added.login is None:
        return McpConnectorAddResponse(
            needs=added.needs, redirect_uri=f"{origin}/api/connectors/oauth/callback"
        )
    _bind_browser(response, bind, added.login.redirect_uri)
    return McpConnectorAddResponse(
        login_id=added.login.login_id, authorize_url=added.login.authorize_url
    )


@router.post("/mcp", response_model=McpConnectorAddResponse)
async def add_mcp_connector(
    req: McpConnectorAddRequest,
    request: Request,
    response: Response,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Add a custom Connector by its server's address. A person's to do: an
    agent's tool call cannot connect Octopus to anything."""
    _persons(caller)
    return await _connect_mcp(request, response, user_id, **req.model_dump())


@router.post("/{installation_id}/mcp/sign-in", response_model=McpConnectorAddResponse)
async def sign_in_mcp_connector(
    installation_id: str,
    req: McpConnectorSignInRequest,
    request: Request,
    response: Response,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Sign one in again. Its name, its Agents and what is switched off stay."""
    _persons(caller)
    return await _connect_mcp(
        request, response, user_id, url="", installation_id=installation_id, **req.model_dump()
    )


@router.get("/{installation_id}/mcp/tools", response_model=McpConnectorTools)
async def list_mcp_tools(
    installation_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    try:
        return McpConnectorTools(**await _remote().tools(installation_id, user_id))
    except ConnectorError as e:
        raise _http_error(e)


@router.put("/{installation_id}/mcp/tools", response_model=ConnectorInstallationInfo)
async def set_mcp_tools_off(
    installation_id: str,
    req: McpToolsOffRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Which of its tools no Agent gets. The person's, or an Agent's acting for
    them (octo-cli.md §8.11): no other agent's bearer gets past
    `person_routes.guard` to give itself a tool its person took away."""
    try:
        await _remote().set_off(installation_id, req.off, user_id)
        return await _info_of(await _require_manager().get_installation(installation_id, user_id))
    except ConnectorError as e:
        raise _http_error(e)


@router.post("/{installation_id}/mcp/check", response_model=McpConnectorTools)
async def check_mcp_tools(
    installation_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Ask the server for its tools now."""
    try:
        await _remote().check(installation_id, user_id)
        return McpConnectorTools(**await _remote().tools(installation_id, user_id))
    except ConnectorError as e:
        raise _http_error(e)


@public_router.get(CLIENT_DOCUMENT_PATH)
async def client_metadata(request: Request) -> dict:
    """Octopus's client-id metadata document (mcp-apps-host.md §3): this page's
    own address is Octopus's client id at a service that takes one. Public, as
    that service is who reads it, and the same for everybody."""
    origin = public_origin(request)
    return {"client_id": f"{origin}{CLIENT_DOCUMENT_PATH}", **client_document(origin)}


@router.get("", response_model=list[ConnectorInstallationInfo])
async def list_installations(
    user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    rows = await _require_manager().list_installations(user_id)
    return [await _info_of(r) for r in rows]


# --- OAuth install flow ----------------------------------------------------


@router.post(
    "/oauth/start",
    response_model=ConnectorOAuthStartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def oauth_start(
    req: ConnectorOAuthStartRequest,
    request: Request,
    response: Response,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    mgr = _require_manager()
    connector = get_connector(req.kind)
    if connector is None:
        raise HTTPException(status_code=404, detail=f"unknown connector: {req.kind}")
    if connector.auth != "oauth":
        raise HTTPException(
            status_code=400,
            detail=f"{req.kind} connects with typed credentials, not a sign-in",
        )
    creds = await mgr.resolve_client_creds(req.kind)
    if creds is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{req.kind} is not configured — add its OAuth client id and "
                "secret first (Set up)"
            ),
        )
    redirect_uri = f"{public_origin(request)}/api/connectors/oauth/callback"
    # The account is remembered on the pending login here, where the request is
    # authenticated — the provider's redirect below carries no bearer of ours.
    bind = secrets.token_urlsafe(32)
    pl = _login_mgr.start(
        provider=connector.oauth,
        client_id=creds[0],
        redirect_uri=redirect_uri,
        requested_label=req.label,
        user_id=user_id,
        bind_secret=bind,
    )
    _bind_browser(response, bind, redirect_uri)
    return ConnectorOAuthStartResponse(login_id=pl.login_id, authorize_url=pl.authorize_url)


@router.get("/oauth/callback")
async def oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str = Query(default=""),
    error: str | None = Query(default=None),
    iss: str | None = Query(default=None),
):
    """Third-party browser redirect lands here. No bearer — `state` and the
    bind cookie `oauth/start` set on this browser are the anchors. Returns a
    small self-closing HTML page either way."""
    try:
        pl = _login_mgr.resolve_callback(state, request.cookies.get(_BIND_COOKIE))
    except ConnectorLoginError as e:
        return _callback_page("Connection failed", str(e))

    if error:
        _login_mgr.mark_error(pl.login_id, error)
        return _callback_page("Connection cancelled", f"Provider returned: {error}")
    if not code:
        _login_mgr.mark_error(pl.login_id, "no authorization code")
        return _callback_page("Connection failed", "No authorization code returned.")

    if pl.remote is not None:
        try:
            inst = await _remote().finish(pl, code=code, iss=iss)
        except Exception as e:
            logger.warning("custom connector sign-in failed: %s", e)
            why = str(e) if isinstance(e, ConnectorError) else "Could not complete sign-in."
            _login_mgr.mark_error(pl.login_id, why)
            return _callback_page("Connection failed", why)
        _login_mgr.mark_success(pl.login_id, inst["id"])
        return _callback_page("Connected", f"{inst['label']} is connected.")

    connector = get_connector(pl.kind)
    if connector is None:
        _login_mgr.mark_error(pl.login_id, "connector kind disappeared")
        return _callback_page("Connection failed", "Connector no longer registered.")
    creds = await _require_manager().resolve_client_creds(pl.kind)
    if creds is None:
        _login_mgr.mark_error(pl.login_id, "OAuth client not configured")
        return _callback_page("Connection failed", "OAuth client not configured.")
    try:
        token_set = await connector.oauth.exchange_code(
            client_id=creds[0],
            client_secret=creds[1],
            code=code,
            redirect_uri=pl.redirect_uri,
            code_verifier=pl.verifier,
            state=pl.state,
        )
        inst = await _require_manager().complete_install(
            kind=pl.kind,
            token_set=token_set,
            requested_label=pl.requested_label,
            user_id=pl.user_id,
        )
    except Exception as e:  # exchange / identity / persistence failure
        logger.warning("connector oauth callback failed: %s", e)
        _login_mgr.mark_error(pl.login_id, str(e))
        return _callback_page("Connection failed", "Could not complete sign-in.")

    _login_mgr.mark_success(pl.login_id, inst["id"])
    return _callback_page(
        "Connected", f"{connector.display_name} ({inst['label']}) is connected."
    )


@router.get(
    "/oauth/status/{login_id}", response_model=ConnectorOAuthStatusResponse
)
async def oauth_status(
    login_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    pl = _login_mgr.get(login_id)
    # Scoped as well as unguessable: an id nobody can guess is a reason this has
    # never been exploited, not a reason it is authorised (multi-tenancy.md §7).
    if pl is None or pl.user_id != user_id:
        raise HTTPException(status_code=404, detail="unknown or expired login")
    return ConnectorOAuthStatusResponse(
        status=pl.status.value,
        installation_id=pl.installation_id,
        message=pl.message,
    )


@router.post("/oauth/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def oauth_cancel(
    req: ConnectorOAuthCancelRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    pl = _login_mgr.get(req.login_id)
    if pl is not None and pl.user_id == user_id:
        _login_mgr.cancel(req.login_id)


# --- installs with typed credentials (endlexapi-connector.md §3) ----------


@router.post(
    "/install",
    response_model=ConnectorInstallationInfo,
    status_code=status.HTTP_201_CREATED,
)
async def install_fields(
    req: ConnectorFieldsInstallRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Connect a `fields` kind: the values are checked against the service,
    then stored encrypted for this account. A person's to do — an agent's tool
    call cannot install credentials."""
    if caller is not None:
        raise HTTPException(status_code=403, detail="installing a connector is the user's to do")
    try:
        row = await _require_manager().install_fields(
            kind=req.kind, fields=req.fields, label=req.label, user_id=user_id
        )
    except ConnectorError as e:
        raise _http_error(e)
    return await _info_of(row)


@router.get("/{installation_id}/fields", response_model=ConnectorFieldsResponse)
async def get_fields(
    installation_id: str,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """The installation's non-secret values, to prefill the form that replaces
    them. Secrets are never returned."""
    if caller is not None:
        raise HTTPException(status_code=403, detail="the user's, not an agent's")
    mgr = _require_manager()
    try:
        inst = await mgr.get_installation(installation_id, user_id)
        if inst is None:
            raise ConnectorError("connector installation not found")
        connector = await connector_of(mgr.db, inst)
        if connector is None:
            raise ConnectorError(f"unknown connector kind: {inst['kind']}")
        values = await mgr.get_fields(installation_id, user_id)
    except ConnectorError as e:
        raise _http_error(e)
    return ConnectorFieldsResponse(fields=mgr.public_fields(connector, values))


@router.put("/{installation_id}/fields", response_model=ConnectorInstallationInfo)
async def update_fields(
    installation_id: str,
    req: ConnectorFieldsUpdateRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Replace the values (a rotated token) after the same check."""
    if caller is not None:
        raise HTTPException(status_code=403, detail="the user's, not an agent's")
    try:
        row = await _require_manager().update_fields(installation_id, req.fields, user_id)
    except ConnectorError as e:
        raise _http_error(e)
    return await _info_of(row)


# --- host-executed actions (endlexapi-connector.md §2, §5) ------------------


def action_spec(action) -> ConnectorActionSpec:
    return ConnectorActionSpec(
        name=action.name,
        description=action.description,
        input_schema=action.input_schema,
        confirm=action.confirm,
    )


def _agent_scope(caller, installation_id: str):
    """An agent may act only through the installation its tool entry was
    minted for — an id is not enough to use another of its owner's."""
    if caller.installation_id != installation_id:
        raise HTTPException(
            status_code=403, detail="this tool call is not for that connector installation"
        )


@router.get(
    "/{installation_id}/actions", response_model=list[ConnectorActionSpec]
)
async def list_actions(
    installation_id: str,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """What this installation's kind can do — the `actions` MCP namespace
    lists an agent's tools from it."""
    if caller is not None:
        _agent_scope(caller, installation_id)
    mgr = _require_manager()
    inst = await mgr.get_installation(installation_id, user_id)
    if inst is None:
        raise HTTPException(status_code=404, detail="connector installation not found")
    connector = await connector_of(mgr.db, inst)
    return [action_spec(a) for a in (connector.actions if connector else ())]


@router.post(
    "/{installation_id}/actions/{name}/confirmations",
    response_model=ConnectorConfirmationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_confirmation(
    installation_id: str,
    name: str,
    req: ConnectorConfirmationRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Ask the user, in the calling turn's session, whether to run this call.
    The question is worded here, from the action and its arguments. Only an
    agent's call needs one; a person's own call is its own confirmation."""
    if caller is None:
        raise HTTPException(status_code=400, detail="only an agent's call needs a confirmation")
    _agent_scope(caller, installation_id)
    try:
        qid = await get_actions().request_confirmation(
            installation_id=installation_id,
            name=name,
            args=req.args,
            session_id=caller.session_id,
            user_id=user_id,
        )
    except ActionRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return ConnectorConfirmationResponse(question_id=qid)


@router.post(
    "/{installation_id}/actions/{name}", response_model=ConnectorActionResponse
)
async def run_action(
    installation_id: str,
    name: str,
    req: ConnectorActionRequest,
    caller: CallerScope,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Run one action. An agent's `confirm` action needs `confirmation`: the
    question id of a confirmation its user answered with Confirm."""
    if caller is not None:
        _agent_scope(caller, installation_id)
    try:
        text = await get_actions().run(
            installation_id=installation_id,
            name=name,
            args=req.args,
            user_id=user_id,
            caller="agent" if caller is not None else "person",
            session_id=caller.session_id if caller is not None else None,
            confirmation=req.confirmation,
        )
    except ActionRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return ConnectorActionResponse(text=text)


# --- installation management ----------------------------------------------


@router.patch("/{installation_id}", response_model=ConnectorInstallationInfo)
async def update_installation(
    installation_id: str,
    req: UpdateConnectorRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    fields = req.model_dump(exclude_unset=True)
    try:
        row = await _require_manager().update_installation(
            installation_id, user_id, **fields
        )
    except ConnectorError as e:
        raise _http_error(e)
    return await _info_of(row)


@router.delete("/{installation_id}", response_model=ConnectorDisconnectResponse)
async def delete_installation(
    installation_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Disconnect. `revoked` says whether the provider withdrew the grant
    too: false means the user should also remove the access in their
    provider account; null means this kind has nothing to call."""
    try:
        revoked = await _require_manager().delete_installation(installation_id, user_id)
        await _remote().connections.drop(installation_id)
    except ConnectorError as e:
        raise _http_error(e)
    return ConnectorDisconnectResponse(revoked=revoked)


# --- internal routes (only the connector MCP subprocess calls these) -------


@router.get("/{installation_id}/token", response_model=ConnectorTokenResponse)
async def get_token(
    installation_id: str,
    force_refresh: bool = Query(default=False),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    # Called from inside a turn, so the bearer is the MCP scope and `user_id` is
    # the session's owner: an installation id is not enough to read somebody
    # else's access token. A custom Connector's is nobody's to read: only
    # Octopus itself puts it on a request (mcp-apps-host.md §4).
    try:
        inst = await _require_manager().get_installation(installation_id, user_id)
        if inst is not None and inst["kind"] == REMOTE_KIND:
            raise ConnectorError("a custom Connector's credential stays in Octopus")
        out = await _require_manager().get_access_token(
            installation_id, user_id, force_refresh=force_refresh
        )
    except ConnectorError as e:
        raise _http_error(e)
    return ConnectorTokenResponse(**out)


@router.post(
    "/{installation_id}/mark-needs-reconnect",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def mark_needs_reconnect(
    installation_id: str,
    error_code: str = Query(default="invalid_grant"),
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    try:
        await _require_manager().mark_needs_reconnect(
            installation_id, error_code, user_id=user_id
        )
    except ConnectorError as e:
        raise _http_error(e)


# --- agent-scoped enablement ----------------------------------------------


@agent_router.get(
    "/{agent_id}/connectors", response_model=AgentConnectorsResponse
)
async def list_agent_connectors(
    session_manager: SessionMgr,
    agent_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    await _own_agent(session_manager, agent_id, user_id)
    ids = await _require_manager().get_agent_connector_ids(agent_id)
    return AgentConnectorsResponse(installation_ids=ids)


@agent_router.put(
    "/{agent_id}/connectors", response_model=AgentConnectorsResponse
)
async def set_agent_connectors(
    session_manager: SessionMgr,
    agent_id: str,
    req: SetAgentConnectorsRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    await _own_agent(session_manager, agent_id, user_id)
    try:
        ids = await _require_manager().replace_agent_connectors(
            agent_id, req.installation_ids, user_id
        )
    except ConnectorError as e:
        raise _http_error(e)
    return AgentConnectorsResponse(installation_ids=ids)


@agent_router.patch(
    "/{agent_id}/connectors/{installation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def toggle_agent_connector(
    session_manager: SessionMgr,
    agent_id: str,
    installation_id: str,
    req: ToggleAgentConnectorRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    await _own_agent(session_manager, agent_id, user_id)
    try:
        await _require_manager().set_agent_connector(
            agent_id, installation_id, req.enabled, user_id
        )
    except ConnectorError as e:
        raise _http_error(e)
