"""The kinds of tool there are an adapter for."""

from __future__ import annotations

from .adapters.mcp import McpAdapter
from .contract import ChannelAdapter

_ADAPTERS: dict[str, ChannelAdapter] = {a.kind.kind: a for a in (McpAdapter(),)}


def register(adapter: ChannelAdapter) -> None:
    _ADAPTERS[adapter.kind.kind] = adapter


def unregister(kind: str) -> None:
    _ADAPTERS.pop(kind, None)


def adapter_for(kind: str) -> ChannelAdapter:
    return _ADAPTERS[kind]


def adapters() -> list[ChannelAdapter]:
    return list(_ADAPTERS.values())
