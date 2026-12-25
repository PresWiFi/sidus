"""The phone side of Sidus: collects notifications, sends them through the relay and Telegram (telegram.py), and acts
on replies.

Sources:
- `sidus-notify` (any script on this machine) and the Phone page's test button write notes to notify.db.
- Sessions: a Claude or Codex session that worked for a while and is now waiting, with nobody attached.
- Agents: "needs you" events and failed runs from agents.db.
- Feeds: commands in SIDUS_NOTIFY_FEEDS (e.g. `cc=ssh cc cc-feed`) that print JSON lines, polled every minute.

Messages are sealed with the pairing key (crypto.py); the relay only sees ciphertext. Sidus -> phone uses the `note`
kind, phone -> Sidus the `reply` kind. Every message is JSON with "v": 1 and a type "t":

  note   {id, ts, src, level, title, body, link, quiet, reply, state, answer, error, updated, host}
         The phone keeps the newest copy of each id; the same id comes again when its state changes.
  reply  {mid, at, id, text}   answer note `id` (typed into the session, or given to the agent)
  sync   {mid, at, after}      send again what came after note `after` (last 7 days)
  dismiss{mid, at, id}         close note `id`

Phone messages carry a random `mid` (seen once only) and `at` (ms); anything older than REPLAY_WINDOW is ignored.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import asks, tmux
from ..config import env, settings
from . import crypto
from . import db as ndb
from .telegram import Telegram, scrub

REPLAY_WINDOW = 15 * 60          # seconds; phone messages outside it (either way) are dropped
REPLY_MAX = 4000
POLL_WAIT = 45
FEED_EVERY = 60
WAIT_AFTER_IDLE = 15             # a session must stay waiting this long before the phone hears about it
MIN_BUSY = 20                    # and must have worked at least this long (skips quick answers)
APPROVAL_WORDS = ("approval needed", "needs blake", "needs you", "approve")   # the note's title on the web and phone
# What pings Telegram when it is limited to approvals and questions.
APPROVAL_LINES = ("approval needed", "needs blake", "i need your approval")
APPROVAL_REQUESTS = ("please approve ", "can you approve ", "could you approve ", "would you approve ", "approve this ")
SIGNOFF = re.compile(r"(let me know|tell me|just (say|tell|let)|your call|please (let me know|confirm|advise|decide)|"
                     r"i['’]?ll wait|i will wait|i['’]?m waiting|waiting (for|on) |thanks)\b", re.I)
PING_MAX = 500
WAITING_TEXT = "Claude Code is waiting for your reply."


def _plain(line: str) -> str:
    """A line without its markdown: **, headings, quotes, list markers."""
    return re.sub(r"^(?:[\s>#~|+-]|\d+[.)]\s|\[[ x]?\])+", "", re.sub(r"[*_`]", "", line)).lower()


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def approval_request(text: str) -> str:
    """The reply from the line that asks for approval on, or ""."""
    lines = text.strip().split("\n")
    for i, line in enumerate(lines):
        if _plain(line).startswith(APPROVAL_LINES):
            return "\n".join(lines[i:]).strip()
    last = (_paragraphs(text) or [""])[-1]
    return last if _plain(last).startswith(APPROVAL_REQUESTS) else ""


def owner_question(text: str) -> str:
    """The closing question, or "". A short "Let me know." after it doesn't hide it."""
    for paragraph in reversed(_paragraphs(text)):
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        while sentences and len(sentences[-1]) < 150 and "?" not in sentences[-1] and SIGNOFF.match(_plain(sentences[-1])):
            sentences.pop()
        if sentences:
            rest = paragraph[:paragraph.rfind(sentences[-1]) + len(sentences[-1])]
            return rest if rest.rstrip(" \t*_`~\"'”’)]").endswith("?") else ""
    return ""


def excerpt(text: str, limit: int = PING_MAX) -> str:
    """Keeps the end, which is where a question is."""
    return text if len(text) <= limit else "…" + text[1 - limit:]


