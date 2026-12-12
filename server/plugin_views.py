"""A Plugin's page in a conversation (mcp-apps-host.md §4, §6, §7).

Each tool call that comes with a page is recorded here as a view: what the page
is to be given (the call's arguments and its whole result) and what it said
back (its height, and what it gave the Agent). The browser draws it from that,
now and after any reload, and everything the page asks of Octopus comes through
here: a tool of its own server, a resource, a message, the Agent's context.

The page asks; the person's browser decides whether to pass the request on
(`lib/mcpAppsHost.ts`), and this decides whether to do it. A page may call only
its own server, only tools meant for it, and never one its person switched off.
"""

from __future__ import annotations

import base64
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from mcp.types import CallToolResult, TextResourceContents

from . import pages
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


def public(view: dict[str, Any], label: str | None) -> dict[str, Any]:
    """What the browser needs to place a view and give it its height."""
    return {
        "id": view["id"],
        "installation_id": view["installation_id"],
        "connector": label,
        "tool": view["tool"],
        "tool_name": view["tool_name"],
        "arguments": view["arguments"],
        "tool_use_id": view["tool_use_id"],
        "height": view["height"],
        "created_at": view["created_at"],
    }


def _text_of(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    ).strip()


class PluginViews:
    def __init__(self, remote: RemoteConnectors, session_manager: Any) -> None:
        self.remote = remote
        self.sessions = session_manager
        self.db = remote.db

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
        """Keep a call that came with a page. Returns the view's id, which goes
        back to the CLI on the result too: some CLIs report it, which ties the
        call to its row exactly (mcp-apps-host.md §4)."""
        uri = page_of(tool)
        if uri is None or scope.installation_id is None:
            return None
        named = (call_meta or {}).get("claudecode/toolUseId")
        view = {
            "id": uuid.uuid4().hex[:16],
            "session_id": scope.session_id,
            "user_id": scope.user_id,
            "installation_id": scope.installation_id,
            "tool_name": tool_name,
            "tool": tool["name"],
            "resource_uri": uri,
            "arguments": arguments,
            "result": result.model_dump(by_alias=True, mode="json", exclude_none=True),
            "tool_use_id": named if isinstance(named, str) else None,
            "created_at": _now(),
        }
        await self.db.save_plugin_view(view)
        inst = await self.db.get_connector_installation(scope.installation_id, scope.user_id)
        await self.sessions._broadcast(
            {
                "type": "plugin_view",
                "session_id": scope.session_id,
                "view": public({**view, "height": None}, inst["label"] if inst else None),
            },
            user_id=scope.user_id,
        )
        return str(view["id"])

    async def context_for_turn(self, session_id: str) -> str:
        return await page_context(self.db, session_id)

    # ---------------------------------------------------------- for the browser

    async def views(self, session_id: str) -> list[dict[str, Any]]:
        labels: dict[str, str | None] = {}
        out = []
        for view in await self.db.list_plugin_views(session_id):
            iid = view["installation_id"]
            if iid not in labels:
                inst = await self.db.get_connector_installation(iid, view["user_id"])
                labels[iid] = inst["label"] if inst else None
            out.append(public(view, labels[iid]))
        return out

    async def _view(
        self, view_id: str, user_id: str | None
    ) -> tuple[dict[str, Any], dict[str, Any], RemoteConnector]:
        view = await self.db.get_plugin_view(view_id)
        if view is None or self.sessions.get_session(view["session_id"], user_id) is None:
            raise ViewError("Not found", 404)
        try:
            inst, connector = await self.remote._own(view["installation_id"], user_id)
        except ConnectorError as e:
            raise ViewError("Its Connector is gone.", 410) from e
        return view, inst, connector

    async def open(self, view_id: str, user_id: str | None, origin: str) -> dict[str, Any]:
        """Everything the browser needs to draw the page: the page itself, the
        frame to draw it in, and what to give it."""
        if not pages.enabled():
            raise ViewError("Pages are not set up on this Octopus.", 409)
        view, inst, connector = await self._view(view_id, user_id)
        page = await self._read(view, inst, connector, view["resource_uri"])
        found = [
            c for c in page.contents
            if isinstance(c, TextResourceContents) or getattr(c, "blob", None) is not None
        ]
        if not found:
            raise ViewError(f"{inst['label']} sent no page.", 502)
        content = next((c for c in found if (c.mime_type or "").startswith(APP_PAGE)), found[0])
        html = (
            content.text if isinstance(content, TextResourceContents)
            else base64.b64decode(getattr(content, "blob", "")).decode("utf-8", "replace")
        )
        if len(html.encode()) > MAX_PAGE_BYTES:
            raise ViewError(f"{inst['label']}'s page is too large to show.", 502)
        ui = ((content.meta or {}).get("ui") or {}) if content.meta else {}
        declared = ui.get("permissions")
        asked: dict[str, Any] = declared if isinstance(declared, dict) else {}
        allowed = [k for k in _PERMISSIONS if k in asked]
        tool = next((t for t in connector.server["tools"] if t["name"] == view["tool"]), None)
        return {
            **public(view, inst["label"]),
            "frame_url": pages.frame_url(ui.get("csp"), origin),
            "html": html,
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
            # what the server did not say is left out, since the standard takes
            # a string or nothing, never null.
            "tool_info": {
                k: v for k, v in {
                    "name": view["tool"],
                    "title": (tool or {}).get("title"),
                    "description": (tool or {}).get("description"),
                    "inputSchema": (tool or {}).get("inputSchema") or {"type": "object"},
                }.items() if v is not None
            },
            "trust": connector.server["trust"],
        }

    async def _read(
        self, view: dict[str, Any], inst: dict[str, Any], connector: RemoteConnector, uri: str
    ) -> Any:
        try:
            return await self.remote.connections.read(
                inst["id"], view["session_id"], connector, self.remote._bearer(inst, connector), uri
            )
        except SignInWanted as e:
            await self.remote._signed_out(inst)
            raise ViewError(f"{inst['label']} is signed out. Reconnect it on the Connectors page.", 401) from e
        except RemoteError as e:
            raise ViewError(str(e), 502) from e

    async def read(self, view_id: str, user_id: str | None, uri: str) -> dict[str, Any]:
        """`resources/read` from a page: its own server's, and only that."""
        view, inst, connector = await self._view(view_id, user_id)
        got = await self._read(view, inst, connector, uri)
        return dict(got.model_dump(by_alias=True, mode="json", exclude_none=True))

    async def call(
        self, view_id: str, user_id: str | None, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """`tools/call` from a page: a tool of its own server that is meant for
        pages and that its person has not switched off."""
        view, inst, connector = await self._view(view_id, user_id)
        tool = next((t for t in connector.server["tools"] if t["name"] == name), None)
        if tool is None or not for_pages(tool) or name in connector.server["off_tools"]:
            raise ViewError(f"{inst['label']} has no tool {name!r} for its pages.", 403)
        try:
            result = await self.remote.connections.call(
                inst["id"], view["session_id"], connector, self.remote._bearer(inst, connector),
                name, arguments,
            )
        except SignInWanted as e:
            await self.remote._signed_out(inst)
            raise ViewError(f"{inst['label']} is signed out. Reconnect it on the Connectors page.", 401) from e
        except RemoteError as e:
            raise ViewError(str(e), 502) from e
        return dict(result.model_dump(by_alias=True, mode="json", exclude_none=True))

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
        view, inst, _ = await self._view(view_id, user_id)
        text = _text_of(content)[:MAX_MESSAGE_CHARS]
        if not text:
            raise ViewError("The page sent an empty message.")
        await self.sessions.start_message(
            view["session_id"], f"[From {inst['label']}'s page]\n{text}", interactive=True
        )

    async def trust(self, installation_id: str, user_id: str | None, trust: dict[str, bool]) -> dict[str, bool]:
        """What this Connector's pages may do without asking: be shown, send."""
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
        inst = await db.get_connector_installation(view["installation_id"], view["user_id"])
        label = inst["label"] if inst else "A Connector"
        parts.append(f"{label}'s page for {view['tool']}:\n{said[:MAX_CONTEXT_CHARS]}")
    if not parts:
        return ""
    return (
        "[What pages in this conversation told you since your last turn. It is the "
        "page's, not your person's.]\n" + "\n\n".join(parts) + "\n[End of what pages said]\n\n"
    )


_views: PluginViews | None = None


def set_views(views: PluginViews | None) -> None:
    global _views
    _views = views


def get_views() -> PluginViews | None:
    return _views
