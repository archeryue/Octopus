"""How a remote MCP server is signed in to, read from the server itself
(mcp-apps-host.md §3).

The MCP authorization spec, as a client: the server's protected-resource
metadata names its authorization server, whose own metadata says where to send
the person and how Octopus may introduce itself. `Discovered` is that, ready to
store; `DiscoveredOAuth` is it as a provider, so the login manager and the
token refresh that every Connector uses need to know nothing new.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx2
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    issuers_match,
)
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
from mcp.shared.auth_utils import check_resource_allowed, resource_url_from_server_url
from pydantic import ValidationError

from ..oauth_providers import OAuthTokenSet
from .egress import AddressRefused, check_url, client
from .oauth import ConnectorRefreshError, ConnectorRevokeError, refresh_body

logger = logging.getLogger(__name__)

# Octopus's client-id metadata document: this path at its own address *is* its
# client id, for a server that takes one (mcp-apps-host.md §3).
CLIENT_DOCUMENT_PATH = "/oauth/client.json"
REDIRECT_PATH = "/api/connectors/oauth/callback"
# A metadata document or a token is small. A bigger answer is not one.
MAX_ANSWER_BYTES = 256 * 1024


class DiscoveryError(Exception):
    """The server's sign-in cannot be used, in words for the person adding it."""


@dataclass(frozen=True)
class Discovered:
    """A server's sign-in. Nothing here is secret."""

    issuer: str
    authorize_url: str
    token_url: str
    resource: str | None = None
    scopes: tuple[str, ...] = ()
    revoke_url: str | None = None
    register_url: str | None = None
    takes_document: bool = False
    names_issuer: bool = False
    # Whether the token endpoint takes a client with no secret.
    token_auth: tuple[str, ...] = ()
    # Filled in once Octopus has introduced itself.
    client_id: str = ""
    client_auth: str = "none"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Discovered:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        for k in ("scopes", "token_auth"):
            known[k] = tuple(known.get(k) or ())
        return cls(**known)