def _approval_excerpt(text: str) -> str:
    if len(text) <= PING_MAX:
        return text
    end = text.rfind("?") + 1
    if end <= PING_MAX:
        return text[:PING_MAX - 1] + "…"
    return text.split("\n")[0][:150] + "\n" + excerpt(text[:end], PING_MAX - 151)


def session_ping(label: str, text: str, waiting: bool = False, ask: dict | None = None) -> dict | None:
    """What Telegram says about a waiting session, or None if it isn't asking for anything."""
    title = f"{label} is waiting for you"
    if ask:
        asked = [str(q.get("question") or "") for q in (ask.get("input") or {}).get("questions") or []]
        if body := scrub("\n".join(q for q in asked if q)):   # scrubbed before cutting, so no secret is split
            return {"title": title, "text": excerpt(body, 1400)}
    text = scrub(text)
    if approval := approval_request(text):
        return {"title": f"{label} needs your approval", "text": _approval_excerpt(approval)}
    if question := owner_question(text):
        return {"title": title, "text": excerpt(question)}
    return {"title": title, "text": WAITING_TEXT} if waiting else None


def _feeds(value: str) -> list[tuple[str, list[str]]]:
    """SIDUS_NOTIFY_FEEDS: name=command pairs separated by ';'."""
    out = []
    for part in (value or "").split(";"):
        name, _, cmd = part.partition("=")
        name, cmd = name.strip(), cmd.strip()
        if name and cmd:
            out.append((name[:40], shlex.split(cmd)))
    return out


