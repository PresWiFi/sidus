"""/api/notify: the Phone page. Pair the phone app, see what was sent, send a test."""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from . import crypto
from . import db as ndb
from .service import notifier
from .telegram import TelegramError

router = APIRouter(prefix="/api/notify")


def _telegram_view() -> dict:
    t = notifier.telegram
    return {**t.view(), "buttons": {"on": t.buttons.on(), "problem": t.buttons.problem()}}


def _exposed() -> list[dict]:
    from ..pm import api as pm_api, decisions   # as in buttons.py: pm imports notify
    return decisions.exposed(pm_api.runner())


def _view(limit: int, before: int | None) -> dict:
    key = notifier.key()
    paired_at = notifier.q(ndb.kv_get, "paired_at")
    return {
        "paired": bool(key), "paired_at": float(paired_at) if paired_at else None,
        "relay": notifier.relay, "status": notifier.status,
        "settings": {"sessions": notifier.setting("sessions"),
                     "telegram_approvals_waiting": notifier.setting("telegram_approvals_waiting")},
        "feeds": [n for n, _ in notifier.feeds],
        "telegram": _telegram_view(),
        "exposed": _exposed(),     # only here: the guard in app.py lets in the owner's web sign-in alone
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


async def _telegram(fn, *args):
    try:
        await asyncio.to_thread(fn, *args)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except TelegramError as e:
        raise HTTPException(502, str(e))
    return await asyncio.to_thread(_telegram_view)


@router.put("/telegram/token")
async def telegram_token(request: Request):
    # Read by hand: FastAPI's validation errors repeat the input, which would send the token back.
    try:
        token = (await request.json())["token"]
        assert isinstance(token, str)
    except (ValueError, KeyError, TypeError, AssertionError):
        raise HTTPException(422, "Send {\"token\": \"...\"}.")
    return await _telegram(notifier.telegram.set_token, token)


@router.delete("/telegram/token")
async def telegram_remove():
    return await _telegram(notifier.telegram.remove_token)


@router.post("/telegram/code")
async def telegram_code():
    return await _telegram(notifier.telegram.new_code)


@router.post("/telegram/unpair")
async def telegram_unpair():
    return await _telegram(notifier.telegram.unpair)


class ButtonsIn(BaseModel):
    on: bool


@router.put("/telegram/buttons")
async def telegram_buttons(body: ButtonsIn):
    return await _telegram(notifier.telegram.buttons.set, body.on)


@router.post("/test")
async def test():
    note = await asyncio.to_thread(notifier.add, "Test from Sidus",
                                   f"Sent {time.strftime('%Y-%m-%d %H:%M')} from the Phone page.", source="sidus",
                                   target_key="test")
    return {"id": note}


class SettingsIn(BaseModel):
    sessions: bool | None = None
    telegram_approvals_waiting: bool | None = None


@router.put("/settings")
async def put_settings(body: SettingsIn):
    if body.sessions is not None:
        await asyncio.to_thread(notifier.set_setting, "sessions", body.sessions)
    if body.telegram_approvals_waiting is not None:
        await asyncio.to_thread(notifier.set_setting, "telegram_approvals_waiting", body.telegram_approvals_waiting)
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
