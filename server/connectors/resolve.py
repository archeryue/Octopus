"""The connector behind an installation.

A built-in kind is one object for everybody. A custom Connector is an MCP server
of its own, so it is made from the installation (plugins.md §2).
"""

from __future__ import annotations

from typing import Any

from .base import ConnectorBase
from .registry import get_connector
from .remote import KIND, RemoteConnector


async def connector_of(db: Any, installation: dict[str, Any]) -> ConnectorBase | None:
    """None for a kind this version does not have."""
    if installation["kind"] != KIND:
        return get_connector(installation["kind"])
    server = await db.get_mcp_server(installation["id"])
    if server is None:
        return None
    return RemoteConnector(server, inside=await may_go_inside(db, installation.get("user_id")))


async def may_go_inside(db: Any, user_id: str | None) -> bool:
    """Whether this person may name an address on Octopus's own network: an
    admin, or the operator of an install that has no accounts. Asked each time,
    so an admin who is one no longer loses it."""
    if user_id is None:
        return True
    user = await db.get_user(user_id)
    return bool(user and user.get("is_admin"))
