"""pm.db: agents (the PM and its workers), the tasks the PM hands out, and an activity log.

Standard library only (agents' MCP servers use this too). Soul files live on disk (see souls.py), not here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from . import adapters
from .adapters.base import folder_allowed

BRIEF_MAX = 30_000
MAX_RUNNING = 4                          # tasks at the same time, all workers together, until the owner changes it
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
TIERS = ("local", "free", "paid", "plan")
AUTO = ("ask", "auto", "under")          # the approval policy; under: starts on its own while the Claude 5-hour window is under auto_limit
STATUSES = ("waiting", "needs_ok", "queued", "running", "needs_you", "done", "failed", "cancelled")
OPEN = ("waiting", "needs_ok", "queued", "running", "needs_you")
KINDS = ("code", "read")                 # code: own worktree and branch; read: looks, reports, changes nothing
MERGE = ("proposed", "merged", "discarded")
COLORS = ("#5b4fd6", "#1d5fb8", "#0f766e", "#8a5a00", "#be185d", "#c2410c", "#475569", "#1e293b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,                 -- fixed; names the soul file folder
    nick TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#5b4fd6',
    runtime TEXT NOT NULL DEFAULT 'claude',      -- these two follow from adapter; kept so 0.17 can open this file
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
    sort INTEGER NOT NULL DEFAULT 0,
    adapter TEXT NOT NULL DEFAULT 'claude',      -- the platform: a module in pm/adapters
    folders TEXT NOT NULL DEFAULT '[]',          -- folders it may be given work in; empty means any workspace
    max_tasks INTEGER NOT NULL DEFAULT 1,        -- tasks it may run at the same time
    homelab INTEGER NOT NULL DEFAULT 0,          -- may be given tasks that get ~/.ssh in the sandbox
    fallback TEXT NOT NULL DEFAULT '[]'          -- who takes over when it can't start or go on, in order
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
-- More task columns: see TASK_COLUMNS.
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

# Added after 0.18, so they are added to old files too. The defaults fit tasks from before them.
TASK_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'read'",
    "criteria": "TEXT NOT NULL DEFAULT '[]'",     # what has to be true when it's done
    "minutes": "REAL",                            # time budget
    "token_budget": "INTEGER",
    "manager": "TEXT NOT NULL DEFAULT 'pm'",      # who handed it out: pm (gets results in its chat), or another session
    "token": "TEXT",                              # sha256 of the worker's access token
    "login_until": "REAL",                        # when the sign-in its CLI was started with runs out
    "repo": "TEXT", "base": "TEXT", "base_branch": "TEXT", "branch": "TEXT", "worktree": "TEXT",   # see worktrees.py
    "tests": "TEXT NOT NULL DEFAULT '[]'",        # [{command, passed, details}], from finish()
    "files": "TEXT NOT NULL DEFAULT '[]'",        # [{path, status, added, removed}], from git
    "collected": "REAL",                          # when Sidus gathered the result after it ended
    "merge": "TEXT", "merge_note": "TEXT",        # MERGE, and why, or what went wrong
    "why": "TEXT",                                # why this worker
    "difficulty": "TEXT NOT NULL DEFAULT 'normal'", "risk": "TEXT",     # see routing.py; risk: why it needs Opus
    "private": "INTEGER",                         # 0: a free model may read it; empty: nobody said
    "homelab": "INTEGER NOT NULL DEFAULT 0",      # it needs ~/.ssh
    "attempts": "TEXT NOT NULL DEFAULT '[]'",     # earlier workers: [{agent, why, ran_as, started, ended, tokens, cost_usd}]
    "ran_as": "TEXT NOT NULL DEFAULT '{}'",       # {adapter, model, tier} when it started; the worker may change later
    "held": "TEXT",                               # why it isn't starting yet
    "review": "INTEGER NOT NULL DEFAULT 0",       # have the result reviewed and tested before it is reported
    "reviewed": "REAL",                           # when that was finished
    "review_of": "INTEGER", "verdict": "TEXT",    # on a review: the task it checks, and approve or changes
}
TASK_JSON = ("after", "criteria", "tests", "files", "attempts", "ran_as")

# Starter team. Local and OpenRouter workers start disabled: they need a model server or a key first.
DEFAULT_AGENTS = [
    dict(id="project-manager", nick="Polaris", role="Project manager", color="#5b4fd6", adapter="claude", model="sonnet", tier="plan", is_pm=1,
         strengths="Answers questions, splits work, picks a worker for each task, checks results, keeps context files current.",
         limits="Never starts a worker that needs approval without it."),
    dict(id="principal-engineer", homelab=1, nick="Sirius", role="Principal engineer", color="#1e293b", adapter="claude", model="opus", tier="plan", auto="under", auto_limit=60,
         strengths="Hard problems only: unclear designs, risky changes that are hard to undo, and tasks the engineer failed.",
         limits="Uses Opus on your Claude plan, the most expensive worker."),
    dict(id="engineer", homelab=1, nick="Procyon", role="Engineer", color="#0f766e", adapter="claude", model="sonnet", tier="plan", auto="under", auto_limit=60,
         strengths="The usual choice for real work: features, bug fixes, scripts and homelab jobs, including multi-file ones, when the goal is clear.",
         limits="Uses Sonnet on your Claude plan, much lighter than Opus."),
    dict(id="reviewer", nick="Vega", role="Reviewer", color="#c2410c", adapter="claude",
         model="sonnet", tier="plan", strengths="Reviews diffs, tricky bugs, anything security-related.",
         limits="Uses your Claude plan."),
    dict(id="local-coder", nick="Rigel", role="Local coder", color="#1d5fb8", adapter="local",
         model="qwen3.5:9b-32k", tier="local", auto="auto", enabled=0,
         strengths="Small, well-specified code edits inside one project.", limits="Small local model; weak at long multi-file work."),
    dict(id="local-writer", nick="Mira", role="Local writer", color="#0f766e", adapter="local",
         model="gemma4:12b-32k", tier="local", auto="auto", enabled=0,
         strengths="Summaries, doc edits, notes.", limits="Small local model; its tool calls are unreliable, so keep tasks simple."),
    dict(id="tester", nick="Deneb", role="Tester", color="#8a5a00", adapter="openrouter",
         model="nvidia/nemotron-3-ultra-550b-a55b:free", tier="free", auto="auto", enabled=0, strengths="Tests and routine code across a few files.",
         limits="Free tier: rate limited, and the provider may log prompts. Nothing sensitive."),
    dict(id="builder", nick="Altair", role="Builder", color="#be185d", adapter="openrouter",
         model="deepseek/deepseek-v4.1-flash", tier="paid", enabled=0, strengths="Longer multi-file changes when Claude is busy.",
         limits="Paid per token."),
    dict(id="refactorer", nick="Castor", role="Refactorer", color="#475569", adapter="codex",
         model="", tier="plan", strengths="Well-specified coding of any size, refactors and migrations.", limits="Uses your ChatGPT plan, not Claude."),
]
AGENT_FIELDS = ("nick", "role", "color", "adapter", "server", "model", "tier", "strengths", "limits",
                "auto", "auto_limit", "enabled", "sort", "folders", "max_tasks",
                "homelab", "fallback")
# Who takes over for the starter team. The principal engineer has nobody: hard work waits instead.
FALLBACK = {
    "engineer": ["refactorer", "builder"],
    "reviewer": ["refactorer", "engineer"],
    "refactorer": ["engineer", "builder"],
    "local-coder": ["tester", "builder", "engineer"],
    "local-writer": ["tester", "engineer"],
    "tester": ["builder", "refactorer", "engineer"],
    "builder": ["refactorer", "engineer"],
}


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
            for name, kind in TASK_COLUMNS.items():
                if name not in cols:
                    self.con.execute(f'ALTER TABLE tasks ADD COLUMN "{name}" {kind}')
            if "collected" not in cols:
                self.con.execute("UPDATE tasks SET collected=finished WHERE status IN ('done', 'failed', 'cancelled')")
            if "adapter" not in {r[1] for r in self.con.execute("PRAGMA table_info(agents)")}:
                self._add_adapters()
            if "homelab" not in {r[1] for r in self.con.execute("PRAGMA table_info(agents)")}:
                self.con.execute("ALTER TABLE agents ADD COLUMN homelab INTEGER NOT NULL DEFAULT 0")
                self.con.execute("UPDATE agents SET homelab=1 WHERE id IN ('principal-engineer', 'engineer')")
            if "fallback" not in {r[1] for r in self.con.execute("PRAGMA table_info(agents)")}:
                self.con.execute("ALTER TABLE agents ADD COLUMN fallback TEXT NOT NULL DEFAULT '[]'")
                for agent_id, chain in FALLBACK.items():
                    self.con.execute("UPDATE agents SET fallback=? WHERE id=?", (json.dumps(chain), agent_id))
            if not self.con.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
                for i, a in enumerate(DEFAULT_AGENTS):
                    self._insert_agent(dict(a, sort=i, fallback=FALLBACK.get(a["id"], [])))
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

    def _add_adapters(self) -> None:
        """From 0.17: runtime and provider become one adapter, and the approval policy says what used to follow from
        the cost: local and free workers start on their own."""
        self.con.execute("ALTER TABLE agents ADD COLUMN adapter TEXT NOT NULL DEFAULT 'claude'")
        self.con.execute("ALTER TABLE agents ADD COLUMN folders TEXT NOT NULL DEFAULT '[]'")
        self.con.execute("ALTER TABLE agents ADD COLUMN max_tasks INTEGER NOT NULL DEFAULT 1")
        self.con.execute("UPDATE agents SET adapter = CASE WHEN is_pm THEN 'claude' "
                         "WHEN provider IN ('local', 'openrouter') THEN provider ELSE runtime END")
        self.con.execute("UPDATE agents SET auto='auto' WHERE tier IN ('local', 'free') AND NOT is_pm")

    def _insert_agent(self, a: dict) -> None:
        a = _stored(a)
        cols = ["id", "is_pm"] + [f for f in (*AGENT_FIELDS, "runtime", "provider") if f in a]
        self.con.execute(f"INSERT INTO agents ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [a.get(c, 0) for c in cols])

    def agents(self) -> list[dict]:
        return [_agent(r) for r in self.q("SELECT * FROM agents ORDER BY is_pm DESC, sort, nick")]

    def agent(self, agent_id: str) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE id=?", (agent_id,))
        return _agent(r[0]) if r else None

    def pm(self) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE is_pm=1 LIMIT 1")
        return _agent(r[0]) if r else None

    def add_agent(self, agent_id: str, fields: dict) -> dict:
        if not ID_RE.fullmatch(agent_id or ""):
            raise ValueError("An agent id is 1-40 lower-case letters, digits or dashes.")
        if self.agent(agent_id):
            raise ValueError(f"An agent with id {agent_id} already exists.")
        tier = adapters.get(fields.get("adapter") or "claude").tier
        a = clean_agent(dict({"nick": agent_id.title(), "sort": 100, "tier": tier}, **fields))
        _can_enable(a)
        with self.lock:
            self._insert_agent(dict(a, id=agent_id, is_pm=0))
            self.con.commit()
        return self.agent(agent_id)

    def update_agent(self, agent_id: str, fields: dict) -> dict:
        current = self.agent(agent_id)
        if not current:
            raise KeyError(agent_id)
        a = clean_agent(fields)
        if current["is_pm"] and a.get("adapter", "claude") != "claude":
            raise ValueError("The project manager runs in Claude Code.")
        _can_enable({**current, **a})
        a = _stored(a)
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

    def tree(self, before: int | None = None, limit: int = 100) -> tuple[list[dict], bool]:
        """The newest tasks with all their reviews, and whether there are older ones."""
        rows = self.q("SELECT * FROM tasks WHERE review_of IS NULL AND id<? ORDER BY id DESC LIMIT ?",
                      (before or 1 << 60, limit + 1))
        more, rows = len(rows) > limit, rows[:limit]
        ids = [r["id"] for r in rows]
        rows += self.q(f"SELECT * FROM tasks WHERE review_of IN ({','.join('?' * len(ids))})", ids) if ids else []
        return [_task(r) for r in rows], more

    def tasks(self, status: str | None = None, limit: int = 200) -> list[dict]:
        if status == "open":
            rows = self.q(f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(OPEN))}) ORDER BY id DESC LIMIT ?",
                          (*OPEN, limit))
        elif status:
            rows = self.q("SELECT * FROM tasks WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = self.q("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,))
        return [_task(r) for r in rows]

    def create_task(self, title: str, brief: str, agent: str, cwd: str, after: list[int] | None = None, *,
                    kind: str = "read", criteria: list[str] | None = None, minutes: float | None = None,
                    token_budget: int | None = None, manager: str = "pm", why: str = "", difficulty: str = "normal",
                    risk: str = "", private: bool | None = None, homelab: bool = False, review: bool = False,
                    review_of: int | None = None) -> dict:
        title, brief = (title or "").strip(), (brief or "").strip()
        if not title or not brief:
            raise ValueError("A task needs a title and a goal.")
        a = self.agent(agent)
        if not a or a["is_pm"]:
            raise ValueError(f"No worker called {agent}.")
        if not a["enabled"]:
            raise ValueError(f"{a['nick']} is turned off.")
        check_folder(a, cwd)
        after = [int(t) for t in (after or [])]
        for t in after:
            if not self.task(t):
                raise ValueError(f"Task {t} doesn't exist.")
        if kind not in KINDS:
            raise ValueError(f"A task's kind is {' or '.join(KINDS)}.")
        criteria = [str(c).strip()[:500] for c in criteria or [] if str(c).strip()][:30]
        if len(title) > 200 or len(brief) > BRIEF_MAX:
            raise ValueError(f"The title can be 200 characters and the goal {BRIEF_MAX:,}. Put longer material in a file.")
        if minutes is not None and not 1 <= float(minutes) <= 24 * 60:
            raise ValueError("The time budget is 1 to 1440 minutes.")
        if token_budget is not None and int(token_budget) < 1000:
            raise ValueError("The token budget is at least 1000.")
        if difficulty not in ("easy", "normal", "hard"):
            raise ValueError("difficulty is easy, normal or hard.")
        if homelab and not a["homelab"]:
            raise ValueError(f"{a['nick']} has no homelab access.")
        if review and kind != "code":
            raise ValueError("Only code tasks can be reviewed.")
        row = dict(title=title, brief=brief, agent=agent, cwd=cwd, status="waiting", after=json.dumps(after),
                   created=time.time(), kind=kind, criteria=json.dumps(criteria), minutes=minutes, token_budget=token_budget,
                   manager=(manager or "pm")[:60], why=(why or "").strip()[:500] or None, difficulty=difficulty,
                   risk=(risk or "").strip()[:500] or None, private=None if private is None else int(private),
                   homelab=int(homelab), review=int(review), review_of=review_of)
        tid = self.x(f"INSERT INTO tasks ({','.join(f'\"{k}\"' for k in row)}) VALUES ({','.join('?' * len(row))})",
                     tuple(row.values()))
        self.log("task", f"#{tid} {title} handed to {a['nick']}", task=tid, agent=agent)
        return self.task(tid)

    def set_task(self, task_id: int, **fields) -> dict:
        bad = set(fields) - {"status", "approved", "session", "conversation", "started", "finished", "result",
                             "reported", "cost_usd", "tokens", "agent", "nudged", "token", "login_until", "repo", "base",
                             "base_branch", "branch", "worktree", "tests", "files", "collected", "merge", "merge_note", "why",
                             "attempts", "ran_as", "held", "review", "reviewed", "verdict"}
        if bad:
            raise ValueError(f"Can't set {', '.join(sorted(bad))}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"Unknown status {fields['status']}")
        fields = {k: json.dumps(v) if k in TASK_JSON else v for k, v in fields.items()}
        self.x(f"UPDATE tasks SET {','.join(f'\"{k}\"=?' for k in fields)} WHERE id=?", [*fields.values(), task_id])
        return self.task(task_id)

    def move_task(self, task_id: int, old: str, new: str) -> bool:
        """Change a status only if it is still `old`: agents' MCP servers write this database too."""
        with self.lock:
            cur = self.con.execute("UPDATE tasks SET status=? WHERE id=? AND status=?", (new, task_id, old))
            self.con.commit()
            return cur.rowcount == 1

    def reviews(self, task_id: int) -> list[dict]:
        return [_task(r) for r in self.q("SELECT * FROM tasks WHERE review_of=? ORDER BY id", (task_id,))]

    # ---------- limits ----------
    def limits(self) -> dict:
        return {"max_running": self.get_meta("max_running") or MAX_RUNNING, "paused": bool(self.get_meta("paused"))}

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

    def task_by_token(self, token: str) -> dict | None:
        """The task a worker's token belongs to, while the task is open."""
        r = self.q("SELECT * FROM tasks WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),)) if token else []
        return _task(r[0]) if r and r[0]["status"] in OPEN else None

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
    for k in TASK_JSON:
        r[k] = json.loads(r.get(k) or "[]")
    return r


def _agent(r: dict) -> dict:
    for k in ("folders", "fallback"):
        r[k] = json.loads(r.get(k) or "[]")
    return r


def _stored(a: dict) -> dict:
    """An agent's fields as columns."""
    a = dict(a)
    for k in ("folders", "fallback"):
        if k in a:
            a[k] = json.dumps(a[k])
    if "adapter" in a:
        p = adapters.get(a["adapter"])
        a.update(runtime=p.cli, provider=p.provider)
    return a


def _can_enable(a: dict) -> None:
    p = adapters.get(a.get("adapter") or "claude")
    if p.stub and a.get("enabled", 1):
        raise ValueError(f"{p.label} isn't available yet, so this worker has to stay off.")


def check_folder(agent: dict, cwd: str) -> None:
    if not folder_allowed(agent, cwd):
        raise ValueError(f"{agent['nick']} only works in {', '.join(agent['folders'])}.")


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
        elif k == "adapter":
            adapters.get(v)
        elif k == "folders":
            v = list(dict.fromkeys(os.path.realpath(f.strip()) for f in v if f.strip()))
            for f in v:
                if not os.path.isdir(f):
                    raise ValueError(f"Folder not found: {f}")
        elif k == "fallback":
            v = list(dict.fromkeys(str(x) for x in v if x))[:5]
            if not all(ID_RE.fullmatch(x) for x in v):
                raise ValueError("A fallback is a worker's id.")
        elif k == "max_tasks":
            v = int(v)
            if not 1 <= v <= 10:
                raise ValueError("A worker can run 1 to 10 tasks at the same time.")
        elif k == "tier" and v not in TIERS:
            raise ValueError(f"Tier must be one of {', '.join(TIERS)}.")
        elif k == "auto" and v not in AUTO:
            raise ValueError(f"Auto-start must be one of {', '.join(AUTO)}.")
        elif k == "auto_limit":
            v = int(v)
            if not 0 <= v <= 100:
                raise ValueError("The usage limit is a percentage, 0-100.")
        elif k in ("enabled", "homelab"):
            v = int(bool(v))
        elif k == "sort":
            v = int(v)
        out[k] = v
    return out


def needs_approval(agent: dict, claude_pct: float | None, plans: dict | None = None) -> bool:
    """Whether a task for this agent waits for the owner. 'under' checks the short window of the worker's plan, or
    its longest if it has no short one (unknown usage counts as over the limit), and asks anyway when a week is nearly
    used up."""
    if agent["auto"] == "auto":
        return False
    if agent["auto"] == "under":
        from . import routing
        short, week = (routing._pct(agent, plans, None, s) for s in (True, False))
        pct = claude_pct if agent["adapter"] == "claude" else short if short is not None else week
        return pct is None or pct >= agent["auto_limit"] or (week or 0) >= routing.WEEK_ASK
    return True
