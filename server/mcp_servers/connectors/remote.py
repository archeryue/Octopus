"""The `remote` namespace: every custom Connector (mcp-apps-host.md §4).

One mount serves them all. Whose server a call is for comes from its verified
scope, and the host does the rest (`remote_connectors`), in this process and on
this loop: nothing here blocks, and the server's credential is never in a CLI.

What the model reads is settled here, so that it is the same on every engine.
A tool with a page of its own gives `structuredContent` for the page and
`content` for the model, and Claude Code would show the model the first in place
of the second; so it gets `content` alone. No `outputSchema` is passed on, as
a CLI that has read one refuses a result without the other.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from mcp.types import Tool as MCPTool

from server.connector_manager import ConnectorError
from server.connectors.remote import page_of
from server.mcp_identity import current_scope
from server.mcp_servers import _host
from server.mcp_servers.connectors._shared import MAX_RESULT_BYTES, truncate
from server.plugin_views import get_views
from server.remote_connectors import get_remote, text_of

logger = logging.getLogger(__name__)


def for_model(tool: dict[str, Any], result: CallToolResult) -> CallToolResult:
    left = MAX_RESULT_BYTES
    content: list[Any] = []
    for block in result.content:
        if isinstance(block, TextContent):
            text = truncate(block.text, max(left, 0)) if block.text else block.text
            left -= len(text.encode())
            block = block.model_copy(update={"text": text})
        content.append(block)
    structured = result.structured_content
    if structured is not None:
        said = text_of(structured)
        has_page = bool(((tool.get("_meta") or {}).get("ui") or {}).get("resourceUri"))
        if not content:
            content = [TextContent(type="text", text=truncate(said))]
        if has_page or len(said.encode()) > MAX_RESULT_BYTES:
            structured = None
    return CallToolResult(content=content, structured_content=structured, is_error=result.is_error)


class _RemoteMCP(MCPServer):
    async def list_tools(self) -> list[MCPTool]:
        scope = current_scope()
        if scope is None or scope.installation_id is None:
            return []
        try:
            tools = await get_remote().list_tools(
                scope.installation_id, scope.user_id, scope.session_id
            )
        except ConnectorError:
            return []
        return [
            MCPTool.model_validate({k: v for k, v in t.items() if k not in ("outputSchema", "_meta")})
            for t in tools
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult:
        scope = current_scope()
        if scope is None or scope.installation_id is None:
            return _error(_host.NO_SCOPE)
        remote = get_remote()
        try:
            tool, result = await remote.call_tool(
                scope.installation_id, scope.user_id, scope.session_id, name, arguments or {},
                context.report_progress if context is not None else None,
            )
        except ConnectorError as e:
            return _error(f"Error: {e}")
        view_id = await _keep_page(scope, tool, name, arguments or {}, result, context)
        answer = for_model(tool, result)
        if view_id is not None:
            answer.meta = {**(answer.meta or {}), "octopus/call": view_id}
        return answer


async def _keep_page(
    scope: Any, tool: dict[str, Any], name: str, arguments: dict[str, Any],
    result: CallToolResult, context: Any,
) -> str | None:
    """Keep the call's page, if it has one. The call has been made and its
    answer is the Agent's whatever happens here: a page that cannot be kept is
    a page not shown, and nothing more."""
    views = get_views()
    if views is None or not page_of(tool):
        return None
    try:
        return await views.record(
            scope, await get_remote().tool_name(scope.installation_id, scope.user_id, name),
            tool, arguments, result, _meta_of(context),
        )
    except Exception:
        logger.exception("the page of %s could not be kept", name)
        return None


def _meta_of(context: Any) -> dict[str, Any] | None:
    """The `_meta` the CLI sent with its call. Claude Code names its tool-use id
    there, which ties the call to its row exactly (mcp-apps-host.md §4)."""
    meta = getattr(getattr(context, "request_context", None), "meta", None) if context else None
    if meta is None:
        return None
    return meta if isinstance(meta, dict) else meta.model_dump(by_alias=True, exclude_none=True)


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


mcp = _RemoteMCP("octopus-remote-connectors", subscriptions=False)
