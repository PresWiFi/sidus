"""notify.db: notifications for the phone app, the pairing key, and replay protection. Standard library only, so
the `sidus-notify` command can write to it without Sidus's dependencies.

A note's `pushed` is 0 while the phone hasn't been sent its current state. Sidus's worker posts it to the relay and
sets it to 1; a state change (answered, closed) or a sync request from the phone sets it back to 0.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

LEVELS = ("info", "update", "warn", "needs", "error")   # update: routine reports (fleet updates, daily docs)
STATES = ("info", "open", "answered", "closed")          # info: nothing to answer; open: waits for a reply
KEEP_DAYS = 30
TITLE_MAX = 200
BODY_MAX = 12_000  # sealed + base64 stays under the relay's 32 KB note limit

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,         -- cc, agents, session, papershop, ...
    level TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    link TEXT,
    quiet INTEGER NOT NULL DEFAULT 0,   -- 1: goes to the inbox without sounding on the phone
    target TEXT,                  -- JSON: where a reply goes ({"kind": "tmux", ...} or {"kind": "agent", ...})
    target_key TEXT,              -- what the note is about, to close it when that resolves (e.g. tmux:<name>)
    state TEXT NOT NULL DEFAULT 'info',
    answer TEXT,
    answer_error TEXT,
    updated REAL NOT NULL,
    pushed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS notes_pushed ON notes (pushed);
CREATE INDEX IF NOT EXISTS notes_target ON notes (target_key, state);
CREATE TABLE IF NOT EXISTS tg_sent (note_id INTEGER PRIMARY KEY, message_id INTEGER);  -- what Telegram has
CREATE TABLE IF NOT EXISTS tg_buttons (   -- see buttons.py. The button itself only holds a random token
    token TEXT PRIMARY KEY,       -- its sha256
    grp TEXT NOT NULL,            -- the buttons shown together: using one uses them all
    note_id INTEGER NOT NULL,
    item TEXT NOT NULL,           -- what it decides, e.g. merge:12
    action TEXT NOT NULL,
    state TEXT NOT NULL,          -- a hash of the item as it was shown
    answers TEXT NOT NULL,        -- JSON: answers so far, for a request with several questions
    chat TEXT NOT NULL,
    message_id INTEGER,
    expires REAL NOT NULL,
    used REAL
);
CREATE TABLE IF NOT EXISTS seen (mid TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def db_path(data_dir: str | os.PathLike) -> Path:
    return Path(data_dir) / "notify.db"


def connect(path: str | os.PathLike, shared: bool = False) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=not shared)
    if new:
        os.chmod(path, 0o600)  # holds the pairing key
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 10000")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    return db


def add(db: sqlite3.Connection, title: str, body: str = "", *, source: str = "sidus", level: str = "info",
        link: str | None = None, quiet: bool = False, target: dict | None = None, target_key: str | None = None) -> int:
    title = " ".join((title or "").split())[:TITLE_MAX]
    if not title:
        raise ValueError("A notification needs a title.")
    if level not in LEVELS:
        raise ValueError(f"Level is one of {', '.join(LEVELS)}.")
    source = (source or "sidus").strip()[:40] or "sidus"
    body = (body or "").strip()
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX - 20] + "\n… (cut)"
    now = time.time()
    return db.execute(
        """INSERT INTO notes (ts, source, level, title, body, link, quiet, target, target_key, state, updated)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (now, source, level, title, body, (link or None) and link[:1000], 1 if quiet else 0,
         json.dumps(target) if target else None, target_key, "open" if target else "info", now)).lastrowid


def get(db: sqlite3.Connection, note_id: int) -> dict | None:
    r = db.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    return _row(r) if r else None


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["target"] = json.loads(d["target"]) if d["target"] else None
    d["quiet"] = bool(d["quiet"])
    return d


def recent(db: sqlite3.Connection, limit: int = 50, before: int | None = None) -> list[dict]:
    rows = db.execute("SELECT * FROM notes WHERE id < ? ORDER BY id DESC LIMIT ?",
                      (before or 2 ** 62, limit)).fetchall()
    return [_row(r) for r in rows]


