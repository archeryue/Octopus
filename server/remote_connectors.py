"""Custom Connectors, in the host (plugins.md §2, mcp-apps-host.md §3 and §4).

Adding a server by its address, signing in to it, and using its tools. The
connections themselves are `connectors/remote.py`; what is stored, and the
refresh of its tokens, is the connector manager's, as for every Connector.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx2
from mcp.types import CallToolResult

from . import deps
from .connector_manager import ConnectorError, ConnectorManager, serialize_secret
from .connectors.base import ConnectorInstallation
from .connectors.discovery import (
    REDIRECT_PATH,
    Discovered,
    DiscoveredOAuth,
    DiscoveryError,
    discover,
    introduce,
)
from .connectors.egress import AddressRefused, check_url
from .connectors.oauth import ConnectorLoginManager, PendingLogin
from .connectors.remote import (
    KIND,
    LIST_FRESH_SECONDS,
    Bearer,
    Connections,
    RemoteConnector,
    RemoteError,
    ServerInfo,
    SignInWanted,
    for_agents,
    offered,
    slug_of,
)
from .connectors.resolve import connector_of, may_go_inside
from .crypto import encrypt
from .monitor import Event, record
from .oauth_providers import OAuthTokenSet
from .pages import enabled as pages_enabled

logger = logging.getLogger(__name__)

# A turn starts on its tools: it waits this long for a newer list, and then
# takes the one kept.
TURN_LIST_SECONDS = 5.0


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class RemoteLogin:
    """A sign-in on its way through the person's browser, as the callback needs
    it. `installation_id` is set when it is an existing Connector's."""

    url: str
    found: Discovered
    client_secret: str
    inside: bool
    label: str | None = None
    installation_id: str | None = None


@dataclass(frozen=True)
class Added:
    """What came of giving an address: one of these is set."""

    installation: dict[str, Any] | None = None
    login: PendingLogin | None = None
    # 'client': a client id has to be made at the service by hand.
    # 'key': it wants a credential and has no sign-in Octopus can use.
    needs: str | None = None


