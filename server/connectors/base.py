"""ConnectorBase + ConnectorInstallation (connectors.md §5.2).

A connector is a stateless descriptor for one third-party "kind" (gmail,
github, …): its OAuth config, its tool verbs, and how to spawn its MCP server.
Concrete kinds subclass this and live in `server/connectors/<kind>.py`; the
matching stdio MCP server lives in `server/mcp_servers/connectors/<kind>.py`.

`mcp_entry` returns a backend-neutral `{command, args, env}` so both backends
render it into their own MCP config shape (Claude `--mcp-config` JSON, Codex
`-c mcp_servers.*` overrides) without per-backend connector code.
"""

from __future__ import annotations

import abc
import ipaddress
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..oauth_providers import OAuthTokenSet
from .oauth import ConnectorOAuthProvider


@dataclass
class ConnectorInstallation:
    """A view of one installed account, as passed to a connector's methods."""

    id: str
    kind: str
    label: str
    external_account_id: str | None = None
    scopes: list[str] = field(default_factory=list)
    needs_reconnect: bool = False

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ConnectorInstallation:
        return cls(
            id=row["id"],
            kind=row["kind"],
            label=row["label"],
            external_account_id=row.get("external_account_id"),
            scopes=list(row.get("scopes") or []),
            needs_reconnect=bool(row.get("needs_reconnect")),
        )


@dataclass
class HealthStatus:
    ok: bool
    needs_reconnect: bool = False
    detail: str | None = None


def render_connectors_blurb(
    connectors: list[tuple[ConnectorBase, ConnectorInstallation]],
) -> str:
    """The `== Connectors ==` system-prompt section (connectors.md §5.8) for a
    list of (connector, installation) tuples. Shared by both backends."""
    blurbs = "\n\n".join(c.system_prompt_blurb(i) for c, i in connectors)
    return (
        "== Connectors ==\n\n"
        "You also have access to the following third-party connectors. Treat "
        "them as first-class tools — call them whenever the request involves "
        f"the linked account.\n\n{blurbs}"
    )


@dataclass(frozen=True)
class CredentialField:
    """One value a `fields` kind asks for at install (endlexapi-connector.md
    §3). `secret` values are stored encrypted with the rest and never come
    back over the wire; the others are shown in the form when it is reopened."""

    name: str
    label: str
    secret: bool = False
    default: str | None = None
    # A URL field: `https://`, or `http://` only on a loopback host.
    url: bool = False
    help: str | None = None


def valid_credential_url(value: str) -> bool:
    """A URL field's rule: `https://`, or `http://` on a loopback host — a
    credential sent with it would travel in the clear anywhere else
    (endlexapi-connector.md §3). No userinfo."""
    u = urlsplit(value.strip())
    if not u.hostname or u.username or u.password:
        return False
    if u.scheme == "https":
        return True
    if u.scheme != "http":
        return False
    if u.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(u.hostname).is_loopback
    except ValueError:
        return False


