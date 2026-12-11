"""The Channels page (docs/plans/channels.md §10).

Deciding who reaches the Agents from outside is the person's: an Agent sees
Channels through `octox channels list`, and its bearer is refused here.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..auth import verify_token
from ..channels.core import ChannelError, channel_manager
from ..channels.describe import channels_of, kinds
from ..deps import CallerScope, ScopeUser, SessionMgr, accounts_exist
from ..models import (
    ChannelConnectRequest,
    ChannelInfo,
    ChannelPairing,
    ChannelsResponse,
    ChannelWriteRequest,
)
from ..public_url import public_origin


async def _person_only(caller: CallerScope, _: str = Depends(verify_token)) -> None:
    if caller is not None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only the person can change who reaches their Agents."
        )


router = APIRouter(prefix="/api/channels", tags=["channels"], dependencies=[Depends(_person_only)])


def _refused(e: ChannelError) -> HTTPException:
    return HTTPException(e.status_code, str(e))


async def _one(session_manager: SessionMgr, channel_id: str, user_id: str | None) -> ChannelInfo:
    for c in await channels_of(session_manager.db, user_id):
        if c.id == channel_id:
            return c
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Channel not found")


@router.get("", response_model=ChannelsResponse)
async def list_channels(
    request: Request, session_manager: SessionMgr, user_id: ScopeUser = None
) -> ChannelsResponse:
    available = kinds(public_origin(request))
    if not await accounts_exist():
        # An app signs in to an account, and there is none yet (§5).
        available = [k for k in available if k.sign_in != "oauth"]
    return ChannelsResponse(
        channels=await channels_of(session_manager.db, user_id), kinds=available
    )


@router.post("", response_model=ChannelInfo, status_code=status.HTTP_201_CREATED)
async def create_channel(
    session_manager: SessionMgr, req: ChannelWriteRequest, user_id: ScopeUser = None
) -> ChannelInfo:
    try:
        row = await channel_manager.create_channel(
            name=req.name, agents=req.agents, user_id=user_id
        )
    except ChannelError as e:
        raise _refused(e) from None
    return await _one(session_manager, row["id"], user_id)


@router.put("/{channel_id}", response_model=ChannelInfo)
async def update_channel(
    session_manager: SessionMgr,
    channel_id: str,
    req: ChannelWriteRequest,
    user_id: ScopeUser = None,
) -> ChannelInfo:
    try:
        await channel_manager.update_channel(
            channel_id, name=req.name, agents=req.agents, user_id=user_id
        )
    except ChannelError as e:
        raise _refused(e) from None
    return await _one(session_manager, channel_id, user_id)


@router.delete("/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_channel(channel_id: str, user_id: ScopeUser = None) -> None:
    try:
        await channel_manager.delete_channel(channel_id, user_id=user_id)
    except ChannelError as e:
        raise _refused(e) from None


@router.post(
    "/{channel_id}/connections", response_model=ChannelPairing, status_code=status.HTTP_201_CREATED
)
async def connect(
    request: Request, channel_id: str, req: ChannelConnectRequest, user_id: ScopeUser = None
) -> ChannelPairing:
    """Attach a tool, and how its person now pairs with it."""
    try:
        row = await channel_manager.connect(
            channel_id, req.kind, req.fields, origin=public_origin(request), user_id=user_id
        )
        pairing = await channel_manager.pairing_code(row["id"], user_id=user_id)
    except ChannelError as e:
        raise _refused(e) from None
    return ChannelPairing(connection_id=row["id"], **pairing)


@router.post("/connections/{connection_id}/pairing", response_model=ChannelPairing)
async def pair(connection_id: str, user_id: ScopeUser = None) -> ChannelPairing:
    """A new one-time code, in place of any before it."""
    try:
        pairing = await channel_manager.pairing_code(connection_id, user_id=user_id)
    except ChannelError as e:
        raise _refused(e) from None
    return ChannelPairing(connection_id=connection_id, **pairing)


@router.delete("/connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(connection_id: str, user_id: ScopeUser = None) -> None:
    try:
        await channel_manager.disconnect(connection_id, user_id=user_id)
    except ChannelError as e:
        raise _refused(e) from None
