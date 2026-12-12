"""A Plugin's page in a conversation (mcp-apps-host.md §4, §6, §7).

Each tool call that comes with a page is recorded here as a view: what the page
is to be given (the call's arguments and its whole result) and what it said
back (its height, and what it gave the Agent). The browser draws it from that,
now and after any reload, and everything the page asks of Octopus comes through
here: a tool of its own server, a resource, a message, the Agent's context.

The page asks; the person's browser decides whether to pass the request on
(`lib/mcpAppsHost.ts`), and this decides whether to do it, through the page's
provider (plugins.md §3): a Connector's page may call only its own server, only
tools meant for it, never one its person switched off; an Application's, only
that app's declared tools, and read only its files.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from mcp.types import CallToolResult, TextResourceContents

from . import pages
from .app_manifest import InvalidTarget, normalize_target
from .app_tools import AppToolError, app_key, app_tool_manager, declared_tools
from .applications import app_files, resolve_within
from .connector_manager import ConnectorError
from .connectors.remote import (
    APP_PAGE,
    RemoteConnector,
    RemoteError,
    SignInWanted,
    for_pages,
    page_of,
)
from .mcp_identity import McpScope
from .models import AppToolSpec
from .remote_connectors import RemoteConnectors

logger = logging.getLogger(__name__)

MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_CONTEXT_CHARS = 16_000
MAX_MESSAGE_CHARS = 16_000
MAX_HEIGHT = 4000

_PERMISSIONS = {
    "camera": "camera",
    "microphone": "microphone",
    "geolocation": "geolocation",
    "clipboardWrite": "clipboard-write",
}


class ViewError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _text_of(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    ).strip()


# ---------------------------------------------------------------- providers
#
# Who brings a page (plugins.md §3): a Connector, or one of the person's own
# Applications. A provider is asked for the `Source` of a view, and everything
# after that — the page, a read, a call, trust — goes through the Source, so
# nothing outside a provider asks which one it was (§6, rule 1).


@dataclass
class Page:
    html: str
    ui: dict[str, Any]


class Source(Protocol):
    """One provider's side of one view, once it is known to be there."""

    label: str
    # Whether its person is asked before a page is first shown: a Connector's
    # pages are somebody else's; an Application's are the person's own (§4).
    asks_first: bool
    trust: dict[str, bool]

    async def page(self, uri: str) -> Page: ...
    async def read(self, uri: str) -> dict[str, Any]: ...
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...
    def tool(self, name: str) -> dict[str, Any] | None: ...
    async def set_trust(self, trust: dict[str, bool]) -> None: ...


class Provider(Protocol):
    gone: str

    async def source(self, view: dict[str, Any]) -> Source | None: ...
    async def label(self, view: dict[str, Any]) -> str | None: ...


