"""Sidus's own small SQLite database: session labels, pins, notes, and app state."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from .config import settings

_lock = threading.Lock()
# hangar.db is the same database from before the rename (Hangar → Sidus); keep using it if it's there.
_path = settings.data_dir / "sidus.db"
if not _path.exists() and (settings.data_dir / "hangar.db").exists():
    _path = settings.data_dir / "hangar.db"
_db = sqlite3.connect(_path, check_same_thread=False)
_db.row_factory = sqlite3.Row
_db.executescript("""
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (
    session_id TEXT PRIMARY KEY,
    name TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,     -- never reused: tabs remember it
    name TEXT NOT NULL,
    instructions TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '',
    context_file TEXT NOT NULL DEFAULT '',     -- in the context folder; empty: <slug>.md
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_projects (
    session_id TEXT PRIMARY KEY,              -- conversation ID
    project_id INTEGER                        -- NULL: moved out of its project
);
CREATE TABLE IF NOT EXISTS integration_tokens (   -- see integrations.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    scope TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE,                -- sha256; the token itself is never stored
    created REAL NOT NULL,
    last_used REAL
);
""")
if "context_file" not in {r["name"] for r in _db.execute("PRAGMA table_info(projects)")}:
    _db.execute("ALTER TABLE projects ADD COLUMN context_file TEXT NOT NULL DEFAULT ''")
_db.commit()

META_FIELDS = {"name", "pinned", "archived", "notes"}


def kv_get(key: str, default=None):
    with _lock:
        row = _db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def kv_set(key: str, value) -> None:
    with _lock:
        _db.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)))
        _db.commit()


def all_meta() -> dict[str, dict]:
    with _lock:
        rows = _db.execute("SELECT * FROM meta").fetchall()
    return {r["session_id"]: dict(r) for r in rows}


def set_meta(session_id: str, **fields) -> dict:
    fields = {k: v for k, v in fields.items() if k in META_FIELDS}
    with _lock:
        _db.execute("INSERT OR IGNORE INTO meta (session_id, updated) VALUES (?, ?)", (session_id, time.time()))
        for key, value in fields.items():
            if key in {"pinned", "archived"}:
                value = 1 if value else 0
            _db.execute(f"UPDATE meta SET {key} = ?, updated = ? WHERE session_id = ?", (value, time.time(), session_id))
        _db.commit()
        row = _db.execute("SELECT * FROM meta WHERE session_id = ?", (session_id,)).fetchone()
    return dict(row)


# ---------- projects ----------

PROJECT_FIELDS = ("name", "instructions", "folder", "color", "context_file")


def projects() -> list[dict]:
    with _lock:
        rows = _db.execute("SELECT * FROM projects ORDER BY name COLLATE NOCASE, id").fetchall()
    return [dict(r) for r in rows]


def project(project_id: int | None) -> dict | None:
    if project_id is None:
        return None
    with _lock:
        row = _db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    return dict(row) if row else None


def add_project(name: str, instructions: str = "", folder: str = "", color: str = "") -> dict:
    with _lock:
        cur = _db.execute("INSERT INTO projects (name, instructions, folder, color, created) VALUES (?, ?, ?, ?, ?)",
                          (name, instructions, folder, color, time.time()))
        _db.commit()
    return project(cur.lastrowid)


def update_project(project_id: int, **fields) -> dict | None:
    with _lock:
        for key, value in fields.items():
            if key in PROJECT_FIELDS:
                _db.execute(f"UPDATE projects SET {key} = ? WHERE id = ?", (value, project_id))
        _db.commit()
    return project(project_id)


def delete_project(project_id: int) -> None:
    """The project's chats stay; they are just no longer in one."""
    with _lock:
        _db.execute("DELETE FROM session_projects WHERE project_id = ?", (project_id,))
        _db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        _db.commit()


def session_projects() -> dict[str, int]:
    with _lock:
        rows = _db.execute("SELECT * FROM session_projects WHERE project_id IS NOT NULL").fetchall()
    return {r["session_id"]: r["project_id"] for r in rows}


def project_of(session_id: str) -> int | None:
    with _lock:
        row = _db.execute("SELECT project_id FROM session_projects WHERE session_id = ?", (session_id,)).fetchone()
    return row["project_id"] if row else None


def set_session_project(session_id: str, project_id: int | None) -> None:
    with _lock:
        _db.execute("INSERT INTO session_projects (session_id, project_id) VALUES (?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET project_id = excluded.project_id", (session_id, project_id))
        _db.commit()


def inherit_project(session_id: str, project_id: int) -> None:
    """A conversation that appeared in a project's tab joins it, unless it has been placed (or removed) already."""
    with _lock:
        if _db.execute("SELECT 1 FROM session_projects WHERE session_id = ?", (session_id,)).fetchone():
            return
        _db.execute("INSERT INTO session_projects (session_id, project_id) SELECT ?, id FROM projects WHERE id = ?",
                    (session_id, project_id))
        _db.commit()


# ---------- integration tokens ----------

_TOKEN_SHOWN = "id, name, scope, created, last_used"   # everything but the hash


def integration_tokens() -> list[dict]:
    with _lock:
        rows = _db.execute(f"SELECT {_TOKEN_SHOWN} FROM integration_tokens ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def integration_token(token_hash: str) -> dict | None:
    with _lock:
        row = _db.execute(f"SELECT {_TOKEN_SHOWN} FROM integration_tokens WHERE hash = ?", (token_hash,)).fetchone()
    return dict(row) if row else None


def add_integration_token(name: str, scope: str, token_hash: str) -> dict:
    with _lock:
        _db.execute("INSERT INTO integration_tokens (name, scope, hash, created) VALUES (?, ?, ?, ?)",
                    (name, scope, token_hash, time.time()))
        _db.commit()
    return integration_token(token_hash)


def integration_token_used(token_id: int) -> None:
    with _lock:
        _db.execute("UPDATE integration_tokens SET last_used = ? WHERE id = ?", (time.time(), token_id))
        _db.commit()


def delete_integration_token(token_id: int) -> bool:
    with _lock:
        cur = _db.execute("DELETE FROM integration_tokens WHERE id = ?", (token_id,))
        _db.commit()
    return cur.rowcount > 0
