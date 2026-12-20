"""pm.db: agents (the PM and its workers), the tasks the PM hands out, and an activity log.

Standard library only. Soul files live on disk (see souls.py), not here.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
RUNTIMES = ("claude", "codex", "opencode")
PROVIDERS = ("anthropic", "openai", "openrouter", "local")
TIERS = ("local", "free", "paid", "plan")
AUTO = ("ask", "auto", "under")          # under: starts on its own while the Claude 5-hour window is under auto_limit
STATUSES = ("waiting", "needs_ok", "queued", "running", "needs_you", "done", "failed", "cancelled")
OPEN = ("waiting", "needs_ok", "queued", "running", "needs_you")
COLORS = ("#5b4fd6", "#1d5fb8", "#0f766e", "#8a5a00", "#be185d", "#c2410c", "#475569", "#1e293b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,                 -- fixed; names the soul file folder
    nick TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#5b4fd6',
    runtime TEXT NOT NULL DEFAULT 'claude',
    provider TEXT NOT NULL DEFAULT 'anthropic',
    server TEXT NOT NULL DEFAULT '',      -- local model server id (provider 'local')
    model TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT 'plan',
    strengths TEXT NOT NULL DEFAULT '',
    limits TEXT NOT NULL DEFAULT '',
    auto TEXT NOT NULL DEFAULT 'ask',
    auto_limit INTEGER NOT NULL DEFAULT 60,
    enabled INTEGER NOT NULL DEFAULT 1,
    is_pm INTEGER NOT NULL DEFAULT 0,
    sort INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    agent TEXT NOT NULL,
    cwd TEXT NOT NULL,
    status TEXT NOT NULL,
    after TEXT NOT NULL DEFAULT '[]',     -- task ids that must be done first
    approved REAL,                        -- when Blake approved it (paid tiers)
    session TEXT,                         -- tmux session name of its tab
    conversation TEXT,                    -- Claude/Codex conversation id
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    result TEXT,                          -- the worker's finish() summary
    reported REAL,                        -- when the result was posted to the PM
    nudged REAL,                          -- when Sidus reminded an idle worker to call finish()
    cost_usd REAL,
    tokens INTEGER
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,                   -- task, approval, chat, memory, agent
    task INTEGER,
    agent TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS chats (                -- the PM's conversations, one per day or per "New chat"
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claude_id TEXT NOT NULL UNIQUE,           -- Claude Code session id; its transcript is the conversation
    started REAL NOT NULL,                    -- first seen by Sidus
    ended REAL,
    title TEXT,                               -- the first thing the owner asked
    note TEXT                                 -- handoff note written when it ended
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);   -- e.g. claude_pct, kept fresh by the runner
"""

