"""ConnectorManager — business logic over the connector DB layer
(connectors.md §5.5). Mirrors AgentManager: routes wrap a singleton, errors
surface as ConnectorError → HTTP 400/404.

Owns the OAuth-token lifecycle: encrypt-at-rest, dedup upsert on
(kind, external account), and server-side refresh-on-near-expiry guarded by a
per-installation lock so concurrent MCP subprocesses refresh exactly once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from .config import settings
from .connectors.base import (
    ActionError,
    ConnectorBase,
    ConnectorInstallation,
    valid_credential_url,
)
from .connectors.custom import CustomConnector, resolve_connector
from .connectors.oauth import ConnectorRefreshError
from .connectors.registry import all_connectors, get_connector
from .crypto import decrypt, encrypt, master_key
from .database import Database
from .monitor import Event as _MonEvent
from .monitor import record as _mon_record
from .oauth_providers import OAuthTokenSet

logger = logging.getLogger(__name__)

# Slugs reserved by routes / built-ins; a custom kind can't take these.
_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_RESERVED_KINDS = {"oauth", "catalog", "custom", "install", "actions"}

# Refresh when the access token expires within this window.
_REFRESH_SKEW_SECONDS = 300


class ConnectorError(Exception):
    """Connector business-rule violation; routes map this to 400/404."""


class ConnectorUnavailable(ConnectorError):
    """The provider could not be reached or answered with a transient error
    (network, timeout, 429, 5xx). The installation is still good; the caller
    should try again (multi-tenancy-gaps.md C7). Routes answer 503."""


def _serialize_token_set(ts: OAuthTokenSet) -> str:
    return json.dumps(
        {
            "access_token": ts.access_token,
            "refresh_token": ts.refresh_token,
            "expires_at_epoch": ts.expires_at_epoch,
            "scopes": list(ts.scopes),
            "token_type": ts.token_type,
        },
        separators=(",", ":"),
    )


def _deserialize_token_set(blob: str) -> OAuthTokenSet:
    d = json.loads(blob)
    return OAuthTokenSet(
        access_token=d["access_token"],
        refresh_token=d.get("refresh_token"),
        expires_at_epoch=float(d.get("expires_at_epoch") or 0.0),
        scopes=list(d.get("scopes") or []),
        token_type=d.get("token_type") or "Bearer",
    )


def _expires_iso(epoch: float) -> str | None:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _env_client_creds(kind: str) -> tuple[str, str] | None:
    """OAuth client creds for a kind from env (the fallback when nothing is
    set in-app): OCTOPUS_<KIND>_OAUTH_CLIENT_ID / _SECRET."""
    cid = getattr(settings, f"{kind}_oauth_client_id", None)
    csec = getattr(settings, f"{kind}_oauth_client_secret", None)
    return (cid, csec) if cid and csec else None


class ConnectorManager:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, kind: str):
        """A connector by kind — built-in (code) or custom (DB), else None."""
        return await resolve_connector(self.db, kind)

    # --- custom (user-defined) connector definitions ---------------------

    async def create_custom_connector(
        self,
        *,
        kind: str,
        display_name: str,
        authorize_url: str,
        token_url: str,
        scopes: list[str],
        pkce: bool,
        api_base: str,
        client_id: str,
        client_secret: str,
        revoke_url: str | None = None,
    ) -> dict[str, Any]:
        kind = (kind or "").strip().lower()
        if not _KIND_RE.match(kind) or kind in _RESERVED_KINDS:
            raise ConnectorError(
                "kind must be a slug (lowercase letters, digits, - or _) and "
                "not a reserved word"
            )
        if get_connector(kind) is not None:
            raise ConnectorError(f"{kind!r} is a built-in connector")
        if await self.db.get_custom_connector(kind) is not None:
            raise ConnectorError(f"a custom connector {kind!r} already exists")
        now = datetime.now(UTC).isoformat()
        await self.db.save_custom_connector(
            kind=kind,
            display_name=display_name.strip() or kind,
            authorize_url=authorize_url.strip(),
            token_url=token_url.strip(),
            scopes=list(scopes),
            pkce=bool(pkce),
            api_base=api_base.strip(),
            now=now,
            revoke_url=(revoke_url or "").strip() or None,
        )
        # Client creds reuse the in-app config store (same as built-ins).
        await self.set_client_creds(kind, client_id, client_secret)
        row = await self.db.get_custom_connector(kind)
        assert row is not None
        return row

    async def delete_custom_connector(self, kind: str) -> None:
        if await self.db.get_custom_connector(kind) is None:
            raise ConnectorError("custom connector not found")
        # Tear down everything tied to the kind so nothing is orphaned.
        await self.db.delete_connector_installations_by_kind(kind)
        await self.db.delete_connector_oauth_client(kind)
        await self.db.delete_custom_connector(kind)

    # --- OAuth client credentials (in-app config, DB-first then env) ------

    async def resolve_client_creds(self, kind: str) -> tuple[str, str] | None:
        """Effective (client_id, client_secret) for a kind: the in-app DB row
        wins, else the env fallback, else None (→ catalog shows unavailable).

        Keyed with the **master key**, not a user's DEK and no longer the
        install token: an OAuth client is this box's registration with the
        provider, which is why it has an env fallback at all
        (multi-tenancy.md §4).
        """
        row = await self.db.get_connector_oauth_client(kind)
        if row and row["client_id"] and row["client_secret_encrypted"]:
            return row["client_id"], decrypt(
                row["client_secret_encrypted"], master_key()
            )
        return _env_client_creds(kind)

    async def set_client_creds(
        self, kind: str, client_id: str, client_secret: str
    ) -> None:
        connector = await resolve_connector(self.db, kind)
        if connector is None:
            raise ConnectorError(f"unknown connector kind: {kind}")
        if connector.auth != "oauth":
            raise ConnectorError(f"{kind} has no OAuth client: it connects with typed credentials")
        now = datetime.now(UTC).isoformat()
        await self.db.set_connector_oauth_client(
            kind, client_id, encrypt(client_secret, master_key()), now
        )

    async def clear_client_creds(self, kind: str) -> bool:
        return await self.db.delete_connector_oauth_client(kind)

    async def client_config(self, kind: str, public_base: str) -> dict[str, Any]:
        """Non-secret view of a kind's OAuth client config for the UI: whether
        it's configured, the client_id, the source, and the redirect URI to
        register with the provider. `public_base` is derived from the caller's
        request so a browser-only user behind a tunnel gets the right URI."""
        if await resolve_connector(self.db, kind) is None:
            raise ConnectorError(f"unknown connector kind: {kind}")
        row = await self.db.get_connector_oauth_client(kind)
        client_id: str | None
        source: str | None
        if row and row["client_id"]:
            client_id, source = row["client_id"], "db"
        else:
            env = _env_client_creds(kind)
            client_id, source = (env[0], "env") if env else (None, None)
        return {
            "kind": kind,
            "configured": client_id is not None,
            "client_id": client_id,
            "source": source,
            "redirect_uri": f"{public_base}/api/connectors/oauth/callback",
        }

    # --- catalog + installations -----------------------------------------

    async def catalog(self) -> list[dict[str, Any]]:
        connectors = list(all_connectors()) + [
            CustomConnector(row) for row in await self.db.list_custom_connectors()
        ]
        out: list[dict[str, Any]] = []
        for c in connectors:
            out.append(
                {
                    "kind": c.kind,
                    "display_name": c.display_name,
                    "category": c.category,
                    "allows_multiple": c.allows_multiple,
                    # A `fields` kind needs nothing install-wide: each
                    # installation brings its own credentials.
                    "available": c.auth == "fields"
                    or (await self.resolve_client_creds(c.kind)) is not None,
                    "auth": c.auth,
                    "credential_fields": [
                        {
                            "name": f.name,
                            "label": f.label,
                            "secret": f.secret,
                            "default": f.default,
                            "url": f.url,
                            "help": f.help,
                        }
                        for f in c.credential_fields
                    ],
                    "actions": [
                        {"name": a.name, "description": a.description, "confirm": a.confirm}
                        for a in c.actions
                    ],
                    "scopes": list(getattr(getattr(c, "oauth", None), "default_scopes", [])),
                    "custom": getattr(c, "is_custom", False),
                    "setup_url": getattr(c, "setup_url", "") or None,
                    "setup_steps": list(getattr(c, "setup_steps", [])),
                }
            )
        return out

    async def list_installations(
        self, user_id: str | None
    ) -> list[dict[str, Any]]:
        """This account's connected accounts. An installation *is* somebody's
        access to a third-party account, so this is the per-account half of a
        connector (multi-tenancy.md §5)."""
        return await self.db.load_connector_installations(user_id=user_id)

    async def get_installation(
        self, installation_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        return await self.db.get_connector_installation(installation_id, user_id)

    async def complete_install(
        self,
        *,
        kind: str,
        token_set: OAuthTokenSet,
        requested_label: str | None = None,
        user_id: str | None,
    ) -> dict[str, Any]:
        """Persist a freshly-authorized installation, upserting on the
        provider account so re-auth of the same account overwrites.

        `user_id` comes from the pending login the *authenticated* `oauth/start`
        created, because the provider's redirect carries no bearer of ours
        (multi-tenancy.md §5). The upsert is scoped to it too: two accounts
        connecting the same GitHub account get one installation each, since the
        tokens are separately theirs.
        """
        connector = await resolve_connector(self.db, kind)
        if connector is None:
            raise ConnectorError(f"unknown connector kind: {kind}")
        external_id, identity_label = await connector.fetch_external_identity(
            token_set
        )
        label = requested_label or identity_label
        from . import deps

        secret_key = await deps.data_key_for(user_id)
        blob = encrypt(_serialize_token_set(token_set), secret_key)
        token_expires_at = _expires_iso(token_set.expires_at_epoch)

        existing = (
            await self.db.get_connector_installation_by_account(
                kind, external_id, user_id
            )
            if external_id
            else None
        )
        if existing is not None:
            iid = existing["id"]
            await self.db.update_connector_installation(
                iid,
                label=label,
                scopes=list(token_set.scopes),
                token_expires_at=token_expires_at,
                needs_reconnect=False,
                last_refresh_error_code=None,
                secret_encrypted=blob,
            )
        else:
            iid = uuid.uuid4().hex[:12]
            await self.db.save_connector_installation(
                installation_id=iid,
                kind=kind,
                label=label,
                auth_type="oauth",
                secret_encrypted=blob,
                created_at=datetime.now(UTC).isoformat(),
                external_account_id=external_id or None,
                scopes=list(token_set.scopes),
                token_expires_at=token_expires_at,
                user_id=user_id,
            )
        inst = await self.db.get_connector_installation(iid, user_id=user_id)
        assert inst is not None
        return inst

    async def update_installation(
        self, installation_id: str, user_id: str | None, **fields: Any
    ) -> dict[str, Any]:
        if await self.db.get_connector_installation(installation_id, user_id) is None:
            raise ConnectorError("connector installation not found")
        await self.db.update_connector_installation(installation_id, **fields)
        updated = await self.db.get_connector_installation(installation_id, user_id=user_id)
        assert updated is not None
        return updated

    async def delete_installation(
        self, installation_id: str, user_id: str | None
    ) -> bool | None:
        """Disconnect: withdraw the grant at the provider, then forget it here.

        Returns whether the provider revoked it — True, False (it failed; the
        installation is removed regardless, and the user should remove the
        access in their provider account), or None (this kind has no
        revocation endpoint). Deleting locally only used to leave the refresh
        token valid at Google indefinitely (multi-tenancy-gaps.md C6).
        """
        # Resolved within the account first: a DELETE straight to the id would
        # remove anybody's, and report the same success either way.
        inst = await self.db.get_connector_installation(installation_id, user_id)
        if inst is None:
            raise ConnectorError("connector installation not found")
        revoked = await self._revoke(inst)
        if not await self.db.delete_connector_installation(installation_id):
            raise ConnectorError("connector installation not found")
        return revoked

    async def _revoke(self, inst: dict[str, Any]) -> bool | None:
        connector = await resolve_connector(self.db, inst["kind"])
        provider = getattr(connector, "oauth", None)
        revoke = getattr(provider, "revoke", None)
        if revoke is None:
            return None
        creds = await self.resolve_client_creds(inst["kind"])
        from . import deps

        try:
            blob = await self.db.get_connector_secret(inst["id"])
            if blob is None or creds is None:
                return False
            ts = _deserialize_token_set(decrypt(blob, await deps.data_key_for(inst.get("user_id"))))
            await revoke(client_id=creds[0], client_secret=creds[1], token_set=ts)
        except NotImplementedError:
            return None
        except Exception as e:
            logger.warning("connector %s: revoke at the provider failed: %s", inst["id"], e)
            _mon_record(_MonEvent(kind="connector_revoke", ok=False, error_code=type(e).__name__,
                                  detail={"installation_id": inst["id"]}))
            return False
        _mon_record(_MonEvent(kind="connector_revoke", ok=True, detail={"installation_id": inst["id"]}))
        return True

    async def mark_needs_reconnect(
        self,
        installation_id: str,
        error_code: str = "invalid_grant",
        *, user_id: str | None,
    ) -> None:
        if await self.db.get_connector_installation(installation_id, user_id) is None:
            raise ConnectorError("connector installation not found")
        await self.db.update_connector_installation(
            installation_id, needs_reconnect=True, last_refresh_error_code=error_code
        )
        # The other half of the Gmail case (§9 G0): the app knew the connector
        # was broken, but nothing counted how long it stayed that way.
        _mon_record(_MonEvent(
            kind="connector_reconnect_needed",
            ok=False,
            error_code=error_code,
            detail={"installation_id": installation_id},
        ))

    # --- installations authenticated by typed fields ---------------------
    # (endlexapi-connector.md §3). Stored where an OAuth token set goes, as one
    # JSON blob under the owner's data key; only an action handler, in this
    # process, ever sees them decrypted.

    async def _fields_connector(self, kind: str) -> ConnectorBase:
        connector = await resolve_connector(self.db, kind)
        if connector is None:
            raise ConnectorError(f"unknown connector kind: {kind}")
        if connector.auth != "fields":
            raise ConnectorError(f"{kind} connects by signing in, not with typed credentials")
        return connector

    def _clean_fields(
        self,
        connector: ConnectorBase,
        given: dict[str, str],
        previous: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """The kind's fields, validated: every declared one present (a field
        left empty on an update keeps its stored value — a secret is never sent
        back to the form to be resubmitted), URLs safe to send a credential to,
        and nothing undeclared."""
        declared = {f.name: f for f in connector.credential_fields}
        unknown = set(given) - set(declared)
        if unknown:
            raise ConnectorError(f"unexpected field(s): {', '.join(sorted(unknown))}")
        out: dict[str, str] = {}
        for name, f in declared.items():
            value = str(given.get(name) or "").strip()
            if not value and previous is not None:
                value = previous.get(name, "")
            if not value and f.default and not f.secret:
                value = f.default
            if not value:
                raise ConnectorError(f"{f.label} is required")
            if f.url:
                if not valid_credential_url(value):
                    raise ConnectorError(
                        f"{f.label} must be an https:// URL (or http:// on this machine)"
                    )
                value = value.rstrip("/")
            out[name] = value
        return out

    async def _verify(self, connector: ConnectorBase, fields: dict[str, str]) -> tuple[str, str]:
        try:
            return await connector.verify_credentials(fields)
        except ActionError as e:
            raise ConnectorError(f"could not verify the credentials: {e.message}") from e

    async def install_fields(
        self,
        *,
        kind: str,
        fields: dict[str, str],
        label: str | None,
        user_id: str | None,
    ) -> dict[str, Any]:
        """Check the values against the service, then store them. The same
        credentials installed again update the existing installation (the
        dedup key is the kind's external id), as re-authorizing does for OAuth.
        """
        connector = await self._fields_connector(kind)
        clean = self._clean_fields(connector, fields)
        external_id, identity_label = await self._verify(connector, clean)
        from . import deps

        blob = encrypt(json.dumps(clean, separators=(",", ":")), await deps.data_key_for(user_id))
        existing = (
            await self.db.get_connector_installation_by_account(kind, external_id, user_id)
            if external_id
            else None
        )
        if existing is not None:
            iid = existing["id"]
            await self.db.update_connector_installation(
                iid,
                label=(label or "").strip() or existing["label"],
                needs_reconnect=False,
                last_refresh_error_code=None,
                secret_encrypted=blob,
            )
        else:
            iid = uuid.uuid4().hex[:12]
            await self.db.save_connector_installation(
                installation_id=iid,
                kind=kind,
                label=(label or "").strip() or identity_label,
                auth_type="api_key",
                secret_encrypted=blob,
                created_at=datetime.now(UTC).isoformat(),
                external_account_id=external_id or None,
                user_id=user_id,
            )
        inst = await self.db.get_connector_installation(iid, user_id=user_id)
        assert inst is not None
        return inst

    async def update_fields(
        self, installation_id: str, fields: dict[str, str], user_id: str | None
    ) -> dict[str, Any]:
        """Replace an installation's values — a rotated service token — after
        the same check. A field left empty keeps its stored value."""
        inst = await self.db.get_connector_installation(installation_id, user_id)
        if inst is None:
            raise ConnectorError("connector installation not found")
        connector = await self._fields_connector(inst["kind"])
        previous = await self.get_fields(installation_id, user_id)
        clean = self._clean_fields(connector, fields, previous)
        external_id, _ = await self._verify(connector, clean)
        from . import deps

        other = (
            await self.db.get_connector_installation_by_account(
                inst["kind"], external_id, user_id
            )
            if external_id
            else None
        )
        if other is not None and other["id"] != installation_id:
            raise ConnectorError(
                f"these credentials are already installed as {other['label']!r}"
            )
        await self.db.update_connector_installation(
            installation_id,
            external_account_id=external_id or None,
            needs_reconnect=False,
            last_refresh_error_code=None,
            secret_encrypted=encrypt(
                json.dumps(clean, separators=(",", ":")),
                await deps.data_key_for(inst.get("user_id")),
            ),
        )
        updated = await self.db.get_connector_installation(installation_id, user_id)
        assert updated is not None
        return updated

    async def get_fields(
        self, installation_id: str, user_id: str | None
    ) -> dict[str, str]:
        """An installation's decrypted values, for an action handler in this
        process. Never returned over the wire."""
        inst = await self.db.get_connector_installation(installation_id, user_id)
        if inst is None:
            raise ConnectorError("connector installation not found")
        if inst.get("auth_type") != "api_key":
            raise ConnectorError("this installation has no typed credentials")
        from . import deps

        if not await deps.account_active(inst.get("user_id")):
            raise ConnectorError("connector installation not found")
        blob = await self.db.get_connector_secret(installation_id)
        if blob is None:
            raise ConnectorError("connector secret missing")
        return json.loads(decrypt(blob, await deps.data_key_for(inst.get("user_id"))))

    def public_fields(self, connector: ConnectorBase, fields: dict[str, str]) -> dict[str, str]:
        """The non-secret values, to prefill the form when credentials are
        replaced."""
        return {
            f.name: fields.get(f.name, "")
            for f in connector.credential_fields
            if not f.secret
        }

    # --- token access (the internal /token route) ------------------------

    def _lock(self, installation_id: str) -> asyncio.Lock:
        lock = self._locks.get(installation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[installation_id] = lock
        return lock

    async def get_access_token(
        self, installation_id: str, user_id: str | None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """Return {access_token, expires_at_epoch, api_base}, refreshing
        server-side if near expiry. On refresh failure marks needs_reconnect
        and raises. `api_base` is the custom kind's API, so the generic tool
        learns where it may call from the call's own installation rather than
        from a process environment (multi-tenancy-gaps.md C2).

        The secret is keyed to the installation's *owner*, read off the row —
        so a background caller decrypts the same blob a request does
        (multi-tenancy.md §4).
        """
        inst = await self.db.get_connector_installation(installation_id, user_id)
        if inst is None:
            raise ConnectorError("connector installation not found")
        if inst.get("auth_type") == "api_key":
            # Typed credentials never leave the host: only an action handler
            # uses them (endlexapi-connector.md §3).
            raise ConnectorError("this connector has no access token; it runs actions")

        from . import deps

        # A disabled account's connectors stay installed but hand out nothing
        # (multi-tenancy-gaps.md C5) — not even a refresh.
        if not await deps.account_active(inst.get("user_id")):
            raise ConnectorError("connector installation not found")

        secret_key = await deps.data_key_for(inst.get("user_id"))
        connector = await resolve_connector(self.db, inst["kind"])
        async with self._lock(installation_id):
            blob = await self.db.get_connector_secret(installation_id)
            if blob is None:
                raise ConnectorError("connector secret missing")
            ts = _deserialize_token_set(decrypt(blob, secret_key))

            near_expiry = (
                ts.expires_at_epoch
                and ts.expires_at_epoch - time.time() < _REFRESH_SKEW_SECONDS
            )
            # `force_refresh`: a tool's call was answered 401 with this token,
            # so it is refreshed once before anyone concludes the grant is gone.
            if (near_expiry or force_refresh) and ts.refresh_token:
                provider = getattr(connector, "oauth", None)
                if provider is None:
                    raise ConnectorError(f"no provider for kind {inst['kind']!r}")
                creds = await self.resolve_client_creds(inst["kind"])
                if creds is None:
                    raise ConnectorError(
                        f"{inst['kind']} OAuth client is not configured"
                    )
                try:
                    new_ts = await provider.refresh(
                        client_id=creds[0],
                        client_secret=creds[1],
                        refresh_token=ts.refresh_token,
                    )
                except ConnectorRefreshError as e:
                    _mon_record(_MonEvent(
                        kind="connector_refresh", ok=False, error_code=e.code,
                        detail={"installation_id": installation_id, "revoked": e.revoked},
                    ))
                    if not e.revoked:
                        # A Google 503 or a timeout is not the user revoking
                        # access: leave the installation alone and let the
                        # caller retry (C7). It used to flip needs_reconnect.
                        raise ConnectorUnavailable(
                            f"{inst['kind']} is temporarily unavailable ({e.code}); try again shortly"
                        ) from e
                    await self.db.update_connector_installation(
                        installation_id,
                        needs_reconnect=True,
                        last_refresh_error_code=e.code,
                    )
                    raise ConnectorError(f"token refresh failed: {e.code}") from e
                except Exception as e:
                    # Anything a provider raises that is not a classified
                    # failure is not evidence the grant is gone: transient.
                    _mon_record(_MonEvent(
                        kind="connector_refresh", ok=False, error_code=type(e).__name__,
                        detail={"installation_id": installation_id, "revoked": False},
                    ))
                    raise ConnectorUnavailable(
                        f"{inst['kind']} refresh failed unexpectedly; try again shortly"
                    ) from e
                # Providers may omit the refresh token when the old one stands.
                if new_ts.refresh_token is None:
                    new_ts.refresh_token = ts.refresh_token
                ts = new_ts
                await self.db.update_connector_installation(
                    installation_id,
                    secret_encrypted=encrypt(_serialize_token_set(ts), secret_key),
                    token_expires_at=_expires_iso(ts.expires_at_epoch),
                    needs_reconnect=False,
                    last_refresh_error_code=None,
                )

            return {
                "access_token": ts.access_token,
                "expires_at_epoch": ts.expires_at_epoch,
                "api_base": connector.api_base if connector is not None else None,
            }

    # --- agent-scoped enablement -----------------------------------------

    async def get_agent_connector_ids(self, agent_id: str) -> list[str]:
        return await self.db.get_agent_connector_ids(agent_id)

    async def set_agent_connector(
        self,
        agent_id: str,
        installation_id: str,
        enabled: bool,
        user_id: str | None,
    ) -> None:
        if await self.db.get_connector_installation(installation_id, user_id) is None:
            raise ConnectorError("connector installation not found")
        await self.db.set_agent_connector(agent_id, installation_id, enabled)

    async def replace_agent_connectors(
        self,
        agent_id: str,
        installation_ids: list[str],
        user_id: str | None,
    ) -> list[str]:
        current = set(await self.db.get_agent_connector_ids(agent_id))
        target = set(installation_ids)
        for iid in target - current:
            if await self.db.get_connector_installation(iid, user_id) is None:
                raise ConnectorError(f"connector installation not found: {iid}")
            await self.db.set_agent_connector(agent_id, iid, True)
        for iid in current - target:
            await self.db.set_agent_connector(agent_id, iid, False)
        return sorted(target)

    async def enabled_installations_for_agent(
        self, agent_id: str
    ) -> list[ConnectorInstallation]:
        """The agent's enabled connectors as ConnectorInstallation views — what
        SessionManager passes to the backend at spawn time."""
        rows = await self.db.get_enabled_connectors_for_agent(agent_id)
        return [ConnectorInstallation.from_row(r) for r in rows]
