"""Telegram buttons that decide something (pm/decisions.py says what). Off by default.

A button holds only a random token. What it does is in notify.db, under the token's hash: one item, one action, the
state the item was in when it was shown, one chat and message, and an expiry. A tap counts when it comes from the
paired user in the paired chat, on that message, once, in time, and while the item is still in that state. Every tap
is recorded in pm.db's activity log before anything happens.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import db as ndb

SETTING = "telegram_buttons"
TTL = 24 * 3600
CONFIRM_TTL = 2 * 60
STRANGER_LOG_GAP = 60      # a stranger can't fill the log
TEXT_MAX = 3500            # Telegram allows 4096 UTF-16 units
OPEN_SIDUS = "Open it in Sidus."


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def clip(text: str, limit: int = TEXT_MAX) -> str:
    raw = text.encode("utf-16-le", "replace")
    return text if len(raw) <= 2 * limit else raw[:2 * limit].decode("utf-16-le", "ignore") + "… (cut)"


class Buttons:
    def __init__(self, telegram) -> None:
        self.t, self.n = telegram, telegram.n
        self._stranger = 0.0

    @staticmethod
    def _runner():
        from ..pm import api
        return api.runner()

    # ---------- the setting ----------

    def on(self) -> bool:
        return self.n.setting(SETTING, False)

    def problem(self) -> str | None:
        """Why buttons can't be used now: an agent could get at the bot token or the databases."""
        from ..pm import decisions
        return decisions.problem(self._runner())

    def set(self, on: bool) -> None:
        if on and (why := self.problem()):
            raise ValueError(why)
        self.n.set_setting(SETTING, on)
        if not on:
            self.n.q(lambda c: c.execute("DELETE FROM tg_buttons"))
        self._runner().d.log("approval", f"You turned Telegram buttons {'on' if on else 'off'}")

    # ---------- sending ----------

    def for_note(self, n: dict, chat: str) -> tuple[str, list, str | None] | None:
        """(text, keyboard rows, group) for a notification about something that can be decided, else None."""
        from ..pm import decisions
        try:
            if not self.on() or not (item := decisions.item_of(n)) or self.problem():
                return None
            offer = decisions.offer(self._runner(), item)
        except Exception as e:  # noqa: BLE001 - it is still sent, without buttons
            self.t._error("send", f"Telegram buttons: {type(e).__name__}")
            return None
        return self._show(offer, n["id"], item, chat, n["link"]) if offer else None

    def _show(self, offer, note: int, item: str, chat: str, link: str | None, message_id: int | None = None):
        from .telegram import scrub
        text = clip(scrub(offer.text)) + (f"\n\n{scrub(link)}" if link else "")
        if not offer.buttons:
            return text, [], None
        group, rows = secrets.token_hex(8), []
        expires = time.time() + (CONFIRM_TTL if offer.confirming else TTL)
        with self.n.lock:
            for label, action in offer.buttons:
                token = secrets.token_urlsafe(24)   # Telegram allows 64 bytes
                self.n.con().execute(
                    "INSERT INTO tg_buttons (token, grp, note_id, item, action, state, answers, chat, message_id, expires) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)", (_hash(token), group, note, item, action, offer.state,
                                                     json.dumps(offer.answers), str(chat), message_id, expires))
                rows.append([{"text": clip(scrub(label), 60), "callback_data": token}])
        return text, rows, group

    def sent(self, group: str | None, message_id: int | None) -> None:
        if group:
            self.n.q(lambda c: c.execute("UPDATE tg_buttons SET message_id=? WHERE grp=?", (message_id, group)))

    def drop(self, group: str | None) -> None:
        if group:
            self.n.q(lambda c: c.execute("DELETE FROM tg_buttons WHERE grp=?", (group,)))

    def drop_message(self, message_id: int | None) -> None:
        self.n.q(lambda c: c.execute("DELETE FROM tg_buttons WHERE message_id=?", (message_id,)))

    # ---------- a tap ----------

    def _log(self, text: str) -> None:
        self._runner().d.log("approval", f"Telegram button: {text}")

    def _claim(self, token: str, chat: str, message_id) -> tuple[dict | None, str]:
        """The button's row, now used along with the ones next to it. Or None and why it is refused."""
        with self.n.lock:
            c = self.n.con()
            r = c.execute("SELECT * FROM tg_buttons WHERE token=?", (_hash(token),)).fetchone()
            if not r:
                return None, "This button isn't valid any more."
            if r["message_id"] is None:
                return None, "Not ready yet. Tap it again."
            if r["used"]:
                return None, "This was already used."
            if r["chat"] != chat or r["message_id"] != message_id:
                return None, "This button belongs to another message."
            if time.time() >= r["expires"]:
                return None, "This button has expired."
            used = c.execute("UPDATE tg_buttons SET used=? WHERE grp=? AND used IS NULL", (time.time(), r["grp"])).rowcount
            if not used:   # another process was first
                return None, "This was already used."
            return dict(r), ""

    def press(self, c: dict, owner: bool) -> None:
        msg, token = c.get("message") or {}, c.get("data")
        if not owner:
            if time.time() - self._stranger >= STRANGER_LOG_GAP:
                self._stranger = time.time()
                self._log(f"refused, not from the owner's chat (user {(c.get('from') or {}).get('id')}, "
                          f"chat {(msg.get('chat') or {}).get('id')})")
            return
        chat, mid = str(msg["chat"]["id"]), msg.get("message_id")
        if not self.on():
            row, why = None, "Buttons are turned off."
        elif why := self.problem():
            row = None
        else:
            row, why = self._claim(str(token), chat, mid)
        if not row:
            self._log(f"refused, {why}")
            self._toast(c, f"{why} {OPEN_SIDUS}")
            return
        self._log(f"user {c['from']['id']} tapped {row['action']} on {row['item']}")
        self._decide(c, row, chat, mid)

    def _decide(self, c: dict, row: dict, chat: str, mid: int) -> None:
        from ..pm import decisions
        note = self.n.q(ndb.get, row["note_id"])
        link = note["link"] if note else None
        try:
            done, nxt = decisions.decide(self._runner(), row["item"], row["action"], row["state"], json.loads(row["answers"]))
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the owner hears that it didn't work
            why = str(e) if isinstance(e, ValueError) else f"It failed ({type(e).__name__})."
            self._log(f"{row['action']} on {row['item']} not done: {why}")
            self._edit(chat, mid, f"{decisions.visible(why)[:500]}\n{OPEN_SIDUS}" + (f"\n\n{link}" if link else ""), [])
            self._toast(c, "Not done.")
            return
        if nxt:
            text, rows, _ = self._show(nxt, row["note_id"], row["item"], chat, link, mid)
            if not nxt.confirming:
                from .telegram import DISMISS
                rows = [*rows, DISMISS]
            self._edit(chat, mid, text, rows)
            self._toast(c, "")
            return
        self._log(f"{row['action']} on {row['item']} done: {done}")
        if note and note["state"] in ("open", "info"):
            self.n.q(ndb.set_state, note["id"], "answered" if note["target"] else "closed", answer=done)
            if (w := self.n.watch.get((note["target"] or {}).get("name"))):
                w["notified"] = True   # as in Notifier.answer
            self.n.wake.set()
        self._edit(chat, mid, f"{decisions.visible(note['title']) if note else row['item']}\n\n{decisions.visible(done)}" + (f"\n\n{link}" if link else ""), [])
        self._toast(c, "Done")

    def _edit(self, chat: str, mid: int, text: str, rows: list) -> None:
        from .telegram import TelegramError, scrub
        try:
            self.t._call("editMessageText", {"chat_id": int(chat), "message_id": mid, "text": scrub(text),
                                             "link_preview_options": {"is_disabled": True},
                                             "reply_markup": {"inline_keyboard": rows}})
        except TelegramError as e:
            self.t._error("send", str(e))

    def _toast(self, c: dict, text: str) -> None:
        from .telegram import TelegramError
        try:
            self.t._call("answerCallbackQuery", {"callback_query_id": c["id"], "text": text[:190]})
        except TelegramError as e:
            self.t._error("send", str(e))
