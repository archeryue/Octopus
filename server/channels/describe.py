"""A Channel as a person or an Agent is shown it: who it reaches, what is
connected, and whether each connection works (docs/plans/channels.md §10).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..models import (
    ChannelAgent,
    ChannelConnectionInfo,
    ChannelField,
    ChannelGuide,
    ChannelInfo,
    ChannelKindInfo,
)
from . import registry
from .outbox import now

if TYPE_CHECKING:
    from ..database import Database


async def channels_of(db: Database, user_id: str | None) -> list[ChannelInfo]:
    agents = {a["id"]: a for a in await db.load_agents(user_id=user_id) if not a["archived"]}
    signed_in = await db.signed_in_connections(now())
    connections: dict[str, list[ChannelConnectionInfo]] = {}
    for c in await db.list_channel_connections(user_id=user_id):
        kind = registry.adapter_for(c["kind"]).kind
        state, error = c["status"], c["error"]
        if kind.sign_in == "oauth" and c["id"] not in signed_in:
            state, error = "signed_out", None
        elif not await db.channel_people(c["id"]):
            state = "unpaired" if state == "active" else state
        connections.setdefault(c["channel_id"], []).append(
            ChannelConnectionInfo(
                id=c["id"],
                kind=c["kind"],
                label=c["label"],
                state=state,
                error=error,
                strangers=c["strangers"],
                created_at=c["created_at"],
                last_message_at=c["last_message_at"],
            )
        )
    return [
        ChannelInfo(
            id=row["id"],
            name=row["name"],
            agents=[
                ChannelAgent(
                    id=i,
                    name=agents[i]["name"],
                    description=agents[i]["description"] or "",
                    may_read=bool(agents[i]["channels_may_read"]),
                )
                for i in row["agents"]
                if i in agents
            ],
            connections=connections.get(row["id"], []),
            created_at=row["created_at"],
        )
        for row in await db.list_channels(user_id=user_id)
    ]


def kinds(origin: str) -> list[ChannelKindInfo]:
    """What can be connected, by somebody who reaches Octopus at `origin`. The page is drawn from this, so it names no tool."""
    return [
        ChannelKindInfo(
            kind=k.kind,
            display=k.display,
            sign_in=k.sign_in,
            fields=[
                ChannelField(name=f.name, label=f.label, secret=f.secret, help=f.help)
                for f in k.fields
            ],
            guides=[ChannelGuide(app=g.app, steps=list(g.steps)) for g in k.guides],
            steps=list(k.steps),
            address=f"{origin}/channels/{k.kind}" if k.sign_in == "oauth" else None,
        )
        for k in (a.kind for a in registry.adapters())
    ]