class Notifier:
    def __init__(self, data_dir: Path, relay: str | None = None, feeds: str | None = None) -> None:
        self.path = ndb.db_path(data_dir)
        self.relay = (relay if relay is not None else env("NOTIFY_RELAY", "")).strip().rstrip("/")
        self.feeds = _feeds(feeds if feeds is not None else env("NOTIFY_FEEDS", ""))
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self._con: sqlite3.Connection | None = None
        self.status = {"sent": None, "polled": None, "phone": None, "error": None,
                       "feeds": {n: {"ok": None, "at": None, "error": None} for n, _ in self.feeds}}
        self.watch: dict[str, dict] = {}   # tmux session name -> what the session watcher knows
        self.threads: list[threading.Thread] = []
        self.telegram = Telegram(self, data_dir)

    # ---------- database ----------

    def con(self) -> sqlite3.Connection:
        if self._con is None:
            self._con = ndb.connect(self.path, shared=True)
        return self._con

    def q(self, fn, *args, **kw):
        with self.lock:
            return fn(self.con(), *args, **kw)

    def add(self, title: str, body: str = "", **kw) -> int:
        note = self.q(ndb.add, title, body, **kw)
        self.wake.set()
        return note

    def sync_waiting(self, items: dict, new: list) -> None:
        """The project manager's items that wait on the owner: a note for each new one, and the notes of those that
        no longer wait are closed. The notes have no reply target, so a reply can't act on anything."""
        with self.lock:
            c = self.con()
            have = {r[0] for r in c.execute("SELECT target_key FROM notes WHERE target_key LIKE 'wait:%' AND state = 'info'")}
            for k in new:
                if f"wait:{k}" not in have:
                    ndb.add(c, items[k]["title"], items[k]["body"], level="needs", link=items[k]["link"],
                            target_key=f"wait:{k}")
            for key in have - {f"wait:{k}" for k in items}:
                ndb.set_state(c, c.execute("SELECT id FROM notes WHERE target_key = ? AND state = 'info'",
                                           (key,)).fetchone()[0], "closed")
            # Their tabs going idle is the same item, not another one to announce.
            ndb.kv_set(c, "waiting_sessions", json.dumps([v["session"] for v in items.values() if v and v["session"]]))
        self.wake.set()

    def key(self) -> str | None:
        return self.q(ndb.kv_get, "key")

    def setting(self, name: str, default: bool = True) -> bool:
        v = self.q(ndb.kv_get, f"set.{name}")
        return default if v is None else v == "1"

    def set_setting(self, name: str, on: bool) -> None:
        self.q(ndb.kv_set, f"set.{name}", "1" if on else "0")

    # ---------- pairing ----------

    def pair(self) -> str:
        """A new key. Any phone paired before stops receiving."""
        if not self.relay:
            raise ValueError("Set SIDUS_NOTIFY_RELAY to your relay's address first.")
        key = crypto.new_key()
        cursor = self._relay_last(crypto.box(key))
        with self.lock:
            c = self.con()
            ndb.kv_set(c, "key", key)
            ndb.kv_set(c, "reply_cursor", str(cursor))
            ndb.kv_set(c, "paired_at", str(time.time()))
            c.execute("UPDATE notes SET pushed = 1")  # the new phone asks for history with a sync
        self.status["phone"] = None
        self.wake.set()
        return key

    def unpair(self) -> None:
        with self.lock:
            c = self.con()
            for k in ("key", "reply_cursor", "paired_at"):
                ndb.kv_set(c, k, None)
        self.status["phone"] = None

    # ---------- relay ----------

    def _http(self, url: str, body: dict | None = None, timeout: float = 15) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                     headers={"Content-Type": "application/json", "User-Agent": "sidus-notify"})
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - relay URL is configured, https
            return json.loads(r.read())

    def _relay_last(self, box: str) -> int:
        try:
            return int(self._http(f"{self.relay}/v1/{box}/{crypto.KIND_REPLY}?after=0&wait=0")["last"])
        except Exception:  # noqa: BLE001 - offline relay: start from 0; replies are deduplicated anyway
            return 0

    def message(self, n: dict) -> dict:
        return {"v": 1, "t": "note", "host": settings.hostname, "id": n["id"], "ts": n["ts"], "src": n["source"],
                "level": n["level"], "title": n["title"], "body": n["body"], "link": n["link"], "quiet": n["quiet"],
                "reply": bool(n["target"]), "state": n["state"], "answer": n["answer"], "error": n["answer_error"],
                "updated": n["updated"]}

    def send_pending(self) -> int:
        """Posts notes the phone hasn't seen in their current state. Returns how many were sent."""
        key = self.key()
        if not key or not self.relay:
            return 0
        box, sent = crypto.box(key), 0
        for n in self.q(ndb.unpushed):
            blob = crypto.seal(key, crypto.KIND_NOTE, json.dumps(self.message(n), separators=(",", ":")))
            self._http(f"{self.relay}/v1/{box}/{crypto.KIND_NOTE}", {"blob": blob})
            self.q(ndb.mark_pushed, n["id"], n["updated"])
            sent += 1
        if sent:
            self.status["sent"] = time.time()
        return sent

    def poll_once(self, wait: int = POLL_WAIT) -> int:
        key = self.key()
        if not key or not self.relay:
            return 0
        box = crypto.box(key)
        after = int(self.q(ndb.kv_get, "reply_cursor", "0"))
        r = self._http(f"{self.relay}/v1/{box}/{crypto.KIND_REPLY}?after={after}&wait={wait}", timeout=wait + 25)
        self.status["polled"] = time.time()
        if self.key() != key:
            return 0  # re-paired while waiting
        handled = 0
        for m in r.get("msgs", []):
            plain = crypto.open_blob(key, crypto.KIND_REPLY, m.get("blob", ""))
            if plain is not None:
                handled += self.handle(plain)
        self.q(ndb.kv_set, "reply_cursor", str(max(after, int(r.get("last", after)))))
        return handled

    # ---------- messages from the phone ----------

    def handle(self, plain: str) -> int:
        try:
            m = json.loads(plain)
            mid, at, kind = str(m["mid"])[:64], int(m["at"]) / 1000, m["t"]
        except (ValueError, KeyError, TypeError):
            return 0
        if m.get("v") != 1 or not mid or abs(time.time() - at) > REPLAY_WINDOW or not self.q(ndb.first_seen, mid):
            return 0
        self.status["phone"] = time.time()
        if kind == "sync":
            self.q(ndb.resend_after, int(m.get("after") or 0))
        elif kind == "reply":
            self.answer(int(m.get("id") or 0), str(m.get("text") or ""))
        elif kind == "dismiss":
            n = self.q(ndb.get, int(m.get("id") or 0))
            if n and n["state"] in ("open", "info"):
                self.q(ndb.set_state, n["id"], "closed")
        else:
            return 0
        self.wake.set()
        return 1

    def answer(self, note_id: int, text: str) -> str | None:
        """Delivers a reply. Returns an error message, or None when it was delivered."""
        text = text.strip()[:REPLY_MAX]
        n = self.q(ndb.get, note_id)
        if not n or not text:
            return "Nothing to answer."
        error = None
        if n["state"] != "open" or not n["target"]:
            error = "This was already answered or closed." if n["target"] else "This notification doesn't take a reply."
        else:
            t = n["target"]
            try:
                if t.get("kind") == "tmux":
                    error = self._to_session(t, text)
                elif t.get("kind") == "agent":
                    from ..agents import api as agents
                    agents.reply(int(t["event"]), text)
                else:
                    error = "Unknown reply target."
            except KeyError:
                error = "That question no longer exists."
            except (ValueError, tmux.TmuxError) as e:
                error = str(e) or "Couldn't deliver the reply."
        if error:
            self.q(ndb.set_state, note_id, n["state"], error=error)
        else:
            self.q(ndb.set_state, note_id, "answered", answer=text)
            if n["target"].get("kind") == "tmux":
                w = self.watch.get(n["target"]["name"])
                if w:
                    w["notified"] = True  # the answer starts it working; it reports again after its next turn
        self.wake.set()
        return error

    def _to_session(self, t: dict, text: str) -> str | None:
        live = next((s for s in tmux.list_sessions() if s["name"] == t.get("name")), None)
        if not live or (t.get("sid") and live.get("claude_id") and live["claude_id"] != t["sid"]):
            return "That session isn't running anymore."
        if (live.get("claude") or {}).get("status") == "busy":
            return "The session is working again, so the reply wasn't typed in. Open it in Sidus."
        from ..chat import deliver
        deliver(live, text)   # answers an open question, or types the message
        return None

    # ---------- sessions waiting for you ----------

    def sessions_tick(self, live: list[dict], now: float | None = None) -> list[int]:
        """Called with tmux.list_sessions() every 15 s. Returns the ids of notes it created."""
        now = now or time.time()
        created, names = [], set()
        for s in live:
            if not s.get("claude"):
                continue
            name, status = s["name"], s["claude"].get("status")
            names.add(name)
            filtered = self.setting("telegram_approvals_waiting")
            w = self.watch.get(name)
            if w is None:  # first sight (or Sidus just started): learn the state; only an open prompt notifies
                prompt = filtered and status == "waiting"
                w = self.watch[name] = {"status": status, "busy_since": now if status == "busy" else None,
                                        "idle_since": None if status == "busy" else now, "busy_for": 0,
                                        "notified": not prompt, "seen_before": prompt}
            if status == "busy":
                if w["status"] != "busy":
                    w.update(busy_since=now, idle_since=None, notified=False, seen_before=False)
                    self.q(ndb.close_open, f"tmux:{name}")  # answered some other way
            else:
                if w["status"] == "busy":
                    w.update(idle_since=now, busy_for=now - (w["busy_since"] or now))
                waiting_prompt = filtered and status == "waiting"
                if (not w["notified"] and w["idle_since"] and (waiting_prompt or now - w["idle_since"] >= WAIT_AFTER_IDLE)
                        and (waiting_prompt or w["busy_for"] >= MIN_BUSY) and not s.get("attached")):
                    w["notified"] = True
                    if self.setting("sessions") and name not in json.loads(self.q(ndb.kv_get, "waiting_sessions", "[]")):
                        if note_id := self._session_note(s, w["seen_before"]):
                            created.append(note_id)
            w["status"] = status
        for gone in set(self.watch) - names:
            del self.watch[gone]
            self.q(ndb.close_open, f"tmux:{gone}")
        if created:
            self.wake.set()
        return created

    def _session_note(self, s: dict, seen_before: bool = False) -> int:
        """`seen_before`: the wait may be older than this Sidus process, so it can have a note already."""
        label = s.get("label") or s["name"]
        sid, key = s.get("claude_id"), f"tmux:{s['name']}"
        text = last_reply(sid)
        ask = next((a for a in asks.pending().get(sid or "", []) if a["kind"] == "question"), None)
        mark = hashlib.sha256(f"{sid}\n{ask['id'] if ask else ''}\n{text}".encode("utf-8", "replace")).hexdigest()
        if seen_before:
            old = self.q(lambda c: c.execute("SELECT target FROM notes WHERE target_key = ? ORDER BY id DESC LIMIT 1",
                                             (key,)).fetchone())
            if old and json.loads(old[0] or "{}").get("mark") == mark:
                return 0
            self.q(ndb.close_open, key)
        approval = any(w in text.lower() for w in APPROVAL_WORDS)
        title = f"{label} needs your approval" if approval else f"{label} is waiting for you"
        ping = session_ping(label, text, (s.get("claude") or {}).get("status") == "waiting", ask)
        return self.q(ndb.add, title, text[-3000:], source="session", level="needs",
                      target={"kind": "tmux", "name": s["name"], "sid": sid, "mark": mark, "ping": ping},
                      target_key=key)

    # ---------- agents ----------

    def agents_tick(self) -> int:
        from ..agents import api as agents
        from ..pm.policy import base_url
        if not agents.DB_PATH.exists():
            return 0
        cur_e = self.q(ndb.kv_get, "agents_event")
        cur_r = self.q(ndb.kv_get, "agents_run_end")
        if cur_e is None or cur_r is None:  # first run: start from now, not from history
            e = agents.q("SELECT COALESCE(MAX(id), 0) AS m FROM events")[0]["m"]
            r = agents.q("SELECT COALESCE(MAX(ended), 0) AS m FROM runs")[0]["m"]
            self.q(ndb.kv_set, "agents_event", str(e))
            self.q(ndb.kv_set, "agents_run_end", str(r))
            return 0
        made = 0
        for e in agents.q("""SELECT id, agent, level, text, link, reply FROM events
                             WHERE id > ? AND level IN ('attention','error') ORDER BY id LIMIT 50""", (int(cur_e),)):
            level = "needs" if e["reply"] else ("error" if e["level"] == "error" else "warn")
            target = {"kind": "agent", "event": e["id"]} if e["reply"] else None
            self.q(ndb.add, f"{e['agent']}: {e['text'][:120]}", e["text"], source=e["agent"], level=level,
                   link=e["link"] or f"{base_url()}/#/agents", target=target, target_key=f"agent-event:{e['id']}")
            self.q(ndb.kv_set, "agents_event", str(e["id"]))
            made += 1
        for r in agents.q("""SELECT id, agent, ended, status, exit_code FROM runs
                             WHERE ended > ? AND status IN ('failed','lost') ORDER BY ended LIMIT 50""", (float(cur_r),)):
            why = f"exit {r['exit_code']}" if r["exit_code"] is not None else r["status"]
            self.q(ndb.add, f"{r['agent']} failed ({why})", f"Run {r['id']} on the Agents page.", source=r["agent"],
                   level="error")
            self.q(ndb.kv_set, "agents_run_end", str(r["ended"]))
            made += 1
        # Questions answered or dismissed in Sidus: close them on the phone too.
        open_q = self.q(lambda c: [r[0] for r in c.execute(
            "SELECT target_key FROM notes WHERE state = 'open' AND target_key LIKE 'agent-event:%'")])
        for key in open_q:
            ev = agents.q("SELECT dismissed FROM events WHERE id = ?", (int(key.split(":")[1]),))
            if not ev or ev[0]["dismissed"]:
                self.q(ndb.close_open, key)
        if made:
            self.wake.set()
        return made

    # ---------- command feeds (e.g. the homelab command center) ----------

    def feed_tick(self, name: str, cmd: list[str]) -> int:
        st = self.status["feeds"].setdefault(name, {"ok": None, "at": None, "error": None})
        cur = self.q(ndb.kv_get, f"feed.{name}")
        try:
            r = subprocess.run(cmd + ["--after", cur or "0"], capture_output=True, text=True, timeout=40)
            if r.returncode != 0:
                raise RuntimeError((r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1][:300])
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            st.update(ok=False, at=time.time(), error=str(e)[:300])
            return 0
        made, last = 0, int(cur or 0)
        for line in r.stdout.splitlines()[-500:]:
            try:
                o = json.loads(line)
                fid = int(o["id"])
            except (ValueError, KeyError, TypeError):
                continue
            if fid <= last:
                continue
            last = fid
            if cur is None:
                continue  # first contact: only learn where the feed is
            level = o.get("level") if o.get("level") in ndb.LEVELS else "info"
            try:
                self.q(ndb.add, str(o.get("title") or name), str(o.get("message") or ""), source=name, level=level,
                       link=o.get("link") if isinstance(o.get("link"), str) else None, quiet=not o.get("push", True))
                made += 1
            except ValueError:
                continue
        self.q(ndb.kv_set, f"feed.{name}", str(last))
        st.update(ok=True, at=time.time(), error=None)
        if made:
            self.wake.set()
        return made

    # ---------- threads ----------

    def start(self) -> None:
        self.con()
        self.q(ndb.prune)
        loops = [("notify-send", self._send_loop), ("notify-poll", self._poll_loop), ("notify-watch", self._watch_loop),
                 ("telegram-send", self.telegram.send_loop), ("telegram-poll", self.telegram.poll_loop)]
        for name, fn in loops:
            t = threading.Thread(target=self._guard, args=(fn,), name=name, daemon=True)
            t.start()
            self.threads.append(t)

    def shutdown(self) -> None:
        self.stop.set()
        self.wake.set()

    def _guard(self, fn) -> None:
        while not self.stop.is_set():
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - keep the loop alive; record and back off
                self.status["error"] = f"{type(e).__name__}: {e}"[:300]
                self.stop.wait(30)

    def _send_loop(self) -> None:
        while not self.stop.is_set():
            self.wake.wait(3)  # sidus-notify writes from other processes, so also look every few seconds
            self.wake.clear()
            try:
                self.send_pending()
                self.status["error"] = None
            except (OSError, urllib.error.URLError, ValueError) as e:
                self.status["error"] = f"Relay: {e}"[:300]
                self.stop.wait(20)

    def _poll_loop(self) -> None:
        while not self.stop.is_set():
            if not self.key() or not self.relay:
                self.stop.wait(5)
                continue
            try:
                self.poll_once()
            except (OSError, urllib.error.URLError, ValueError) as e:
                self.status["error"] = f"Relay: {e}"[:300]
                self.stop.wait(15)

    def _watch_loop(self) -> None:
        next_feed, next_prune = 0.0, time.time() + 86400
        while not self.stop.is_set():
            try:
                self.agents_tick()
            except sqlite3.Error as e:
                self.status["error"] = f"Agents: {e}"[:300]
            if time.time() >= next_feed:
                for name, cmd in self.feeds:
                    self.feed_tick(name, cmd)
                next_feed = time.time() + FEED_EVERY
            if time.time() >= next_prune:
                self.q(ndb.prune)
                next_prune = time.time() + 86400
            self.stop.wait(10)


def last_reply(sid: str | None) -> str:
    """The session's last assistant message, for the notification text."""
    if not sid:
        return ""
    from ..codex_sessions import codex_index, transcript as codex_transcript
    from ..sessions import index, transcript
    try:
        index.refresh(3)
        s = index.get(sid)
        items = transcript(s, 40) if s else []
        if not s:
            codex_index.refresh(3)
            c = codex_index.get(sid)
            items = codex_transcript(c, 40) if c else []
    except Exception:  # noqa: BLE001 - a notification without text is still useful
        return ""
    return next((i["text"] for i in reversed(items) if i.get("role") == "assistant" and i.get("text")), "")


notifier = Notifier(settings.data_dir)