class ActionError(Exception):
    """An action that could not run, in words for whoever called it.

    `status` is the HTTP status the host route answers with. `needs_reconnect`
    marks the installation's credentials as no longer admitted, so the UI asks
    for new ones (§8)."""

    def __init__(self, message: str, *, status: int = 502, needs_reconnect: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.needs_reconnect = needs_reconnect


ActionHandler = Callable[[dict[str, str], dict[str, Any]], Awaitable[str]]
ConfirmText = Callable[[dict[str, str], dict[str, Any]], str]


@dataclass(frozen=True)
class ConnectorAction:
    """A host-executed operation of a connector kind (endlexapi-connector.md
    §2). The handler runs in the Octopus process with the installation's
    decrypted credentials and returns text for the caller. Agents reach it
    through the `actions` MCP namespace, applications through their own
    surface; both go through the one host route, which is where the
    confirmation policy (§5) and ownership are enforced."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ActionHandler
    # Runs only on a person's explicit yes for this call.
    confirm: bool = False
    # The confirmation question, worded by the host from the arguments.
    confirm_text: ConfirmText | None = None


# Tool names hit the model's 64-char limit; `mcp__<kind>_<6>__` already eats
# ~13. Keep verbs short, snake_case. Enforced by a test.
MAX_TOOL_NAME_LEN = 60


class ConnectorBase(abc.ABC):
    kind: str  # 'gmail' | 'github' — matches the MCP module + DB `kind`
    display_name: str  # 'Gmail'
    category: str = "other"  # for grouping in the catalog picker
    allows_multiple: bool = False  # multiple installs of the same kind?
    oauth: ConnectorOAuthProvider
    # Verb names this connector's MCP server exposes (without the
    # `mcp__<key>__` prefix the CLI adds). Drives the system-prompt blurb and
    # the tool-name-length invariant.
    tools: tuple[str, ...] = ()
    # One-line intro for the system-prompt section; override per kind.
    blurb_intro: str = ""
    # In-app setup guidance (shown in the "Set up" dialog so a browser-only
    # user knows how to register the OAuth app): a link to the provider's
    # app-registration page + ordered steps.
    setup_url: str = ""
    setup_steps: tuple[str, ...] = ()
    # The API a custom kind's generic `request` tool may reach. None for the
    # built-in kinds, whose base is fixed in their MCP module. Handed to the
    # tool by `/token` with the call's own token (multi-tenancy-gaps.md C2).
    api_base: str | None = None
    # How an installation authenticates: "oauth" (a sign-in popup) or "fields"
    # (values typed into a form — `credential_fields`; endlexapi-connector.md §3).
    auth: str = "oauth"
    credential_fields: tuple[CredentialField, ...] = ()
    # Host-executed actions (§2). A kind that declares them is served by the
    # generic `actions` MCP namespace, and its `tools` are these names.
    actions: tuple[ConnectorAction, ...] = ()

    def action(self, name: str) -> ConnectorAction | None:
        return next((a for a in self.actions if a.name == name), None)

    @property
    def mcp_namespace(self) -> str:
        """Which in-process MCP mount serves this kind: the generic `actions`
        one for a kind with host-executed actions, the kind's own module when
        one is mounted (github, gmail), else the generic `request` one."""
        if self.actions:
            return "actions"
        from ..mcp_http import _CONNECTOR_MODULES

        return self.kind if self.kind in _CONNECTOR_MODULES else "custom"

    async def verify_credentials(self, fields: dict[str, str]) -> tuple[str, str]:
        """A `fields` kind checks its values against the service before they
        are stored, and returns (external_account_id, label) — the same pair
        `fetch_external_identity` gives an OAuth kind. Raises ActionError."""
        raise NotImplementedError

    def mcp_key(self, installation: ConnectorInstallation) -> str:
        """The `mcpServers` key for one installation. Includes a short id
        slice so two accounts of the same kind don't collide."""
        return f"{self.kind}_{installation.id[:6]}"

    def tool_name(self, installation: ConnectorInstallation, verb: str) -> str:
        """The full tool name the model sees, e.g. `mcp__gmail_4a2f__search`."""
        return f"mcp__{self.mcp_key(installation)}__{verb}"

    def system_prompt_blurb(self, installation: ConnectorInstallation) -> str:
        """The `== Connectors ==` section entry appended to the system prompt
        so the model knows the tools exist."""
        header = f"[{self.kind} / {installation.label}]"
        intro = f"\n{self.blurb_intro}" if self.blurb_intro else ""
        lines = "\n".join(
            f"  {self.tool_name(installation, verb)}" for verb in self.tools
        )
        return f"{header}{intro}\n{lines}"

    async def fetch_external_identity(
        self, token_set: OAuthTokenSet
    ) -> tuple[str, str]:
        """After OAuth, call the provider's profile endpoint for a stable
        (external_account_id, label) pair. Override per kind."""
        raise NotImplementedError

    async def health_check(
        self, installation: ConnectorInstallation, token: str
    ) -> HealthStatus:
        """Optional cheap liveness probe. Default assumes healthy; kinds with
        a profile endpoint override and flip needs_reconnect on 401."""
        return HealthStatus(ok=True)