# Starter team. Local and OpenRouter workers start disabled: they need a model server or a key first.
DEFAULT_AGENTS = [
    dict(id="project-manager", nick="Polaris", role="Project manager", color="#5b4fd6", runtime="claude",
         provider="anthropic", model="sonnet", tier="plan", is_pm=1,
         strengths="Answers questions, splits work, picks a worker for each task, checks results, keeps context files current.",
         limits="Never starts a worker that needs approval without it."),
    dict(id="principal-engineer", nick="Sirius", role="Principal engineer", color="#1e293b", runtime="claude",
         provider="anthropic", model="opus", tier="plan", auto="under", auto_limit=60,
         strengths="Hard problems only: unclear designs, risky changes that are hard to undo, and tasks the engineer failed.",
         limits="Uses Opus on your Claude plan, the most expensive worker."),
    dict(id="engineer", nick="Procyon", role="Engineer", color="#0f766e", runtime="claude",
         provider="anthropic", model="sonnet", tier="plan", auto="under", auto_limit=60,
         strengths="The usual choice for real work: features, bug fixes, scripts and homelab jobs, including multi-file ones, when the goal is clear.",
         limits="Uses Sonnet on your Claude plan, much lighter than Opus."),
    dict(id="reviewer", nick="Vega", role="Reviewer", color="#c2410c", runtime="claude", provider="anthropic",
         model="sonnet", tier="plan", strengths="Reviews diffs, tricky bugs, anything security-related.",
         limits="Uses your Claude plan."),
    dict(id="local-coder", nick="Rigel", role="Local coder", color="#1d5fb8", runtime="opencode", provider="local",
         model="qwen3.5:9b-32k", tier="local", enabled=0,
         strengths="Small, well-specified code edits inside one project.", limits="Small local model; weak at long multi-file work."),
    dict(id="local-writer", nick="Mira", role="Local writer", color="#0f766e", runtime="opencode", provider="local",
         model="gemma4:12b-32k", tier="local", enabled=0,
         strengths="Summaries, doc edits, notes.", limits="Small local model; its tool calls are unreliable, so keep tasks simple."),
    dict(id="tester", nick="Deneb", role="Tester", color="#8a5a00", runtime="opencode", provider="openrouter",
         model="nvidia/nemotron-3-ultra-550b-a55b:free", tier="free", enabled=0, strengths="Tests and routine code across a few files.",
         limits="Free tier: rate limited, and the provider may log prompts. Nothing sensitive."),
    dict(id="builder", nick="Altair", role="Builder", color="#be185d", runtime="opencode", provider="openrouter",
         model="deepseek/deepseek-v4.1-flash", tier="paid", enabled=0, strengths="Longer multi-file changes when Claude is busy.",
         limits="Paid per token."),
    dict(id="refactorer", nick="Castor", role="Refactorer", color="#475569", runtime="codex", provider="openai",
         model="", tier="plan", strengths="Well-specified coding of any size, refactors and migrations.", limits="Uses your ChatGPT plan, not Claude."),
]
AGENT_FIELDS = ("nick", "role", "color", "runtime", "provider", "server", "model", "tier", "strengths", "limits",
                "auto", "auto_limit", "enabled", "sort")