def client_document(origin: str) -> dict[str, Any]:
    """Octopus, as an OAuth client introduces itself: the same in the document
    at its own address and in a registration. Nothing in it is about an account."""
    return {
        "client_name": "Octopus",
        "client_uri": origin,
        "logo_uri": f"{origin}/apple-touch-icon.png",
        "redirect_uris": [f"{origin}{REDIRECT_PATH}"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


@dataclass(frozen=True)
class Answer:
    """An answer read whole, with its compression already undone."""

    status_code: int
    content: bytes

    def object(self) -> dict[str, Any]:
        try:
            body = json.loads(self.content)
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}


async def _ask(http: httpx2.AsyncClient, method: str, url: str, **kw: Any) -> Answer:
    """One request, its answer read whole and no larger than a document is."""
    async with http.stream(method, url, **kw) as r:
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body += chunk
            if len(body) > MAX_ANSWER_BYTES:
                raise DiscoveryError(f"{urlsplit(url).hostname} sent an answer too large to be one.")
        return Answer(r.status_code, bytes(body))


async def _first[T](
    http: httpx2.AsyncClient, urls: list[str], parse: Callable[[bytes], T]
) -> T | None:
    """The first of `urls` that answers with one, or None when each answered and
    none did. One that could not be asked is not a no: without it the server's
    sign-in would be taken for absent, and the Connector added without one."""
    unasked: httpx2.HTTPError | None = None
    for url in urls:
        try:
            r = await _ask(http, "GET", url, headers={"Accept": "application/json"})
        except httpx2.HTTPError as e:
            unasked = e
            continue
        if r.status_code == 200:
            try:
                return parse(r.content)
            except ValidationError:
                continue
        if r.status_code >= 500:
            unasked = httpx2.HTTPError(f"HTTP {r.status_code}")
    if unasked is not None:
        host = urlsplit(urls[0]).hostname
        logger.warning("sign-in discovery at %s: %s: %s", host, type(unasked).__name__, unasked)
        raise DiscoveryError(f"{host} did not say whether it has a sign-in. Try again.") from unasked
    return None


async def discover(
    url: str, *, inside: bool, challenged: bool, metadata_url: str | None = None
) -> Discovered | None:
    """The sign-in of the server at `url`, or None when it has none.

    `challenged` is whether the server asked for one (a 401); `metadata_url` is
    what that answer pointed at. A server that answers anyone may still have a
    sign-in, which its own metadata then names. Only a challenged one is looked
    up the older way, at the root of its own address, where a server that has no
    sign-in may have something else.
    """
    async with client(inside=inside) as http:
        resource = await _first(
            http,
            build_protected_resource_metadata_discovery_urls(metadata_url, url),
            ProtectedResourceMetadata.model_validate_json,
        )
        issuer: str | None = None
        if resource is not None:
            if not check_resource_allowed(
                requested_resource=resource_url_from_server_url(url),
                configured_resource=str(resource.resource),
            ):
                raise DiscoveryError(
                    "Its sign-in is for a different server "
                    f"({urlsplit(str(resource.resource)).hostname})."
                )
            if resource.authorization_servers:
                issuer = str(resource.authorization_servers[0])
        if issuer is None and not challenged:
            return None
        meta = await _first(
            http,
            build_oauth_authorization_server_metadata_discovery_urls(issuer, url),
            OAuthMetadata.model_validate_json,
        )
    if meta is None:
        if issuer is None:
            return None
        raise DiscoveryError(
            f"Its sign-in service ({urlsplit(issuer).hostname}) did not say how to use it."
        )
    if issuer is not None and not issuers_match(str(meta.issuer), issuer):
        raise DiscoveryError("Its sign-in service gives a different name for itself.")
    methods = meta.code_challenge_methods_supported
    if methods is not None and "S256" not in methods:
        raise DiscoveryError("Its sign-in service does not support a secure sign-in (PKCE).")
    try:
        for endpoint in (
            meta.authorization_endpoint, meta.token_endpoint,
            meta.registration_endpoint, meta.revocation_endpoint,
        ):
            if endpoint is not None:
                check_url(str(endpoint), inside=inside)
    except AddressRefused as e:
        raise DiscoveryError(f"Its sign-in service gives an address Octopus will not use. {e}") from e
    scopes = resource.scopes_supported if resource and resource.scopes_supported else []
    if (
        scopes
        and "offline_access" in (meta.scopes_supported or [])
        and "offline_access" not in scopes
    ):
        # Without it some services give no refresh token, and the person would
        # be asked to sign in again within the hour.
        scopes = [*scopes, "offline_access"]
    return Discovered(
        issuer=str(meta.issuer),
        authorize_url=str(meta.authorization_endpoint),
        token_url=str(meta.token_endpoint),
        resource=str(resource.resource) if resource else None,
        scopes=tuple(scopes),
        revoke_url=str(meta.revocation_endpoint) if meta.revocation_endpoint else None,
        register_url=str(meta.registration_endpoint) if meta.registration_endpoint else None,
        takes_document=bool(meta.client_id_metadata_document_supported),
        names_issuer=bool(meta.authorization_response_iss_parameter_supported),
        token_auth=tuple(meta.token_endpoint_auth_methods_supported or ()),
    )


def _secret_auth(found: Discovered) -> str:
    """How a client with a secret shows it, of the ways this service takes. The
    RFC 8414 default, when it names none, is the Authorization header."""
    if not found.token_auth or "client_secret_basic" in found.token_auth:
        return "client_secret_basic"
    return "client_secret_post"


async def introduce(
    found: Discovered,
    *,
    origin: str,
    inside: bool,
    given: tuple[str, str] | None = None,
) -> tuple[Discovered, str] | None:
    """`found` with a client id in it, and that client's secret ("" for none),
    or None when a person has to make one at the service by hand.

    What a person made wins. Otherwise the order is the spec's: Octopus's own
    document, if the service takes one and Octopus has an address it can read
    it at; then registration.
    """
    if given is not None and given[0]:
        client_id, secret = given
        how = _secret_auth(found) if secret else "none"
        return _with(found, client_id, how), secret
    if found.takes_document and origin.startswith("https://"):
        return _with(found, f"{origin}{CLIENT_DOCUMENT_PATH}", "none"), ""
    if found.register_url is None:
        return None
    asked = _secret_auth(found) if found.token_auth and "none" not in found.token_auth else "none"
    body = {**client_document(origin), "token_endpoint_auth_method": asked}
    if found.scopes:
        body["scope"] = " ".join(found.scopes)
    try:
        async with client(inside=inside) as http:
            r = await _ask(http, "POST", found.register_url, json=body)
    except httpx2.HTTPError as e:
        raise DiscoveryError("Its sign-in service could not be reached.") from e
    if r.status_code in (401, 403):
        # It registers only those it already knows.
        return None
    answer = r.object()
    registered = answer.get("client_id")
    if r.status_code not in (200, 201) or not isinstance(registered, str) or not registered:
        raise DiscoveryError(f"Its sign-in service did not accept Octopus ({_reason(r, answer)}).")
    secret = str(answer.get("client_secret") or "")
    how = str(answer.get("token_endpoint_auth_method") or asked)
    if not secret:
        how = "none"
    elif how not in ("client_secret_basic", "client_secret_post"):
        how = _secret_auth(found)
    return _with(found, registered, how), secret


def _with(found: Discovered, client_id: str, client_auth: str) -> Discovered:
    return Discovered(**{**asdict(found), "client_id": client_id, "client_auth": client_auth})


def _reason(r: Answer, body: dict[str, Any]) -> str:
    said = body.get("error_description") or body.get("error")
    return str(said)[:200] if said else f"HTTP {r.status_code}"


@dataclass
class DiscoveredOAuth:
    """`ConnectorOAuthProvider` for one server's own sign-in."""

    found: Discovered
    inside: bool
    kind: str = "mcp"
    pkce: bool = True
    default_scopes: list[str] = field(init=False)
    authorize_url: str = field(init=False)
    token_url: str = field(init=False)

    def __post_init__(self) -> None:
        self.default_scopes = list(self.found.scopes)
        self.authorize_url = self.found.authorize_url
        self.token_url = self.found.token_url

    def build_authorize_url(
        self, *, client_id: str, redirect_uri: str, code_challenge: str | None, state: str
    ) -> str:
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
            "code_challenge": code_challenge or "",
            "code_challenge_method": "S256",
        }
        if self.default_scopes:
            params["scope"] = " ".join(self.default_scopes)
        if "offline_access" in self.default_scopes:
            params["prompt"] = "consent"
        if self.found.resource:
            params["resource"] = self.found.resource
        sep = "&" if "?" in self.authorize_url else "?"
        return f"{self.authorize_url}{sep}{urlencode(params)}"

    def check_issuer(self, iss: str | None) -> None:
        """RFC 9207: the answer came from the service the person was sent to."""
        if iss is None and not self.found.names_issuer:
            return
        if iss is None or not issuers_match(iss, self.found.issuer):
            raise DiscoveryError("The answer came from a different sign-in service.")

    async def _post(
        self, url: str, data: dict[str, str], client_id: str, client_secret: str
    ) -> Answer:
        headers = {"Accept": "application/json"}
        if self.found.client_auth == "client_secret_basic" and client_secret:
            pair = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        else:
            data = {**data, "client_id": client_id}
            if client_secret:
                data["client_secret"] = client_secret
        async with client(inside=self.inside) as http:
            return await _ask(http, "POST", url, data=data, headers=headers)

    def _resource(self) -> dict[str, str]:
        return {"resource": self.found.resource} if self.found.resource else {}

    async def exchange_code(
        self, *, client_id: str, client_secret: str, code: str, redirect_uri: str,
        code_verifier: str | None, state: str,
    ) -> OAuthTokenSet:
        r = await self._post(
            self.token_url,
            {
                "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "code_verifier": code_verifier or "", **self._resource(),
            },
            client_id, client_secret,
        )
        body = r.object()
        if r.status_code != 200 or not body.get("access_token"):
            raise DiscoveryError(f"The sign-in was not completed ({_reason(r, body)}).")
        return self._tokens(body)

    async def refresh(
        self, *, client_id: str, client_secret: str, refresh_token: str
    ) -> OAuthTokenSet:
        try:
            r = await self._post(
                self.token_url,
                {"grant_type": "refresh_token", "refresh_token": refresh_token, **self._resource()},
                client_id, client_secret,
            )
        except (httpx2.HTTPError, DiscoveryError) as e:
            raise ConnectorRefreshError(
                f"refresh request failed: {e}", code="network_error", revoked=False
            ) from e
        tokens = self._tokens(refresh_body(r.status_code, r.content))
        tokens.refresh_token = tokens.refresh_token or refresh_token
        return tokens

    async def revoke(self, *, client_id: str, client_secret: str, token_set: OAuthTokenSet) -> None:
        if not self.found.revoke_url:
            raise NotImplementedError
        try:
            r = await self._post(
                self.found.revoke_url,
                {"token": token_set.refresh_token or token_set.access_token},
                client_id, client_secret,
            )
        except httpx2.HTTPError as e:
            raise ConnectorRevokeError(f"revoke request failed: {e}") from e
        if not 200 <= r.status_code < 300:
            raise ConnectorRevokeError(f"revoke answered HTTP {r.status_code}")

    def _tokens(self, body: dict[str, Any]) -> OAuthTokenSet:
        try:
            lasts = int(body.get("expires_in") or 0)
        except (TypeError, ValueError):
            lasts = 0
        scope = body.get("scope")
        return OAuthTokenSet(
            access_token=str(body["access_token"]),
            refresh_token=body.get("refresh_token") or None,
            expires_at_epoch=time.time() + lasts if lasts > 0 else 0.0,
            scopes=scope.split() if isinstance(scope, str) else list(self.default_scopes),
            token_type="Bearer",
        )
