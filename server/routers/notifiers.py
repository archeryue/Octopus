"""REST endpoints for async notification targets."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request, status

from .. import webpush
from ..auth import verify_token
from ..deps import ScopeUser
from ..models import (
    CreateNotifierRequest,
    NotifierInfo,
    NotifierType,
    PushKeyInfo,
    PushSubscribeRequest,
    PushUnsubscribeRequest,
    UpdateNotifierRequest,
)
from ..notifiers import notifier_manager
from ..public_url import public_origin

if TYPE_CHECKING:  # annotations only
    from ..database import Database

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/notifiers", tags=["notifiers"])

_db = None


def set_db(db) -> None:
    global _db
    _db = db


def _require_db() -> Database:
    if _db is None:
        raise HTTPException(
            status_code=503, detail="notifier database not yet initialized"
        )
    return _db


def _row_to_info(row: dict) -> NotifierInfo:
    return NotifierInfo(
        id=row["id"],
        type=row["type"],
        label=row["label"],
        config=row.get("config", {}),
        enabled=bool(row.get("enabled", True)),
        created_at=row["created_at"],
    )


@router.get("", response_model=list[NotifierInfo])
async def list_notifiers(user_id: ScopeUser = None, _: str = Depends(verify_token)):
    rows = await _require_db().load_notifiers(user_id)
    return [_row_to_info(r) for r in rows]


@router.get("/push/key", response_model=PushKeyInfo)
async def push_key(_: str = Depends(verify_token)):
    """The key a browser subscribes to this Octopus's notifications with."""
    keys = await notifier_manager.vapid_keys()
    return PushKeyInfo(public_key=keys.public_key)


@router.post("/push", response_model=NotifierInfo, status_code=status.HTTP_201_CREATED)
async def subscribe_push(
    req: PushSubscribeRequest,
    request: Request,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Turn on notifications in this browser: when an Agent asks you
    something or tells you something (`octox notify`), this device is told.
    One browser is one target — subscribing
    again updates it, and a browser signed in to another account moves to it."""
    try:
        sub = webpush.Subscription.parse(req.subscription)
    except webpush.InvalidSubscription as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    db = _require_db()
    config = {**sub.to_config(), "origin": public_origin(request)}
    existing = await db.notifier_by_endpoint(sub.endpoint)
    if existing is not None and existing.get("user_id") != user_id:
        await db.delete_notifier(existing["id"])
        existing = None
    if existing is not None:
        await db.update_notifier(existing["id"], label=req.label, config=config, enabled=True)
        nid, created_at = existing["id"], existing["created_at"]
    else:
        nid = uuid.uuid4().hex[:12]
        created_at = datetime.now(UTC).isoformat()
        await db.save_notifier(
            notifier_id=nid,
            type=NotifierType.browser_push.value,
            label=req.label,
            config=config,
            created_at=created_at,
            user_id=user_id,
        )
    await notifier_manager.load()
    return NotifierInfo(
        id=nid, type=NotifierType.browser_push, label=req.label, config=config, enabled=True, created_at=created_at
    )


@router.post("/push/unsubscribe", status_code=status.HTTP_204_NO_CONTENT)
async def unsubscribe_push(
    req: PushUnsubscribeRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Turn notifications off in this browser (or it signed out)."""
    db = _require_db()
    existing = await db.notifier_by_endpoint(req.endpoint)
    if existing is not None and existing.get("user_id") == user_id:
        await db.delete_notifier(existing["id"])
        await notifier_manager.load()


@router.post(
    "", response_model=NotifierInfo, status_code=status.HTTP_201_CREATED
)
async def create_notifier(
    req: CreateNotifierRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    if req.type is NotifierType.browser_push:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A browser is turned on from that browser (POST /api/notifiers/push).",
        )
    db = _require_db()
    nid = uuid.uuid4().hex[:12]
    created_at = datetime.now(UTC).isoformat()
    await db.save_notifier(
        notifier_id=nid,
        type=req.type.value,
        label=req.label,
        config=req.config,
        created_at=created_at,
        user_id=user_id,
    )
    # Reload manager so the new target is live without restart
    await notifier_manager.load()
    return NotifierInfo(
        id=nid,
        type=req.type,
        label=req.label,
        config=req.config,
        enabled=True,
        created_at=created_at,
    )


@router.patch("/{notifier_id}", response_model=NotifierInfo)
async def update_notifier(
    notifier_id: str,
    req: UpdateNotifierRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    db = _require_db()
    rows = await db.load_notifiers(user_id)
    existing = next((r for r in rows if r["id"] == notifier_id), None)
    if existing is None:
        raise HTTPException(status_code=404, detail="notifier not found")
    updates: dict = {}
    if req.label is not None:
        updates["label"] = req.label
    if req.config is not None:
        updates["config"] = req.config
    if req.enabled is not None:
        updates["enabled"] = req.enabled
    if updates:
        await db.update_notifier(notifier_id, **updates)
        await notifier_manager.load()
    rows = await db.load_notifiers(user_id)
    updated = next((r for r in rows if r["id"] == notifier_id), None)
    assert updated is not None
    return _row_to_info(updated)


@router.delete("/{notifier_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_notifier(
    notifier_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    db = _require_db()
    # Resolved inside this account's rows first: a DELETE straight to the id
    # would remove anybody's, and answer 204 either way.
    rows = await db.load_notifiers(user_id)
    if not any(r["id"] == notifier_id for r in rows):
        raise HTTPException(status_code=404, detail="notifier not found")
    deleted = await db.delete_notifier(notifier_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="notifier not found")
    await notifier_manager.load()
