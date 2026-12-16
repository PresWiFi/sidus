"""/api/notify: the Phone page. Pair the phone app, see what was sent, send a test."""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from . import crypto
from . import db as ndb
from .service import notifier

router = APIRouter(prefix="/api/notify")


def _view(limit: int, before: int | None) -> dict:
    key = notifier.key()
    paired_at = notifier.q(ndb.kv_get, "paired_at")
    return {
        "paired": bool(key), "paired_at": float(paired_at) if paired_at else None,
        "relay": notifier.relay, "status": notifier.status,
        "settings": {"sessions": notifier.setting("sessions")},
        "feeds": [n for n, _ in notifier.feeds],
        "notes": notifier.q(ndb.recent, limit, before),
    }


@router.get("")
async def get_notify(limit: int = Query(50, ge=1, le=200), before: int | None = None):
    return await asyncio.to_thread(_view, limit, before)


@router.get("/pairing")
async def pairing():
    """The key, for the QR code and for typing in. Only shown to the signed-in owner."""
    key = await asyncio.to_thread(notifier.key)
    if not key:
        raise HTTPException(404, "No phone is paired. Pair one first.")
    return {"code": crypto.grouped(key), "qr": crypto.qr_text(key, notifier.relay)}


@router.post("/pair")
async def pair():
    try:
        key = await asyncio.to_thread(notifier.pair)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"code": crypto.grouped(key), "qr": crypto.qr_text(key, notifier.relay)}


@router.post("/unpair")
async def unpair():
    await asyncio.to_thread(notifier.unpair)
    return {"ok": True}


@router.post("/test")
async def test():
    note = await asyncio.to_thread(notifier.add, "Test from Sidus",
                                   f"Sent {time.strftime('%Y-%m-%d %H:%M')} from the Phone page.", source="sidus")
    return {"id": note}


class SettingsIn(BaseModel):
    sessions: bool


@router.put("/settings")
async def put_settings(body: SettingsIn):
    await asyncio.to_thread(notifier.set_setting, "sessions", body.sessions)
    return {"ok": True}


class ReplyIn(BaseModel):
    text: str


@router.post("/notes/{note_id}/reply")
async def reply(note_id: int, body: ReplyIn):
    """Answer from the Phone page itself (same path as a reply from the phone)."""
    error = await asyncio.to_thread(notifier.answer, note_id, body.text)
    if error:
        raise HTTPException(409, error)
    return {"ok": True}


@router.post("/notes/{note_id}/dismiss")
async def dismiss(note_id: int):
    n = await asyncio.to_thread(notifier.q, ndb.get, note_id)
    if not n:
        raise HTTPException(404, "No such notification")
    if n["state"] in ("open", "info"):
        await asyncio.to_thread(notifier.q, ndb.set_state, note_id, "closed")
        notifier.wake.set()
    return {"ok": True}