class _ConnectorSource:
    asks_first = True

    def __init__(
        self,
        provider: ConnectorPages,
        view: dict[str, Any],
        inst: dict[str, Any],
        connector: RemoteConnector,
    ) -> None:
        self._p = provider
        self._view = view
        self._inst = inst
        self._connector = connector
        self.label = str(inst["label"])
        self.trust = dict(connector.server["trust"])

    async def _signed_out(self, e: Exception) -> ViewError:
        await self._p.remote._signed_out(self._inst)
        return ViewError(f"{self.label} is signed out. Reconnect it on the Connectors page.", 401)

    async def _read(self, uri: str) -> Any:
        try:
            return await self._p.remote.connections.read(
                self._inst["id"], self._view["session_id"], self._connector,
                self._p.remote._bearer(self._inst, self._connector), uri,
            )
        except SignInWanted as e:
            raise await self._signed_out(e) from e
        except RemoteError as e:
            raise ViewError(str(e), 502) from e

    async def page(self, uri: str) -> Page:
        got = await self._read(uri)
        found = [
            c for c in got.contents
            if isinstance(c, TextResourceContents) or getattr(c, "blob", None) is not None
        ]
        if not found:
            raise ViewError(f"{self.label} sent no page.", 502)
        content = next((c for c in found if (c.mime_type or "").startswith(APP_PAGE)), found[0])
        html = (
            content.text if isinstance(content, TextResourceContents)
            else base64.b64decode(getattr(content, "blob", "")).decode("utf-8", "replace")
        )
        ui = ((content.meta or {}).get("ui") or {}) if content.meta else {}
        return Page(html=html, ui=ui if isinstance(ui, dict) else {})

    async def read(self, uri: str) -> dict[str, Any]:
        """`resources/read` from a page: its own server's, and only that."""
        got = await self._read(uri)
        return dict(got.model_dump(by_alias=True, mode="json", exclude_none=True))

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """A tool of its own server that is meant for pages and that its person
        has not switched off."""
        tool = self.tool(name)
        if tool is None or not for_pages(tool) or name in self._connector.server["off_tools"]:
            raise ViewError(f"{self.label} has no tool {name!r} for its pages.", 403)
        try:
            result = await self._p.remote.connections.call(
                self._inst["id"], self._view["session_id"], self._connector,
                self._p.remote._bearer(self._inst, self._connector), name, arguments,
            )
        except SignInWanted as e:
            raise await self._signed_out(e) from e
        except RemoteError as e:
            raise ViewError(str(e), 502) from e
        return dict(result.model_dump(by_alias=True, mode="json", exclude_none=True))

    def tool(self, name: str) -> dict[str, Any] | None:
        return next((t for t in self._connector.server["tools"] if t["name"] == name), None)

    async def set_trust(self, trust: dict[str, bool]) -> None:
        await self._p.remote.db.set_mcp_trust(self._inst["id"], trust)


class ConnectorPages:
    """A custom Connector's pages: its server names them on its tools."""

    gone = "Its Connector is gone."

    def __init__(self, remote: RemoteConnectors) -> None:
        self.remote = remote

    async def source(self, view: dict[str, Any]) -> Source | None:
        try:
            inst, connector = await self.remote._own(view["provider_id"], view["user_id"])
        except ConnectorError:
            return None
        return _ConnectorSource(self, view, inst, connector)

    async def label(self, view: dict[str, Any]) -> str | None:
        return await self.label_in(self.remote.db, view)

    @staticmethod
    async def label_in(db: Any, view: dict[str, Any]) -> str | None:
        inst = await db.get_connector_installation(view["provider_id"], view["user_id"])
        return str(inst["label"]) if inst else None


class _ApplicationSource:
    asks_first = False

    def __init__(
        self,
        provider: ApplicationPages,
        view: dict[str, Any],
        app: dict[str, Any],
        spec: AppToolSpec | None,
        tools: list[AppToolSpec],
        trust: dict[str, bool],
    ) -> None:
        self._p = provider
        self._view = view
        self._app = app
        self._spec = spec
        self._tools = tools
        self.label = str(app["name"])
        # Its own pages are shown without asking; sending still asks (§5).
        self.trust = {**trust, "pages": True}

    def _path(self, uri: str) -> str:
        prefix = f"ui://{self._view['resource_uri'].split('/')[2]}/"
        if not uri.startswith(prefix):
            raise ViewError(f"{self.label}'s pages read only {self.label}'s own files.", 403)
        try:
            return normalize_target(uri[len(prefix):])
        except InvalidTarget as e:
            raise ViewError(str(e), 403) from e

    async def _file(self, rel: str) -> bytes:
        files = app_files(self._app)
        path = await resolve_within(files.tenant, files.root, rel, files=files.source)
        st = await files.source.stat(files.tenant, path) if path else None
        if path is None or st is None or st.kind != "file":
            raise ViewError(f"{self.label} has no {rel}.", 404)
        if st.size > MAX_PAGE_BYTES:
            raise ViewError(f"{rel} is too large for a page.", 502)
        return await files.source.read_file(files.tenant, path)

    async def page(self, uri: str) -> Page:
        rel = self._path(uri)
        body = await self._file(rel)
        view = self._spec.view if self._spec else None
        return Page(
            html=body.decode("utf-8", "replace"),
            ui={"csp": dict(view.csp)} if view is not None and view.csp else {},
        )

    async def read(self, uri: str) -> dict[str, Any]:
        """`resources/read`: a file of the app's own, and no one else's."""
        rel = self._path(uri)
        body = await self._file(rel)
        mime = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return {"contents": [{"uri": uri, "mimeType": mime, "blob": base64.b64encode(body).decode()}]}
        return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One of the app's declared tools, by the path `octox apps call` takes."""
        spec = next((t for t in self._tools if t.name == name), None)
        if spec is None:
            raise ViewError(f"{self.label} has no tool {name!r}.", 403)
        try:
            text, structured = await app_tool_manager.call_for_page(
                self._app, spec, arguments, session_id=self._view["session_id"]
            )
        except AppToolError as e:
            raise ViewError(str(e), e.status_code if e.status_code < 500 else 502) from e
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if structured is not None:
            out["structuredContent"] = structured
        return out

    def tool(self, name: str) -> dict[str, Any] | None:
        spec = next((t for t in self._tools if t.name == name), None)
        if spec is None:
            return None
        return {"name": spec.name, "description": spec.description, "inputSchema": spec.input_schema}

    async def set_trust(self, trust: dict[str, bool]) -> None:
        await self._p.db.set_application_page_trust(self._app["id"], trust)