# Texts of the first starter team, replaced on upgrade unless the owner changed them.
OLD_TEXTS = {
    "principal-engineer": ("Complex features, multi-file changes and architecture calls. Takes over tasks other "
                           "workers failed twice. Keeps the coding standards.", "Uses Opus on your Claude plan."),
    "refactorer": ("Large refactors and migrations.", "Uses your ChatGPT plan."),
}


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.lock = threading.RLock()
        self.con = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self.con.row_factory = sqlite3.Row
        with self.lock:
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.executescript(SCHEMA)
            cols = {r[1] for r in self.con.execute("PRAGMA table_info(tasks)")}
            if "nudged" not in cols:
                self.con.execute("ALTER TABLE tasks ADD COLUMN nudged REAL")
            if not self.con.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
                for i, a in enumerate(DEFAULT_AGENTS):
                    self._insert_agent(dict(a, sort=i))
            elif not self.con.execute("SELECT 1 FROM meta WHERE key='team_v2'").fetchone():
                self._upgrade_team()
            self.con.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('team_v2', 'true')")
            self.con.commit()

    # ---------- helpers ----------
    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            cur = self.con.execute(sql, args)
            self.con.commit()
            return cur.lastrowid

    # ---------- agents ----------
    def _upgrade_team(self) -> None:
        """Once, for teams from before the engineer: add it, and refresh texts the owner left alone."""
        new = {a["id"]: a for a in DEFAULT_AGENTS}
        if not self.con.execute("SELECT 1 FROM agents WHERE id='engineer'").fetchone():
            self._insert_agent(dict(new["engineer"], sort=1))
        for agent_id, (strengths, limits) in OLD_TEXTS.items():
            self.con.execute("UPDATE agents SET strengths=?, limits=? WHERE id=? AND strengths=? AND limits=?",
                             (new[agent_id]["strengths"], new[agent_id]["limits"], agent_id, strengths, limits))

    def _insert_agent(self, a: dict) -> None:
        cols = ["id", "is_pm"] + [f for f in AGENT_FIELDS if f in a]
        self.con.execute(f"INSERT INTO agents ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [a.get(c, 0) for c in cols])

    def agents(self) -> list[dict]:
        return self.q("SELECT * FROM agents ORDER BY is_pm DESC, sort, nick")

    def agent(self, agent_id: str) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE id=?", (agent_id,))
        return r[0] if r else None

    def pm(self) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE is_pm=1 LIMIT 1")
        return r[0] if r else None

    def add_agent(self, agent_id: str, fields: dict) -> dict:
        if not ID_RE.fullmatch(agent_id or ""):
            raise ValueError("An agent id is 1-40 lower-case letters, digits or dashes.")
        if self.agent(agent_id):
            raise ValueError(f"An agent with id {agent_id} already exists.")
        a = clean_agent(dict({"nick": agent_id.title(), "sort": 100}, **fields))
        with self.lock:
            self._insert_agent(dict(a, id=agent_id, is_pm=0))
            self.con.commit()
        return self.agent(agent_id)

    def update_agent(self, agent_id: str, fields: dict) -> dict:
        if not self.agent(agent_id):
            raise KeyError(agent_id)
        a = clean_agent(fields)
        if a:
            self.x(f"UPDATE agents SET {','.join(f'{k}=?' for k in a)} WHERE id=?", [*a.values(), agent_id])
        return self.agent(agent_id)

    def delete_agent(self, agent_id: str) -> None:
        a = self.agent(agent_id)
        if not a:
            raise KeyError(agent_id)
        if a["is_pm"]:
            raise ValueError("The project manager can't be removed.")
        if self.q(f"SELECT 1 FROM tasks WHERE agent=? AND status IN ({','.join('?' * len(OPEN))})", (agent_id, *OPEN)):
            raise ValueError("This agent has open tasks. Cancel or finish them first.")
        self.x("DELETE FROM agents WHERE id=?", (agent_id,))

    # ---------- tasks ----------
    def task(self, task_id: int) -> dict | None:
        r = self.q("SELECT * FROM tasks WHERE id=?", (task_id,))
        return _task(r[0]) if r else None

    def tasks(self, status: str | None = None, limit: int = 200) -> list[dict]:
        if status == "open":
            rows = self.q(f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(OPEN))}) ORDER BY id DESC LIMIT ?",
                          (*OPEN, limit))
        elif status:
            rows = self.q("SELECT * FROM tasks WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = self.q("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,))
        return [_task(r) for r in rows]

    def create_task(self, title: str, brief: str, agent: str, cwd: str, after: list[int] | None = None) -> dict:
        title, brief = (title or "").strip(), (brief or "").strip()
        if not title or not brief:
            raise ValueError("A task needs a title and a brief.")
        a = self.agent(agent)
        if not a or a["is_pm"]:
            raise ValueError(f"No worker called {agent}.")
        if not a["enabled"]:
            raise ValueError(f"{a['nick']} is turned off.")
        after = [int(t) for t in (after or [])]
        for t in after:
            if not self.task(t):
                raise ValueError(f"Task {t} doesn't exist.")
        tid = self.x("INSERT INTO tasks (title, brief, agent, cwd, status, after, created) VALUES (?,?,?,?,?,?,?)",
                     (title[:200], brief, agent, cwd, "waiting", json.dumps(after), time.time()))
        self.log("task", f"#{tid} {title} handed to {a['nick']}", task=tid, agent=agent)
        return self.task(tid)

    def set_task(self, task_id: int, **fields) -> dict:
        bad = set(fields) - {"status", "approved", "session", "conversation", "started", "finished", "result",
                             "reported", "cost_usd", "tokens", "agent", "nudged"}
        if bad:
            raise ValueError(f"Can't set {', '.join(sorted(bad))}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"Unknown status {fields['status']}")
        self.x(f"UPDATE tasks SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), task_id])
        return self.task(task_id)

    def move_task(self, task_id: int, old: str, new: str) -> bool:
        """Change a status only if it is still `old`: agents' MCP servers write this database too."""
        with self.lock:
            cur = self.con.execute("UPDATE tasks SET status=? WHERE id=? AND status=?", (new, task_id, old))
            self.con.commit()
            return cur.rowcount == 1

    # ---------- meta ----------
    def set_meta(self, key: str, value) -> None:
        self.x("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))

    def get_meta(self, key: str, default=None):
        r = self.q("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(r[0]["value"]) if r else default

    # ---------- PM chats ----------
    def chat_seen(self, claude_id: str, now: float | None = None) -> dict:
        self.x("INSERT OR IGNORE INTO chats (claude_id, started) VALUES (?, ?)", (claude_id, now or time.time()))
        return self.chat(claude_id)

    def chat(self, claude_id: str) -> dict | None:
        r = self.q("SELECT * FROM chats WHERE claude_id=?", (claude_id,))
        return r[0] if r else None

    def open_chat(self) -> dict | None:
        """The PM's current conversation."""
        r = self.q("SELECT * FROM chats ORDER BY id DESC LIMIT 1")
        return r[0] if r and not r[0]["ended"] else None

    def task_for(self, conversation: str) -> dict | None:
        r = self.q("SELECT * FROM tasks WHERE conversation=? ORDER BY id DESC LIMIT 1", (conversation,))
        return _task(r[0]) if r else None

    def end_chat(self, claude_id: str, ended: float, note: str | None, title: str | None) -> None:
        self.chat_seen(claude_id, ended)
        self.x("UPDATE chats SET ended=?, note=?, title=COALESCE(?, title) WHERE claude_id=?",
               (ended, note, title, claude_id))

    def chats(self, limit: int = 200) -> list[dict]:
        return self.q("SELECT * FROM chats ORDER BY started DESC LIMIT ?", (limit,))

    # ---------- activity ----------
    def log(self, kind: str, text: str, task: int | None = None, agent: str | None = None) -> None:
        self.x("INSERT INTO events (ts, kind, task, agent, text) VALUES (?,?,?,?,?)",
               (time.time(), kind, task, agent, text[:1000]))

    def events(self, limit: int = 100, before: int | None = None) -> list[dict]:
        if before:
            return self.q("SELECT * FROM events WHERE id<? ORDER BY id DESC LIMIT ?", (before, limit))
        return self.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))


def _task(r: dict) -> dict:
    r["after"] = json.loads(r.get("after") or "[]")
    return r


def clean_agent(f: dict) -> dict:
    out: dict = {}
    for k, v in f.items():
        if k not in AGENT_FIELDS:
            continue
        if k in ("nick", "role", "strengths", "limits", "model", "server"):
            v = str(v or "").strip()
            if k == "nick" and not v:
                raise ValueError("An agent needs a name.")
            v = v[:60] if k in ("nick", "role") else v[:2000]
        elif k == "color":
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(v)):
                raise ValueError("Colour must look like #1d5fb8.")
        elif k == "runtime" and v not in RUNTIMES:
            raise ValueError(f"Runtime must be one of {', '.join(RUNTIMES)}.")
        elif k == "provider" and v not in PROVIDERS:
            raise ValueError(f"Provider must be one of {', '.join(PROVIDERS)}.")
        elif k == "tier" and v not in TIERS:
            raise ValueError(f"Tier must be one of {', '.join(TIERS)}.")
        elif k == "auto" and v not in AUTO:
            raise ValueError(f"Auto-start must be one of {', '.join(AUTO)}.")
        elif k == "auto_limit":
            v = int(v)
            if not 0 <= v <= 100:
                raise ValueError("The usage limit is a percentage, 0-100.")
        elif k in ("enabled", "sort"):
            v = int(bool(v)) if k == "enabled" else int(v)
        out[k] = v
    return out


def needs_approval(agent: dict, claude_pct: float | None) -> bool:
    """Whether a task for this agent waits for Blake. Local and free never do; 'under' checks the Claude
    5-hour window (unknown usage counts as over the limit)."""
    if agent["tier"] in ("local", "free") or agent["auto"] == "auto":
        return False
    if agent["auto"] == "under":
        return claude_pct is None or claude_pct >= agent["auto_limit"]
    return True