class RemoteConnectors:
    def __init__(self, manager: ConnectorManager, logins: ConnectorLoginManager) -> None:
        self.manager = manager
        self.db = manager.db
        self.logins = logins
        self.connections = Connections(pages=pages_enabled)

    # ------------------------------------------------- adding and signing in

    async def add(
        self,
        url: str,
        *,
        origin: str,
        user_id: str | None,
        bind_secret: str,
        label: str | None = None,
        key: str | None = None,
        client: tuple[str, str] | None = None,
        installation_id: str | None = None,
    ) -> Added:
        """Connect to the server at `url`. With `installation_id`, sign that
        Connector in again instead: its address and its name stay."""
        inside = await may_go_inside(self.db, user_id)
        if installation_id is not None:
            url = (await self._own(installation_id, user_id))[1].url
        label = " ".join((label or "").split())[:60] or None
        try:
            url = check_url(url, inside=inside)
            if key:
                tokens = OAuthTokenSet(access_token=key.strip(), refresh_token=None, expires_at_epoch=0.0)
                info = await self._look(url, inside, tokens.access_token)
                return Added(
                    installation=await self._save(
                        url, info, "key", tokens, user_id, label, installation_id
                    )
                )
            found_server: ServerInfo | None = None
            challenge: SignInWanted | None = None
            try:
                found_server = await self._look(url, inside, None)
            except SignInWanted as e:
                challenge = e
            found = await discover(
                url, inside=inside, challenged=challenge is not None,
                metadata_url=challenge.metadata_url if challenge else None,
            )
            if found is None:
                if found_server is None:
                    return Added(needs="key")
                return Added(
                    installation=await self._save(
                        url, found_server, "none", None, user_id, label, installation_id
                    )
                )
            known = await introduce(found, origin=origin, inside=inside, given=client)
            if known is None:
                return Added(needs="client")
            found, secret = known
        except (RemoteError, DiscoveryError, AddressRefused) as e:
            raise ConnectorError(str(e)) from e
        return Added(
            login=self.logins.start(
                provider=DiscoveredOAuth(found, inside=inside),
                client_id=found.client_id,
                redirect_uri=f"{origin}{REDIRECT_PATH}",
                user_id=user_id,
                bind_secret=bind_secret,
                remote=RemoteLogin(
                    url=url, found=found, client_secret=secret, inside=inside,
                    label=label, installation_id=installation_id,
                ),
            )
        )

    async def finish(self, login: PendingLogin, *, code: str, iss: str | None) -> dict[str, Any]:
        """The person came back with a code. Nothing is stored until the server
        has taken what it was exchanged for."""
        remote = login.remote
        assert remote is not None
        provider = DiscoveredOAuth(remote.found, inside=remote.inside)
        try:
            provider.check_issuer(iss)
            tokens = await provider.exchange_code(
                client_id=remote.found.client_id, client_secret=remote.client_secret,
                code=code, redirect_uri=login.redirect_uri, code_verifier=login.verifier,
                state=login.state,
            )
            info = await self._look(remote.url, remote.inside, tokens.access_token)
        except SignInWanted as e:
            raise ConnectorError("The server did not take its own sign-in.") from e
        except httpx2.HTTPError as e:
            raise ConnectorError("Its sign-in service could not be reached.") from e
        except (RemoteError, DiscoveryError, AddressRefused) as e:
            raise ConnectorError(str(e)) from e
        return await self._save(
            remote.url, info, "oauth", tokens, login.user_id, remote.label,
            remote.installation_id, remote.found, remote.client_secret,
        )

    async def _look(self, url: str, inside: bool, token: str | None) -> ServerInfo:
        async def bearer(_again: bool) -> str | None:
            return token

        try:
            return await self.connections.look(url, inside=inside, bearer=bearer if token else None)
        except SignInWanted:
            if token is None:
                raise
            raise RemoteError("The server did not accept that key.") from None

    async def _save(
        self,
        url: str,
        info: ServerInfo,
        auth: str,
        tokens: OAuthTokenSet | None,
        user_id: str | None,
        label: str | None,
        installation_id: str | None,
        found: Discovered | None = None,
        client_secret: str = "",
    ) -> dict[str, Any]:
        tokens = tokens or OAuthTokenSet(access_token="", refresh_token=None, expires_at_epoch=0.0)
        blob = encrypt(
            serialize_secret(tokens, client_secret=client_secret), await deps.data_key_for(user_id)
        )
        expires = (
            datetime.fromtimestamp(tokens.expires_at_epoch, tz=UTC).isoformat()
            if tokens.expires_at_epoch else None
        )
        if installation_id is not None:
            # It may have been disconnected while its person was signing in.
            await self._own(installation_id, user_id)
            await self.db.update_connector_installation(
                installation_id, scopes=list(tokens.scopes), token_expires_at=expires,
                needs_reconnect=False, last_refresh_error_code=None, secret_encrypted=blob,
            )
            await self.connections.drop(installation_id)
        else:
            installation_id = uuid.uuid4().hex[:12]
            await self.db.save_connector_installation(
                installation_id=installation_id, kind=KIND, label=label or info.name,
                auth_type="oauth", secret_encrypted=blob, created_at=_now(),
                scopes=list(tokens.scopes), token_expires_at=expires, user_id=user_id,
            )
        await self.db.save_mcp_server(
            installation_id, url=url, name=info.name, slug=slug_of(info.name), auth=auth,
            sign_in=found.to_json() if found else None, tools=info.tools, now=_now(),
        )
        inst = await self.db.get_connector_installation(installation_id, user_id)
        assert inst is not None
        return inst

    # ------------------------------------------------------ the person's view

    async def _own(
        self, installation_id: str, user_id: str | None
    ) -> tuple[dict[str, Any], RemoteConnector]:
        inst = await self.manager.get_installation(installation_id, user_id)
        connector = await connector_of(self.db, inst) if inst else None
        if inst is None or not isinstance(connector, RemoteConnector):
            raise ConnectorError("connector installation not found")
        return inst, connector

    async def tool_name(self, installation_id: str, user_id: str | None, tool: str) -> str:
        """A tool as the CLI knows it, `mcp__<key>__<tool>`."""
        inst, c = await self._own(installation_id, user_id)
        return c.tool_name(ConnectorInstallation.from_row(inst), tool)

    async def tools(self, installation_id: str, user_id: str | None) -> dict[str, Any]:
        """Every tool of it an Agent could have, and which are off."""
        _, c = await self._own(installation_id, user_id)
        return {
            "url": c.url,
            "tools": [
                {
                    "name": t["name"],
                    "title": t.get("title") or (t.get("annotations") or {}).get("title"),
                    "description": t.get("description") or "",
                    "reads": bool((t.get("annotations") or {}).get("readOnlyHint")),
                    "on": t["name"] not in c.server["off_tools"],
                }
                for t in c.server["tools"]
                if for_agents(t)
            ],
        }

    async def set_off(self, installation_id: str, off: list[str], user_id: str | None) -> None:
        _, c = await self._own(installation_id, user_id)
        # One that left the server's list stays off, in case it comes back.
        gone = set(c.server["off_tools"]) - {t["name"] for t in c.server["tools"]}
        known = {t["name"] for t in c.server["tools"]}
        await self.db.set_mcp_off_tools(installation_id, sorted((set(off) & known) | gone))

    async def check(self, installation_id: str, user_id: str | None) -> None:
        """Ask the server for its tools now, because the person asked."""
        inst, c = await self._own(installation_id, user_id)
        try:
            info = await self.connections.look(
                c.url, inside=c.inside, bearer=self._bearer(inst, c)
            )
        except SignInWanted as e:
            await self._signed_out(inst)
            raise ConnectorError(f"{inst['label']} has to be signed in again.") from e
        except RemoteError as e:
            raise ConnectorError(str(e)) from e
        await self.db.set_mcp_tools(installation_id, info.tools, _now())

    # -------------------------------------------------------- an Agent's use

    def _bearer(self, inst: dict[str, Any], c: RemoteConnector) -> Bearer | None:
        if c.server["auth"] == "none":
            return None

        async def bearer(again: bool) -> str | None:
            try:
                got = await self.manager.get_access_token(
                    inst["id"], inst.get("user_id"), force_refresh=again
                )
            except ConnectorError as e:
                # Sent without it, the server's own 401 says the rest.
                logger.info("custom connector %s: no token: %s", inst["id"], e)
                return None
            return got["access_token"]

        return bearer

    async def _signed_out(self, inst: dict[str, Any]) -> None:
        if not inst.get("needs_reconnect"):
            await self.manager.mark_needs_reconnect(
                inst["id"], "invalid_token", user_id=inst.get("user_id")
            )

    async def list_tools(
        self, installation_id: str, user_id: str | None, session_id: str
    ) -> list[dict[str, Any]]:
        """An Agent's tools. A server that is slow or down does not take them
        away: its kept list stands, and a call says what is wrong."""
        inst, c = await self._own(installation_id, user_id)
        tools = c.server["tools"]
        age = time.time() - datetime.fromisoformat(c.server["tools_at"]).timestamp()
        if age > LIST_FRESH_SECONDS and not inst.get("needs_reconnect"):
            try:
                async with asyncio.timeout(TURN_LIST_SECONDS):
                    tools = await self.connections.list(
                        installation_id, session_id, c, self._bearer(inst, c)
                    )
                await self.db.set_mcp_tools(installation_id, tools, _now())
            except SignInWanted:
                await self._signed_out(inst)
            except (RemoteError, TimeoutError) as e:
                logger.info("custom connector %s: using the kept tools: %s", installation_id, e)
        return offered(tools, c.server["off_tools"])

    async def call_tool(
        self,
        installation_id: str,
        user_id: str | None,
        session_id: str,
        name: str,
        arguments: dict[str, Any],
        progress: Callable[[float, float | None, str | None], Awaitable[None]] | None = None,
    ) -> tuple[dict[str, Any], CallToolResult]:
        """The tool as the server lists it, and what the call came to. Raises
        ConnectorError, in words for the model."""
        inst, c = await self._own(installation_id, user_id)
        if not await deps.account_active(inst.get("user_id")):
            raise ConnectorError("connector installation not found")
        tool = next((t for t in offered(c.server["tools"], c.server["off_tools"]) if t["name"] == name), None)
        if tool is None:
            raise ConnectorError(f"{inst['label']} has no tool {name!r}.")
        started, code = time.monotonic(), None
        try:
            return tool, await self.connections.call(
                installation_id, session_id, c, self._bearer(inst, c), name, arguments, progress
            )
        except SignInWanted as e:
            code = "invalid_token"
            await self._signed_out(inst)
            raise ConnectorError(
                f"{inst['label']} is signed out. Its person has to reconnect it on the "
                "Connectors page in Octopus."
            ) from e
        except RemoteError as e:
            code = "remote_error"
            raise ConnectorError(str(e)) from e
        finally:
            record(Event(
                kind="connector_call", session_id=session_id, ok=code is None, error_code=code,
                duration_ms=(time.monotonic() - started) * 1000,
                detail={"installation_id": installation_id},
            ))

    async def close(self) -> None:
        await self.connections.close()


_remote: RemoteConnectors | None = None


def set_remote(remote: RemoteConnectors | None) -> None:
    global _remote
    _remote = remote


def get_remote() -> RemoteConnectors:
    if _remote is None:
        raise ConnectorError("connectors are not initialized")
    return _remote


def text_of(structured: Any) -> str:
    return json.dumps(structured, ensure_ascii=False, indent=2)