class ApplicationPages:
    """An Application's pages: its tools name them in `octopus.json`."""

    gone = "Its Application is gone."

    def __init__(self, db: Any) -> None:
        self.db = db

    async def source(self, view: dict[str, Any]) -> Source | None:
        app = await self.db.get_application(view["provider_id"], view["user_id"])
        if app is None or app.get("archived"):
            return None
        tools = await declared_tools(app)
        spec = next((t for t in tools if t.name == view["tool"]), None)
        trust = await self.db.get_application_page_trust(app["id"])
        return _ApplicationSource(self, view, app, spec, tools, trust)

    async def label(self, view: dict[str, Any]) -> str | None:
        return await self.label_in(self.db, view)

    @staticmethod
    async def label_in(db: Any, view: dict[str, Any]) -> str | None:
        app = await db.get_application(view["provider_id"], view["user_id"])
        return str(app["name"]) if app else None


def public(view: dict[str, Any], label: str | None) -> dict[str, Any]:
    """What the browser needs to place a view and give it its height. `source`
    is opaque to it: what a once-only consent is kept against."""
    return {
        "id": view["id"],
        "source": f"{view['provider']}:{view['provider_id']}",
        "from": label,
        "tool": view["tool"],
        "tool_name": view["tool_name"],
        "arguments": view["arguments"],
        "tool_use_id": view["tool_use_id"],
        "height": view["height"],
        "created_at": view["created_at"],
    }