def set_state(db: sqlite3.Connection, note_id: int, state: str, answer: str | None = None,
              error: str | None = None) -> None:
    db.execute("UPDATE notes SET state = ?, answer = COALESCE(?, answer), answer_error = ?, updated = ?, pushed = 0 "
               "WHERE id = ?", (state, answer, error, time.time(), note_id))


def close_open(db: sqlite3.Connection, target_key: str) -> int:
    """Closes open notes about something that has resolved (the session got an answer some other way)."""
    return db.execute("UPDATE notes SET state = 'closed', updated = ?, pushed = 0 WHERE target_key = ? AND state = 'open'",
                      (time.time(), target_key)).rowcount


def unpushed(db: sqlite3.Connection, limit: int = 20) -> list[dict]:
    return [_row(r) for r in db.execute("SELECT * FROM notes WHERE pushed = 0 ORDER BY id LIMIT ?", (limit,))]


def mark_pushed(db: sqlite3.Connection, note_id: int, updated: float) -> None:
    # Only if nothing changed while it was being sent.
    db.execute("UPDATE notes SET pushed = 1 WHERE id = ? AND updated = ?", (note_id, updated))


def resend_after(db: sqlite3.Connection, after: int, days: float = 7, limit: int = 100) -> int:
    """For a phone that missed messages: queue the notes after `after` from the last `days` again (newest first)."""
    ids = [r[0] for r in db.execute("SELECT id FROM notes WHERE id > ? AND ts > ? ORDER BY id DESC LIMIT ?",
                                    (after, time.time() - days * 86400, limit))]
    if ids:
        db.execute(f"UPDATE notes SET pushed = 0 WHERE id IN ({','.join('?' * len(ids))})", ids)
    return len(ids)


def tg_unsent(db: sqlite3.Connection, after: int, limit: int = 20) -> list[dict]:
    return [_row(r) for r in db.execute(
        # What still waits on the owner is sent even if it is older than the pairing.
        """SELECT * FROM notes WHERE (id > ? OR (target_key LIKE 'wait:%' AND state = 'info')
                                      OR (target_key LIKE 'agent-event:%' AND state = 'open'))
           AND id NOT IN (SELECT note_id FROM tg_sent) ORDER BY id LIMIT ?""",
        (after, limit))]


def tg_mark(db: sqlite3.Connection, note_id: int, message_id: int | None) -> None:
    db.execute("INSERT OR REPLACE INTO tg_sent (note_id, message_id) VALUES (?, ?)", (note_id, message_id))


def tg_note(db: sqlite3.Connection, message_id: int) -> int | None:
    r = db.execute("SELECT note_id FROM tg_sent WHERE message_id = ?", (message_id,)).fetchone()
    return r[0] if r else None


def first_seen(db: sqlite3.Connection, mid: str) -> bool:
    """True the first time a phone message id is seen; False for a replay."""
    try:
        db.execute("INSERT INTO seen (mid, ts) VALUES (?, ?)", (mid, time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def kv_get(db: sqlite3.Connection, k: str, default: str | None = None) -> str | None:
    r = db.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def kv_set(db: sqlite3.Connection, k: str, v: str | None) -> None:
    if v is None:
        db.execute("DELETE FROM kv WHERE k = ?", (k,))
    else:
        db.execute("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (k, v))


def prune(db: sqlite3.Connection, now: float | None = None) -> None:
    now = now or time.time()
    db.execute("DELETE FROM notes WHERE ts < ? AND NOT (COALESCE(target_key, '') LIKE 'wait:%' AND state = 'info')",
               (now - KEEP_DAYS * 86400,))
    db.execute("DELETE FROM tg_sent WHERE note_id NOT IN (SELECT id FROM notes)")
    db.execute("DELETE FROM tg_buttons WHERE expires < ?", (now - 7 * 86400,))   # until then a tap says why it is refused
    db.execute("DELETE FROM seen WHERE ts < ?", (now - 86400,))
