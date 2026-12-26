"""Telegram as a second way to get notifications and answer them. One bot, paired with one person's private chat.

The bot token lives in <data>/telegram-token (0600). It is part of every Bot API URL, so no exception or message
from here carries a URL: all HTTP goes through `_call`, which raises TelegramError with a scrubbed text.
Sidus only makes outgoing requests (getUpdates long poll, no webhook).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import asks
from ..config import settings
from . import db as ndb
from .buttons import Buttons

API = "https://api.telegram.org"
TOKEN_FILE = "telegram-token"
TOKEN_RE = re.compile(r"\d{3,20}:[A-Za-z0-9_-]{30,100}")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_TTL = 10 * 60
CODE_GUESSES = 5
BODY_SHOWN = 1500          # Telegram's own limit is 4096 per message
SEND_GAP = 1.0             # Telegram allows about one message a second to a chat
POLL_WAIT = 45
DISMISS = [{"text": "Dismiss", "callback_data": "dismiss"}]
HELP = "Reply to a specific notification (swipe or long-press it) to answer it. Nothing was sent."

# Each pattern has to stay linear on hostile input: scrub() runs on whole files in the runner's tick. So a pattern that
# can start at many places inside one run of characters only tries once per run: `(?<![...])` is the start of a run,
# and what follows walks forward to the first place a match could start.
_WORDS = r"password|passwd|secret|token|api[_-]?key|access[_-]?key"
_SECRETS = [re.compile(p, f) for p, f in [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    (r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,}", 0),                             # Telegram bot token
    (r"\b(sk|rk|pk)-[A-Za-z0-9_-]{16,}", 0),
    (r"\b(gh[pousr]_|github_pat_|glpat-|xox[abposr]-|hf_|tskey-)[A-Za-z0-9_-]{10,}", 0),
    (r"\b(AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[A-Za-z0-9_-]{30,}", 0),
    (r"(?<![A-Za-z0-9_-])(?:(?!\beyJ)[A-Za-z0-9_-])*+"                    # JWT
     r"(?P<hide>\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*)", 0),
    (r"(?<=Bearer )[A-Za-z0-9._~+/=-]{12,}", re.I),
    (r"(?<=Authorization: Basic )[A-Za-z0-9+/=_-]{8,}", re.I),
    (r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)", 0),                               # user:password in a URL
    # name=value and name: value, where the name has a secret word anywhere in it (AWS_SECRET_ACCESS_KEY)
    (rf"(?<![\w-])(?:(?!{_WORDS})[\w-])*+(?:{_WORDS})[\w-]*+[\"']?\s*[:=]\s*[\"']?(?P<hide>[^\s\"',;]{{6,}})", re.I),
    # --password value: only flags named after a secret
    (r"(?<![\w-])(?:(?!--)[\w-])*+--(?:[\w-]*-)?(?:password|passwd|secret|token|api-?key|secret-key)[ \t]+[\"']?"
     r"(?P<hide>[^\s\"',;-][^\s\"',;]{5,})", re.I),
    # long random strings, hex keys
    (r"(?<![A-Za-z0-9+=])(?:\B[A-Za-z0-9+=])*+\b"
     r"(?P<hide>(?=[A-Za-z0-9+=]*\d)(?=[A-Za-z0-9+=]*[A-Za-z])[A-Za-z0-9+=]{32,})", 0),
    (r"(?<![\w-])(?:\B[\w-])*+\b(?P<hide>(?=[\w-]*[a-z])(?=[\w-]*[A-Z])(?=[\w-]*\d)[\w-]{40,})", 0),
]]


def _hide(m: re.Match) -> str:
    """Replaces the `hide` group if the pattern has one, else the whole match."""
    if "hide" not in m.re.groupindex:
        return "[hidden]"
    return m[0][:m.start("hide") - m.start()] + "[hidden]"


def scrub(text: str) -> str:
    for p in _SECRETS:
        text = p.sub(_hide, text)
    return text


def token_path(data_dir: str | os.PathLike) -> Path:
    return Path(data_dir) / TOKEN_FILE


class TelegramError(Exception):
    def __init__(self, msg: str, code: int = 0, retry_after: float = 0) -> None:
        super().__init__(msg)
        self.code, self.retry_after = code, retry_after


class Telegram:
    def __init__(self, notifier, data_dir: Path) -> None:
        self.n = notifier
        self.file = token_path(data_dir)
        self.buttons = Buttons(self)
        self.blocked_until = 0.0    # set by a 429
        self.status = {"sent": None, "polled": None, "error": None}
        self._errors = {"send": None, "poll": None}

    def _error(self, kind: str, msg: str | None) -> None:
        """Records or clears a "send" or "poll" error. status["error"] shows the new one, or what is left."""
        self._errors[kind] = msg
        self.status["error"] = msg or self._errors["send"] or self._errors["poll"]

    def _reset_status(self) -> None:
        self._errors.update(send=None, poll=None)
        self.status.update(sent=None, polled=None, error=None)

    # ---------- token and HTTP ----------

    def token(self) -> str | None:
        try:
            return self.file.read_text().strip() or None
        except OSError:
            return None

    def _http(self, url: str, body: dict, timeout: float) -> tuple[int, dict]:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "sidus-notify"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https address
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            except ValueError:
                return e.code, {}

    def _call(self, method: str, params: dict | None = None, timeout: float = 15, token: str | None = None):
        token = token or self.token()
        if not token:
            raise TelegramError("No bot token is set.")
        try:
            code, r = self._http(f"{API}/bot{token}/{method}", params or {}, timeout)
        except Exception as e:  # noqa: BLE001 - the text of these can hold the URL, so only the type is kept
            raise TelegramError(f"Couldn't reach Telegram ({type(e).__name__}).") from None
        if r.get("ok"):
            return r.get("result")
        wait = float((r.get("parameters") or {}).get("retry_after") or 0)
        if code == 429:
            wait = wait or 30
            self.blocked_until = time.time() + wait
        why = scrub(str(r.get("description") or "error").replace(token, "[hidden]"))[:200]
        raise TelegramError(f"Telegram {code}: {why}", code, wait)

    # ---------- setup and pairing ----------

    def _forget(self, *extra: str) -> None:
        with self.n.lock:
            c = self.n.con()
            for k in ("user", "chat", "who", "paired_at", "after", "code", "code_expires", "guesses", *extra):
                ndb.kv_set(c, f"tg.{k}", None)
            c.execute("DELETE FROM tg_sent")
            c.execute("DELETE FROM tg_buttons")

    def set_token(self, token: str) -> str:
        """Checks the token with Telegram and stores it. Ends any pairing. Returns the bot's username."""
        token = token.strip()
        if not TOKEN_RE.fullmatch(token):
            raise ValueError("That doesn't look like a bot token. Copy it from @BotFather.")
        bot = str(self._call("getMe", token=token).get("username") or "")
        self._call("deleteWebhook", token=token)   # getUpdates doesn't work while a webhook is set
        self._forget("offset", "bot")
        self.file.unlink(missing_ok=True)
        with os.fdopen(os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(token)
        self.n.q(ndb.kv_set, "tg.bot", bot)
        self.blocked_until = 0.0
        self._reset_status()
        return bot

    def remove_token(self) -> None:
        self.file.unlink(missing_ok=True)
        self._forget("offset", "bot")
        self._reset_status()

    def new_code(self) -> None:
        if not self.token():
            raise ValueError("Set the bot token first.")
        if self.n.q(ndb.kv_get, "tg.chat"):
            raise ValueError("Already paired. Unpair first.")
        self.n.q(ndb.kv_set, "tg.code", "".join(secrets.choice(CODE_ALPHABET) for _ in range(8)))
        self.n.q(ndb.kv_set, "tg.code_expires", str(time.time() + CODE_TTL))
        self.n.q(ndb.kv_set, "tg.guesses", "0")

    def unpair(self) -> None:
        self._forget()

    def view(self) -> dict:
        get = lambda k: self.n.q(ndb.kv_get, f"tg.{k}")  # noqa: E731
        configured, paired_at, expires = bool(self.token()), get("paired_at"), float(get("code_expires") or 0)
        code = get("code")
        return {"configured": configured, "bot": get("bot"), "paired": configured and bool(get("chat")),
                "who": get("who"), "paired_at": float(paired_at) if paired_at else None,
                "code": {"code": code, "expires": expires} if code and expires > time.time() else None,
                "status": self.status}

    def _try_pair(self, m: dict, text: str) -> None:
        code = self.n.q(ndb.kv_get, "tg.code")
        if not code or time.time() > float(self.n.q(ndb.kv_get, "tg.code_expires", "0")) or text == "/start":
            return
        given = text.removeprefix("/start ").replace(" ", "").replace("-", "").upper()
        if not secrets.compare_digest(given.encode(), code.encode()):
            guesses = int(self.n.q(ndb.kv_get, "tg.guesses", "0")) + 1
            self.n.q(ndb.kv_set, "tg.guesses", str(guesses))
            if guesses >= CODE_GUESSES:
                self.n.q(ndb.kv_set, "tg.code", None)
            return
        user, chat = m["from"], m["chat"]["id"]
        with self.n.lock:
            c = self.n.con()
            last = c.execute("SELECT COALESCE(MAX(id), 0) FROM notes").fetchone()[0]
            for k, v in (("user", user["id"]), ("chat", chat), ("paired_at", time.time()), ("after", last),
                         ("who", user.get("username") or user.get("first_name") or user["id"])):
                ndb.kv_set(c, f"tg.{k}", str(v))
            ndb.kv_set(c, "tg.code", None)
        self._say(chat, f"Paired with Sidus on {settings.hostname}.")

    # ---------- sending ----------

    def _say(self, chat, text: str) -> None:
        """A short answer from the bot. Losing one is fine, so errors are only recorded."""
        try:
            self._call("sendMessage", {"chat_id": int(chat), "text": scrub(text)[:4000]})
        except TelegramError as e:
            self._error("send", str(e))

    def send_pending(self, gap: float = SEND_GAP) -> int:
        """Sends notes made since pairing that Telegram doesn't have yet. Returns how many were sent."""
        chat = self.n.q(ndb.kv_get, "tg.chat")
        if not chat or not self.token() or time.time() < self.blocked_until:
            return 0
        after = int(self.n.q(ndb.kv_get, "tg.after", "0"))
        sent = 0
        for n in self.n.q(ndb.tg_unsent, after):
            text = self._owner_ping(n) if self.n.setting("telegram_approvals_waiting") else self.message(n)
            if text is None:
                # Advance the cursor so ordinary notes stay in the web list without being retried forever.
                self.n.q(ndb.tg_mark, n["id"], None)
                continue
            if sent and self.n.stop.wait(gap):
                break
            params = {"chat_id": int(chat), "text": text, "disable_notification": n["quiet"],
                      "link_preview_options": {"is_disabled": True}}
            group = None
            if n["state"] in ("open", "info"):
                rows = []
                if made := self.buttons.for_note(n, chat):
                    params["text"], rows, group = made
                params["reply_markup"] = {"inline_keyboard": [*rows, DISMISS]}
            try:
                mid = self._call("sendMessage", params)["message_id"]
            except TelegramError as e:
                self.buttons.drop(group)
                if e.code != 400:
                    raise
                self._error("send", str(e))
                mid = None   # Telegram will never take this one; don't retry it forever
            if self.n.q(ndb.kv_get, "tg.chat") != chat:
                break        # unpaired meanwhile
            self.n.q(ndb.tg_mark, n["id"], mid)
            self.buttons.sent(group, mid)
            sent += mid is not None
        if sent:
            self.status["sent"] = time.time()
        return sent

    def _owner_ping(self, n: dict) -> str | None:
        """The message for an owner decision or question, or None for a note that doesn't ping."""
        from .service import excerpt, session_ping
        key, lower = str(n.get("target_key") or ""), str(n.get("title") or "").lower()
        if key == "test" or (not key and n.get("level") == "needs"):   # Send a test, and sidus-notify --level needs
            return self.message(n)
        if key.startswith("wait:"):
            wanted = ("needs your ok", "needs your approval", "needs your reply", "hire request:",
                      "task is waiting on you", "has a question")
            return self.message(n) if any(w in lower for w in wanted) else None
        if n.get("source") == "session":
            target = n.get("target") or {}
            label = re.sub(r" (needs your approval|is waiting for you)$", "", n["title"])
            asked = asks.pending().get(target.get("sid") or "", [])
            ask = next((a for a in asked if a["kind"] == "question"), None)
            if ask or "ping" not in target:   # the open question, or a note from before pings were stored
                ping = session_ping(label, n.get("body") or "", ask=ask)
            else:
                ping = target["ping"]
            return self.message({**n, "title": ping["title"], "body": ping["text"]}) if ping else None
        if key.startswith("agent-event:") and n.get("target"):
            return self.message({**n, "title": f"{n['source']} has a question",
                                 "body": excerpt(scrub(n.get("body") or ""), 300)})
        return None

    @staticmethod
    def message(n: dict) -> str:
        title, body = scrub(n["title"]), scrub(n["body"])
        if len(body) > BODY_SHOWN:   # a session's question is at the end of what it said
            body = "…" + body[-BODY_SHOWN:] if n["source"] == "session" else body[:BODY_SHOWN] + "…"
        text = f"{title}\n\n{body}" if body else title
        link = scrub(n["link"] or "")   # after the body is cut, so it is never lost
        return f"{text}\n\n{link}" if link and link not in text else text

    # ---------- receiving ----------

    def poll_once(self, wait: int = POLL_WAIT) -> None:
        token = self.token()
        if not token:
            return
        offset = int(self.n.q(ndb.kv_get, "tg.offset", "0"))
        updates = self._call("getUpdates", {"offset": offset, "timeout": wait,
                                            "allowed_updates": ["message", "callback_query"]}, timeout=wait + 25)
        if self.token() != token:
            return   # the bot was changed while waiting
        self.status["polled"] = time.time()
        self._error("poll", None)
        for u in updates:
            # Saved before handling: a crash may lose a reply, but a restart never types one twice.
            self.n.q(ndb.kv_set, "tg.offset", str(int(u["update_id"]) + 1))
            try:
                if "message" in u:
                    self._on_message(u["message"])
                elif "callback_query" in u:
                    self._on_button(u["callback_query"])
            except (KeyError, TypeError, ValueError) as e:
                self._error("poll", f"Telegram update: {type(e).__name__}")

    def _is_owner(self, sender: dict, chat: dict) -> bool:
        return (chat.get("type") == "private" and str(chat.get("id")) == self.n.q(ndb.kv_get, "tg.chat")
                and str(sender.get("id")) == self.n.q(ndb.kv_get, "tg.user"))

    def _on_message(self, m: dict) -> None:
        from .service import REPLAY_WINDOW
        sender, chat, text = m.get("from") or {}, m.get("chat") or {}, (m.get("text") or "").strip()
        if abs(time.time() - m.get("date", 0)) > REPLAY_WINDOW or sender.get("is_bot"):
            return
        if not self.n.q(ndb.kv_get, "tg.chat"):
            if chat.get("type") == "private" and text:
                self._try_pair(m, text)
            return
        if not self._is_owner(sender, chat):
            return
        to = (m.get("reply_to_message") or {}).get("message_id")
        note = self.n.q(ndb.tg_note, to) if to else None
        if note is None or not text:
            self._say(chat["id"], HELP)
            return
        error = self.n.answer(note, text)
        self._say(chat["id"], error or "Sent.")

    def _on_button(self, c: dict) -> None:
        msg, sender = c.get("message") or {}, c.get("from") or {}
        owner = self._is_owner(sender, msg.get("chat") or {}) and not sender.get("is_bot")
        if c.get("data") != "dismiss":
            self.buttons.press(c, owner)
            return
        if not owner:
            return
        self.buttons.drop_message(msg.get("message_id"))
        note = self.n.q(ndb.tg_note, msg.get("message_id"))
        n = self.n.q(ndb.get, note) if note else None
        if n and n["state"] in ("open", "info"):
            self.n.q(ndb.set_state, note, "closed")
            self.n.wake.set()
        try:
            self._call("answerCallbackQuery", {"callback_query_id": c["id"], "text": "Dismissed" if n else "Gone"})
            self._call("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"]})
        except TelegramError as e:
            self._error("send", str(e))

    # ---------- threads (their own, so a slow or unreachable Telegram never holds up the relay) ----------

    def send_loop(self) -> None:
        while not self.n.stop.wait(2):
            try:
                if self.send_pending():
                    self._error("send", None)
            except TelegramError as e:
                self._error("send", str(e))
                self.n.stop.wait(e.retry_after or 30)

    def poll_loop(self) -> None:
        while not self.n.stop.is_set():
            if not self.token():
                self.n.stop.wait(5)
                continue
            try:
                self.poll_once()
                self.n.stop.wait(1)
            except TelegramError as e:
                self._error("poll", str(e))
                self.n.stop.wait(e.retry_after or 15)