class PluginViews:
    def __init__(self, remote: RemoteConnectors, session_manager: Any) -> None:
        self.remote = remote
        self.sessions = session_manager
        self.db = remote.db
        self.providers: dict[str, Provider] = {
            "connector": ConnectorPages(remote),
            "application": ApplicationPages(self.db),
        }

    # ------------------------------------------------------ while the Agent works

    async def record(
        self,
        scope: McpScope,
        tool_name: str,
        tool: dict[str, Any],
        arguments: dict[str, Any],
        result: CallToolResult,
        call_meta: dict[str, Any] | None,
    ) -> str | None:
        """Keep a Connector's call that came with a page. Returns the view's id,
        which goes back to the CLI on the result too: some CLIs report it, which
        ties the call to its row exactly (mcp-apps-host.md §4)."""
        uri = page_of(tool)
        if uri is None or scope.installation_id is None:
            return None
        named = (call_meta or {}).get("claudecode/toolUseId")
        return await self._keep(
            provider="connector",
            provider_id=scope.installation_id,
            session_id=scope.session_id,
            user_id=scope.user_id,
            tool_name=tool_name,
            tool=tool["name"],
            uri=uri,
            arguments=arguments,
            result=result.model_dump(by_alias=True, mode="json", exclude_none=True),
            tool_use_id=named if isinstance(named, str) else None,
        )

    async def record_app(
        self,
        app: dict[str, Any],
        spec: AppToolSpec,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        session_id: str,
        user_id: str | None,
    ) -> str | None:
        """Keep an Application's call whose tool names a page (plugins.md §3).
        Its id goes back in `octox apps call`'s answer, and the conversation
        places the page under the call whose result names it."""
        if spec.view is None:
            return None
        return await self._keep(
            provider="application",
            provider_id=app["id"],
            session_id=session_id,
            user_id=user_id,
            tool_name=f"apps:{app_key(app)}:{spec.name}",
            tool=spec.name,
            uri=f"ui://{app_key(app)}/{spec.view.page}",
            arguments=arguments,
            result=result,
            tool_use_id=None,
        )

    async def _keep(
        self,
        *,
        provider: str,
        provider_id: str,
        session_id: str,
        user_id: str | None,
        tool_name: str,
        tool: str,
        uri: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        tool_use_id: str | None,
    ) -> str:
        view = {
            "id": uuid.uuid4().hex[:16],
            "session_id": session_id,
            "user_id": user_id,
            "provider": provider,
            "provider_id": provider_id,
            "tool_name": tool_name,
            "tool": tool,
            "resource_uri": uri,
            "arguments": arguments,
            "result": result,
            "tool_use_id": tool_use_id,
            "created_at": _now(),
        }
        await self.db.save_plugin_view(view)
        label = await self.providers[provider].label(view)
        await self.sessions._broadcast(
            {"type": "plugin_view", "session_id": session_id, "view": public({**view, "height": None}, label)},
            user_id=user_id,
        )
        return str(view["id"])

    async def context_for_turn(self, session_id: str) -> str:
        return await page_context(self.db, session_id)

    # ---------------------------------------------------------- for the browser

    async def views(self, session_id: str) -> list[dict[str, Any]]:
        labels: dict[str, str | None] = {}
        out = []
        for view in await self.db.list_plugin_views(session_id):
            key = f"{view['provider']}:{view['provider_id']}"
            if key not in labels:
                labels[key] = await self._provider(view).label(view)
            out.append(public(view, labels[key]))
        return out

    def _provider(self, view: dict[str, Any]) -> Provider:
        provider = self.providers.get(view["provider"])
        if provider is None:
            raise ViewError("Not found", 404)
        return provider

    async def _view(self, view_id: str, user_id: str | None) -> tuple[dict[str, Any], Source]:
        view = await self.db.get_plugin_view(view_id)
        if view is None or self.sessions.get_session(view["session_id"], user_id) is None:
            raise ViewError("Not found", 404)
        provider = self._provider(view)
        source = await provider.source(view)
        if source is None:
            raise ViewError(provider.gone, 410)
        return view, source

    async def open(self, view_id: str, user_id: str | None, origin: str) -> dict[str, Any]:
        """Everything the browser needs to draw the page: the page itself, the
        frame to draw it in, and what to give it."""
        if not pages.enabled():
            raise ViewError("Pages are not set up on this Octopus.", 409)
        view, source = await self._view(view_id, user_id)
        page = await source.page(view["resource_uri"])
        if len(page.html.encode()) > MAX_PAGE_BYTES:
            raise ViewError(f"{source.label}'s page is too large to show.", 502)
        ui = page.ui
        declared = ui.get("permissions")
        asked: dict[str, Any] = declared if isinstance(declared, dict) else {}
        allowed = [k for k in _PERMISSIONS if k in asked]
        tool = source.tool(view["tool"])
        return {
            **public(view, source.label),
            "frame_url": pages.frame_url(ui.get("csp"), origin),
            "html": page.html,
            # The frame's Permissions Policy, and the same grant as the page is
            # told it in `ui/initialize` (`McpUiHostCapabilities.sandbox`).
            "allow": "; ".join(_PERMISSIONS[k] for k in allowed),
            "sandbox": {
                "permissions": {k: {} for k in allowed},
                "csp": pages.granted(ui.get("csp")),
            },
            "prefers_border": ui.get("prefersBorder") is not False,
            "result": view["result"],
            # An MCP `Tool`, as the page is told it (`hostContext.toolInfo.tool`):
            # what the provider did not say is left out, since the standard
            # takes a string or nothing, never null.
            "tool_info": {
                k: v for k, v in {
                    "name": view["tool"],
                    "title": (tool or {}).get("title"),
                    "description": (tool or {}).get("description"),
                    "inputSchema": (tool or {}).get("inputSchema") or {"type": "object"},
                }.items() if v is not None
            },
            "asks_first": source.asks_first,
            "trust": source.trust,
        }

    async def read(self, view_id: str, user_id: str | None, uri: str) -> dict[str, Any]:
        _, source = await self._view(view_id, user_id)
        return await source.read(uri)

    async def call(
        self, view_id: str, user_id: str | None, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        _, source = await self._view(view_id, user_id)
        return await source.call(name, arguments)

    async def set_height(self, view_id: str, user_id: str | None, height: int) -> None:
        await self._view(view_id, user_id)
        await self.db.set_plugin_view_height(view_id, max(0, min(int(height), MAX_HEIGHT)))

    async def set_context(self, view_id: str, user_id: str | None, context: dict[str, Any]) -> None:
        await self._view(view_id, user_id)
        kept = {k: context[k] for k in ("content", "structuredContent") if k in context}
        if len(json.dumps(kept)) > MAX_CONTEXT_CHARS * 4:
            raise ViewError("That is more than a page may give the Agent.", 413)
        await self.db.set_plugin_view_context(view_id, kept)

    async def message(self, view_id: str, user_id: str | None, content: Any) -> None:
        """`ui/message`: the person's next message, said in the page and marked
        as such. The browser asked them first."""
        view, source = await self._view(view_id, user_id)
        text = _text_of(content)[:MAX_MESSAGE_CHARS]
        if not text:
            raise ViewError("The page sent an empty message.")
        await self.sessions.start_message(
            view["session_id"], f"[From {source.label}'s page]\n{text}", interactive=True
        )

    async def set_trust(self, view_id: str, user_id: str | None, trust: dict[str, bool]) -> dict[str, bool]:
        """What this view's provider's pages may do without asking: be shown,
        send. Kept by the provider, so it holds for all of its pages."""
        _, source = await self._view(view_id, user_id)
        kept = {k: bool(v) for k, v in trust.items() if k in ("pages", "send") and v}
        await source.set_trust(kept)
        return kept

    async def trust(self, installation_id: str, user_id: str | None, trust: dict[str, bool]) -> dict[str, bool]:
        """The Connectors page's own switch for one Connector's pages (§8)."""
        await self.remote._own(installation_id, user_id)
        kept = {k: bool(v) for k, v in trust.items() if k in ("pages", "send") and v}
        await self.db.set_mcp_trust(installation_id, kept)
        return kept


async def page_context(db: Any, session_id: str) -> str:
    """What pages gave the Agent since its last turn, as the next turn's prompt
    carries it — never as something its person said. Asked of the turn's own
    database, so it holds wherever a session manager does."""
    parts: list[str] = []
    for view in await db.take_plugin_contexts(session_id):
        ctx = view["model_context"] or {}
        said = _text_of(ctx.get("content"))
        if ctx.get("structuredContent") is not None:
            said = f"{said}\n{json.dumps(ctx['structuredContent'], ensure_ascii=False)}".strip()
        if not said:
            continue
        label = await _label_of(db, view) or "A page"
        parts.append(f"{label}'s page for {view['tool']}:\n{said[:MAX_CONTEXT_CHARS]}")
    if not parts:
        return ""
    return (
        "[What pages in this conversation told you since your last turn. It is the "
        "page's, not your person's.]\n" + "\n\n".join(parts) + "\n[End of what pages said]\n\n"
    )


_LABELS = {"connector": ConnectorPages.label_in, "application": ApplicationPages.label_in}


async def _label_of(db: Any, view: dict[str, Any]) -> str | None:
    """Whose page a view is, read through the turn's own database (as
    `page_context` is asked of it, not of a running `PluginViews`)."""
    label = _LABELS.get(view["provider"])
    return await label(db, view) if label else None


_views: PluginViews | None = None


def set_views(views: PluginViews | None) -> None:
    global _views
    _views = views


def get_views() -> PluginViews | None:
    return _views
