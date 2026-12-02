"""agents.db: agents, their runs, and the events they report. Standard library only (see __init__)."""
from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RESERVED = {"event", "help"}
LEVELS = ("info", "done", "attention", "error")
KEEP_DAYS = 30          # runs and events older than this are deleted
OUTPUT_CAP = 256 * 1024  # a run's saved output is cut to its first 32 KB and last ~224 KB past this
OUTPUT_HEAD = 32 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY,
    cwd TEXT,
    command TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    paused_at REAL,
    skipped INTEGER NOT NULL DEFAULT 0,   -- scheduled runs skipped while paused
    last_skipped REAL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    started REAL NOT NULL,
    ended REAL,
    status TEXT NOT NULL,                 -- running, ok, failed, lost
    exit_code INTEGER,
    pid INTEGER,
    cwd TEXT,
    command TEXT,
    trigger TEXT NOT NULL DEFAULT 'schedule',  -- schedule or manual
    output_bytes INTEGER NOT NULL DEFAULT 0,
    events INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS runs_agent ON runs (agent, started);
CREATE INDEX IF NOT EXISTS runs_started ON runs (started);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,
    run_id INTEGER,
    level TEXT NOT NULL,                  -- info, done, attention, error
    text TEXT NOT NULL,
    link TEXT,
    dismissed REAL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_agent ON events (agent, ts);
"""


def db_path(data_dir: str | os.PathLike) -> Path:
    return Path(data_dir) / "agents.db"


def output_dir(data_dir: str | os.PathLike) -> Path:
    return Path(data_dir) / "agents" / "output"


def connect(path: str | os.PathLike, shared: bool = False) -> sqlite3.Connection:
    """Opens (and creates) the database. WAL lets cron jobs write while Sidus reads. `shared` lets Sidus use one
    connection from its worker threads (it serializes access itself)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=not shared)  # autocommit
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 10000")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    return db


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name) or name in RESERVED:
        raise ValueError(f"Agent names use a-z, 0-9, '.', '_' and '-' (up to 64, not {sorted(RESERVED)}): {name!r}")
    return name


def add_event(db: sqlite3.Connection, agent: str, text: str, level: str = "info", link: str | None = None,
              run_id: int | None = None) -> int:
    if level not in LEVELS:
        raise ValueError(f"Level is one of {', '.join(LEVELS)}.")
    text = " ".join((text or "").split())[:500]
    if not text:
        raise ValueError("An event needs text.")
    cur = db.execute("INSERT INTO events (ts, agent, run_id, level, text, link) VALUES (?, ?, ?, ?, ?, ?)",
                     (time.time(), agent, run_id, level, text, (link or None) and link[:1000]))
    if run_id:
        db.execute("UPDATE runs SET events = events + 1 WHERE id = ?", (run_id,))
    return cur.lastrowid


def prune(db: sqlite3.Connection, data_dir: str | os.PathLike, now: float | None = None) -> int:
    """Deletes runs and events past KEEP_DAYS, and their saved output."""
    cutoff = (now or time.time()) - KEEP_DAYS * 86400
    old = [r[0] for r in db.execute("SELECT id FROM runs WHERE started < ? AND status != 'running'", (cutoff,))]
    for run_id in old:
        try:
            (output_dir(data_dir) / f"{run_id}.log").unlink()
        except FileNotFoundError:
            pass
    db.execute("DELETE FROM runs WHERE started < ? AND status != 'running'", (cutoff,))
    db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
    return len(old)
