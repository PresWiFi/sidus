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
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import access, adapters, connections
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
SAMPLE_EVERY, SAMPLE_KEEP = 30 * 60, 180 * 86400   # plan_samples
PRIORITIES = (1, 2, 3)                   # 1 is the most urgent
PLAN_STATUSES = ("open", "done", "dropped")   # of goals and milestones, see goals.py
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
    homelab INTEGER NOT NULL DEFAULT 0,          -- may be given homelab tasks; which key: runner.homelab_key
    fallback TEXT NOT NULL DEFAULT '[]',         -- who takes over when it can't start or go on, in order
    operator INTEGER NOT NULL DEFAULT 0,         -- changes this machine, as root outside the sandbox; only the owner sets it
    denied TEXT NOT NULL DEFAULT '[]',           -- access keys the owner has removed
    release INTEGER NOT NULL DEFAULT 0,          -- the release agent, see set_release_agent. Never changes
    role_note TEXT NOT NULL DEFAULT '',          -- a manager's text about the role, see teams.py. SOUL.md is the owner's
    retired INTEGER NOT NULL DEFAULT 0,          -- 1: a manager turned it off (teams.py), so it may turn it on again
    created REAL NOT NULL DEFAULT 0              -- ids are reused: what is older than this was about another worker
);
CREATE TABLE IF NOT EXISTS agent_touched (       -- what happened to an agent once; a template undo keeps such a worker
    agent TEXT NOT NULL,
    created REAL NOT NULL,                -- agents.created: ids are reused
    what TEXT NOT NULL CHECK(what IN ('on','edited')),
    PRIMARY KEY (agent, created, what)
);
CREATE TABLE IF NOT EXISTS team_changes (        -- what a manager changed in its team, see teams.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    by TEXT NOT NULL CHECK(by IN ('pm','owner')),
    action TEXT NOT NULL,                 -- add, retire, restore, change_role, move, tailor, tailor_on or undo
    agent TEXT NOT NULL,                  -- the worker; of a move, the one that got the task
    task INTEGER,
    before TEXT NOT NULL,                 -- JSON: the changed fields and their old values
    after TEXT NOT NULL,                  -- JSON: the same fields, new values
    why TEXT NOT NULL,
    at REAL NOT NULL,
    undoes INTEGER UNIQUE REFERENCES team_changes(id)
);
CREATE TRIGGER IF NOT EXISTS team_changes_no_update BEFORE UPDATE ON team_changes BEGIN
    SELECT RAISE(ABORT, 'team_changes are append-only');
END;
CREATE TRIGGER IF NOT EXISTS team_changes_no_delete BEFORE DELETE ON team_changes BEGIN
    SELECT RAISE(ABORT, 'team_changes are append-only');
END;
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
    text TEXT NOT NULL,
    event TEXT,                           -- structured rows only, see outbox.EVENTS. The Activity page hides them
    ref TEXT                              -- JSON: {task, from, to}, {milestone} or {key}
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS outbox (               -- webhooks to deliver, see outbox.py. Delivered ones are removed
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery TEXT NOT NULL,               -- the same on every try
    event TEXT NOT NULL,
    body TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0,     -- failed ones
    next REAL NOT NULL                    -- when to try
);
CREATE TABLE IF NOT EXISTS hooks_in (             -- incoming webhooks, see hooks.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token INTEGER NOT NULL UNIQUE,        -- its own integration token, in sidus.db
    name TEXT NOT NULL,
    action TEXT NOT NULL,                 -- record or run
    template TEXT NOT NULL DEFAULT '',    -- run: the scheduled task it starts
    fields TEXT NOT NULL,                 -- JSON: [{name, type, options}]
    per_day INTEGER NOT NULL DEFAULT 6,   -- runs
    on_ INTEGER NOT NULL DEFAULT 1,
    off_why TEXT NOT NULL DEFAULT '',     -- when Sidus switched it off
    bad INTEGER NOT NULL DEFAULT 0,       -- bad payloads in a row
    hits TEXT NOT NULL DEFAULT '[]',      -- times of the last hour's requests
    created REAL NOT NULL,
    revoked REAL
);
CREATE TABLE IF NOT EXISTS hook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hook INTEGER NOT NULL,
    idem TEXT,                            -- the sender's Idempotency-Key; removed with the payload after 30 days
    received REAL NOT NULL,
    status TEXT NOT NULL,                 -- inbox, backlog, dismissed; or waiting, started, skipped
    payload TEXT,                         -- JSON, from the sender
    ran REAL,                             -- when its run was started
    task INTEGER,
    why TEXT,                             -- why it was skipped
    UNIQUE (hook, idem)
);
CREATE INDEX IF NOT EXISTS hook_deliveries_status ON hook_deliveries (status);
CREATE INDEX IF NOT EXISTS hook_deliveries_received ON hook_deliveries (received);
CREATE INDEX IF NOT EXISTS hook_deliveries_ran ON hook_deliveries (ran);
CREATE TABLE IF NOT EXISTS tool_calls (           -- what workers ran, see toollog.py. Rows are never removed
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    summary TEXT NOT NULL,                -- secrets scrubbed
    ok INTEGER,                           -- 1 success, 0 error, NULL no result seen
    UNIQUE (task, call_id)
);
CREATE TABLE IF NOT EXISTS call_sources (task INTEGER NOT NULL, conversation TEXT NOT NULL, home TEXT NOT NULL,
                                         UNIQUE (task, conversation, home));
CREATE TABLE IF NOT EXISTS chats (                -- the PM's conversations, one per day or per "New chat"
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT 'claude',
    conversation_id TEXT NOT NULL DEFAULT '',
    claude_id TEXT UNIQUE,                    -- compatibility for older Sidus versions
    started REAL NOT NULL,                    -- first seen by Sidus
    ended REAL,
    title TEXT,                               -- the first thing the owner asked
    note TEXT                                 -- handoff note written when it ended
);
CREATE TABLE IF NOT EXISTS backlog (       -- ideas not handed out yet, added by the owner or the PM
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    added REAL NOT NULL,
    by TEXT NOT NULL,
    project_id INTEGER,
    milestone INTEGER,
    priority INTEGER NOT NULL DEFAULT 2,
    due TEXT                                 -- YYYY-MM-DD
);
CREATE TABLE IF NOT EXISTS proposals (     -- improvement proposals, see proposals.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    text TEXT NOT NULL,
    by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',     -- open, accepted or dismissed
    created REAL NOT NULL,
    decided REAL,
    backlog INTEGER,                         -- the item accepting it made
    baseline TEXT                            -- how the work went when it was accepted
);
CREATE UNIQUE INDEX IF NOT EXISTS proposals_open ON proposals (kind, subject) WHERE status='open';
CREATE TABLE IF NOT EXISTS goals (          -- see goals.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    priority INTEGER NOT NULL DEFAULT 2,
    due TEXT,
    project_id INTEGER
);
CREATE TABLE IF NOT EXISTS milestones (     -- a sprint is a milestone with dates
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal INTEGER NOT NULL,
    title TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    starts TEXT,
    due TEXT,
    priority INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'open',
    position INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS template_applications (   -- see templates.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template TEXT NOT NULL,
    version INTEGER NOT NULL,
    items TEXT NOT NULL,                     -- JSON: [{kind, id, values}] made, with their first values
    at REAL NOT NULL,
    undone REAL,
    result TEXT,                             -- JSON: what the undo removed and kept
    by TEXT NOT NULL DEFAULT 'owner'         -- owner or pm: who applied it
);
CREATE UNIQUE INDEX IF NOT EXISTS template_applications_active ON template_applications (template) WHERE undone IS NULL;
CREATE TABLE IF NOT EXISTS schedules (    -- scheduled tasks: the template, see scheduled.py
    name TEXT PRIMARY KEY,                   -- the job's name in agents.db
    title TEXT NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',          -- an agent id; empty: unassigned
    mode TEXT NOT NULL DEFAULT 'script',     -- script or agent
    schedule TEXT NOT NULL DEFAULT '',       -- cron expression Sidus fires; empty: not scheduled, or cron has it
    brief TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'read',
    minutes REAL NOT NULL DEFAULT 20,
    token_budget INTEGER NOT NULL DEFAULT 60000,
    failures INTEGER NOT NULL DEFAULT 0,     -- agent runs failed in a row
    last_fired REAL,
    suggested TEXT NOT NULL DEFAULT '',      -- owner proposed for a migrated job, until the owner answers
    created REAL NOT NULL,
    since REAL NOT NULL                      -- runs from here on belong to the current owner
);
CREATE TABLE IF NOT EXISTS hire_requests (   -- see hires.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requester TEXT NOT NULL,                 -- the agent that asked
    task INTEGER NOT NULL,                   -- and the task it was on
    role TEXT NOT NULL,
    why TEXT NOT NULL,
    workload TEXT NOT NULL,
    tier TEXT NOT NULL,                      -- the tier it suggested
    status TEXT NOT NULL,                    -- review (with the project manager), owner, declined, approved
    config TEXT NOT NULL,                    -- the agent that approval makes; fixed once approved
    notes TEXT,                              -- the project manager's
    reason TEXT,                             -- the owner's, when declined
    agent TEXT,                              -- the agent made
    created REAL NOT NULL,
    reviewed REAL,
    decided REAL,
    pinged REAL,                             -- when the project manager was last asked
    told REAL,                               -- when the requester heard it was declined
    by_pm INTEGER NOT NULL DEFAULT 0         -- 1: the project manager approved it, not the owner
);
CREATE TABLE IF NOT EXISTS threads (       -- team conversations, see threads.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opener TEXT NOT NULL,
    subject TEXT NOT NULL,
    task INTEGER,                            -- the opener's task; empty: the project manager's chat
    kind TEXT NOT NULL DEFAULT 'ask',        -- ask, or hire (the discussion of a hire request)
    hire_id INTEGER,
    status TEXT NOT NULL,                    -- open, closed
    created REAL NOT NULL,
    updated REAL NOT NULL,
    closed REAL
);
CREATE TABLE IF NOT EXISTS thread_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread INTEGER NOT NULL,
    sender TEXT NOT NULL,                    -- an agent id, or owner
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,                      -- question, answer, failed, note
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    context TEXT,
    state TEXT,                              -- questions: pending, answered, failed, escalated
    asker TEXT,                              -- who gets the answer, if not the sender (an escalated question)
    asker_task INTEGER,
    answer_task INTEGER,
    wait INTEGER NOT NULL DEFAULT 0,         -- the asker's task is paused for it
    depth INTEGER NOT NULL DEFAULT 1,
    reply_to INTEGER,
    delivered REAL,                          -- when the asker got the answer
    options TEXT                             -- a question to the owner: JSON list of the answers to pick from
);
CREATE INDEX IF NOT EXISTS thread_messages_thread ON thread_messages (thread);
-- An agent's own way into another system. Its private key and token are files, see connections.py.
CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,    -- never used twice: it names the key's file
    agent TEXT NOT NULL,
    name TEXT NOT NULL,                      -- the ssh host alias
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    user TEXT NOT NULL DEFAULT '',
    public_key TEXT NOT NULL DEFAULT '',     -- empty: no SSH, only a token
    host_key TEXT NOT NULL DEFAULT '',       -- the one the owner confirmed
    offered TEXT NOT NULL DEFAULT '[]',      -- JSON list: what the host answered, for the owner to compare
    token_env TEXT NOT NULL DEFAULT '',      -- the variable its token is given as; empty: no token
    created REAL NOT NULL,
    UNIQUE (agent, name)
);
CREATE TRIGGER IF NOT EXISTS connections_go_with_agent AFTER DELETE ON agents BEGIN
    DELETE FROM connections WHERE agent=OLD.id;
END;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);   -- e.g. claude_pct, kept fresh by the runner
-- Team memory is stored in pm.db. Text is separate so redaction can erase it without changing its record.
CREATE TABLE IF NOT EXISTS mem_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT NOT NULL,
    channel TEXT NOT NULL CHECK(channel IN ('owner','Sidus','agent','shared file')),
    source_id TEXT NOT NULL DEFAULT '',
    day TEXT NOT NULL,
    "commit" TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    task INTEGER REFERENCES tasks(id),       -- the task it came from; empty: none
    homelab INTEGER NOT NULL DEFAULT 0,      -- only homelab tasks may read it, as with items from a homelab task
    text_hash TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS mem_records_no_update BEFORE UPDATE ON mem_records BEGIN
    SELECT RAISE(ABORT, 'mem_records are append-only');
END;
CREATE TRIGGER IF NOT EXISTS mem_records_no_delete BEFORE DELETE ON mem_records BEGIN
    SELECT RAISE(ABORT, 'mem_records are append-only');
END;
CREATE TABLE IF NOT EXISTS mem_text (
    record INTEGER PRIMARY KEY REFERENCES mem_records(id),
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mem_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record INTEGER NOT NULL REFERENCES mem_records(id),
    state TEXT NOT NULL CHECK(state IN ('unconfirmed','confirmed','withdrawn','superseded','redacted')),
    who TEXT NOT NULL,
    at REAL NOT NULL,
    why TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER IF NOT EXISTS mem_states_no_update BEFORE UPDATE ON mem_states BEGIN
    SELECT RAISE(ABORT, 'mem_states are append-only');
END;
CREATE TRIGGER IF NOT EXISTS mem_states_no_delete BEFORE DELETE ON mem_states BEGIN
    SELECT RAISE(ABORT, 'mem_states are append-only');
END;
CREATE TABLE IF NOT EXISTS mem_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record INTEGER NOT NULL REFERENCES mem_records(id),
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(record, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(text, content='mem_items', content_rowid='id');
CREATE TABLE IF NOT EXISTS mem_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source INTEGER NOT NULL REFERENCES mem_records(id),
    target INTEGER NOT NULL REFERENCES mem_records(id),
    kind TEXT NOT NULL,
    UNIQUE(source, target, kind), CHECK(source != target)
);
CREATE TABLE IF NOT EXISTS mem_redacted (hash TEXT PRIMARY KEY);   -- redacted content, never indexed again
CREATE TABLE IF NOT EXISTS mem_reads (          -- who searched memory for what; agents' memory tools write it
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    who TEXT NOT NULL,
    query TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_samples (           -- plan usage over time, see DB.sample_plans
    platform TEXT NOT NULL,                  -- claude, codex
    "window" TEXT NOT NULL,                  -- the limit's name
    resets REAL,
    pct REAL NOT NULL,
    at REAL NOT NULL,
    seen REAL                                -- when a reading last showed this pct
);
CREATE INDEX IF NOT EXISTS plan_samples_window ON plan_samples (platform, "window", at);
CREATE TABLE IF NOT EXISTS mem_covered (event INTEGER PRIMARY KEY);   -- log lines a decision record stands for
CREATE TABLE IF NOT EXISTS mem_sources (          -- what the indexer has read, see memory.tick
    unit TEXT NOT NULL,                   -- a row or file, e.g. task:12
    key TEXT NOT NULL,                    -- a part of it: the section of a file
    hash TEXT NOT NULL,                   -- of what was recorded
    record INTEGER NOT NULL REFERENCES mem_records(id),
    PRIMARY KEY (unit, key)
);
CREATE INDEX IF NOT EXISTS mem_states_record ON mem_states(record, id);
CREATE INDEX IF NOT EXISTS mem_items_record ON mem_items(record, ordinal);
CREATE INDEX IF NOT EXISTS mem_links_source ON mem_links(source);
CREATE INDEX IF NOT EXISTS mem_links_target ON mem_links(target);
"""

# Added after 0.18, so they are added to old files too. The defaults fit tasks from before them.
TASK_COLUMNS = {
    "project_id": "INTEGER",                      # from the backlog item it hands out; a milestone's goal comes first
    "kind": "TEXT NOT NULL DEFAULT 'read'",
    "criteria": "TEXT NOT NULL DEFAULT '[]'",     # what has to be true when it's done
    "minutes": "REAL",                            # time budget
    "token_budget": "INTEGER",
    "manager": "TEXT NOT NULL DEFAULT 'pm'",      # who handed it out: pm (gets results in its chat), or another session
    "token": "TEXT",                              # sha256 of the worker's access token
    "login_until": "REAL",                        # when the sign-in its CLI was started with runs out
    "login_hash": "TEXT",                          # one-way hash of the access token given to a sandboxed worker
    "repo": "TEXT", "base": "TEXT", "base_branch": "TEXT", "branch": "TEXT", "worktree": "TEXT",   # see worktrees.py
    "tests": "TEXT NOT NULL DEFAULT '[]'",        # [{command, passed, details}], from finish()
    "files": "TEXT NOT NULL DEFAULT '[]'",        # [{path, status, added, removed}], from git
    "collected": "REAL",                          # when Sidus gathered the result after it ended
    "merge": "TEXT", "merge_note": "TEXT",        # MERGE, and why, or what went wrong
    "why": "TEXT",                                # why this worker
    "difficulty": "TEXT NOT NULL DEFAULT 'normal'", "risk": "TEXT",     # see routing.py; risk: why it needs Opus
    "private": "INTEGER",                         # 0: a free model may read it; empty: nobody said
    "homelab": "INTEGER NOT NULL DEFAULT 0",      # it needs a homelab SSH key
    "operator": "INTEGER NOT NULL DEFAULT 0",     # it changes this machine: only for an operator, who gets nothing else
    "attempts": "TEXT NOT NULL DEFAULT '[]'",     # earlier workers: [{agent, why, ran_as, started, ended, tokens, cost_usd}]
    "ran_as": "TEXT NOT NULL DEFAULT '{}'",       # {adapter, model, tier} when it started; the worker may change later
    "held": "TEXT",                               # why it isn't starting yet
    "review": "INTEGER NOT NULL DEFAULT 0",       # have the result reviewed before it is reported
    "tester": "INTEGER NOT NULL DEFAULT 0",       # the review includes a tester, as it does when a risk is stated
    "reviewed": "REAL",                           # when that was finished
    "review_of": "INTEGER", "verdict": "TEXT",    # on a review: the task it checks, and approve or changes
    "unreported": "INTEGER NOT NULL DEFAULT 0",   # done without a finish(): nothing in it is verified
    "conflict_of": "INTEGER",                     # a conflict task (release.py): the first task whose conflicts it resolves.
                                                  # It is a retry of that task, or of an earlier conflict task
    "retry_of": "INTEGER",                        # the failed, stuck or cancelled task this one takes over from
    "scheduled": "TEXT",                          # the scheduled task it is a run of
    "mode": "TEXT",                               # agent or script, for those
    "run_id": "INTEGER",                          # its run in agents.db
    "thread": "INTEGER",                          # an answer task: the thread its question is in
    "paused_s": "REAL NOT NULL DEFAULT 0",        # seconds spent waiting for answers, left out of the time budget
    "built_from": "TEXT NOT NULL DEFAULT '[]'",   # [[task id, commit]] of the unmerged work its branch started from
    # Sidus's own run of the test command: {state: pending|passed|failed|timeout|not_checked, commit, command, details}.
    # Only the runner writes it.
    "sidus_check": "TEXT NOT NULL DEFAULT '{}'",
    "limits_applied": "INTEGER NOT NULL DEFAULT 0",  # task was started inside a limited systemd scope
    # What damage a Sidus change could do: {answer, reason, commit, void}. On a review its own answer, on the task
    # that was changed the project manager's. See policy.damage_answer.
    "damage": "TEXT NOT NULL DEFAULT '{}'",
    "milestone": "INTEGER",                       # see goals.py
    "priority": "INTEGER NOT NULL DEFAULT 2",
    "due": "TEXT",
    "hook": "INTEGER",                            # the webhook delivery that started it, see hooks.py. Never changes
    # History for metrics. Why it ended: finish, time, tokens, no_start, platform, tab_closed, exited, no_report or
    # dependency; empty if it was cancelled or ended before this was recorded.
    "end_why": "TEXT",
    "proposed": "INTEGER NOT NULL DEFAULT 0",     # by a project manager that only proposes: the owner starts and merges it
    "first_check": "TEXT",                        # passed, failed or timeout: Sidus's first test run, kept over re-tests
}
TASK_JSON = ("after", "criteria", "tests", "files", "attempts", "ran_as", "built_from", "sidus_check", "damage")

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
         model="nvidia/nemotron-3-ultra-550b-a55b:free", tier="free", auto="auto", enabled=0,
         strengths="Tests and routine code across a few files.",
         limits="Free tier: rate limited, and the provider may log prompts. Nothing sensitive."),
    dict(id="builder", nick="Altair", role="Builder", color="#be185d", adapter="openrouter",
         model="deepseek/deepseek-v4.1-flash", tier="paid", enabled=0, strengths="Longer multi-file changes when Claude is busy.",
         limits="Paid per token."),
    dict(id="refactorer", nick="Castor", role="Refactorer", color="#475569", adapter="codex",
         model="", tier="plan", strengths="Well-specified coding of any size, refactors and migrations.", limits="Uses your ChatGPT plan, not Claude."),
    dict(id="operator", operator=1, enabled=0, nick="Antares", role="Operator", color="#8a5a00", adapter="claude", model="sonnet", tier="plan", auto="ask",
         strengths="Changes this machine: installs packages, edits system files, manages services.",
         limits="Runs as root outside the sandbox. Operator tasks only, no homelab."),
]
# Joins the team when the owner turns on release_agent (policy.py).
RELEASE_AGENT = dict(id="release-agent", nick="Capella", role="Release agent", color="#475569", adapter="claude", model="sonnet",
                     tier="plan", auto="under", auto_limit=60, sort=60,
                     strengths="Releases of a project: merge order, changelog, deploy notes. Proposes merges and deploys.",
                     limits="Can't merge, approve, review or deploy. No homelab, operator, webhook or scheduled tasks. Name it as "
                            "worker; it is never picked by itself.")
AGENT_FIELDS = ("nick", "role", "color", "adapter", "server", "model", "tier", "strengths", "limits",
                "auto", "auto_limit", "enabled", "sort", "folders", "max_tasks",
                "homelab", "fallback", "operator", "task_tokens", "task_minutes", "month_tokens", "denied")
BACKER = ("adapter", "server", "model")   # what the project manager runs on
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


def printable(text: str) -> str:
    """Without control characters except newline and tab. Sent to a terminal, one could end a paste and press keys."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text.replace("\r\n", "\n"))


def reviewed_task(t: dict | None, get) -> int | None:
    """The task that review or test `t` checks, else None. A retried one has no review_of of its own: it is that of
    the one it takes over from. get(id) gives a task."""
    while t and not t["review_of"]:
        t = get(t["retry_of"]) if t["retry_of"] else None
    return t["review_of"] if t else None


def checks(t: dict, of: int) -> bool:
    """Whether review `t`, in a line of reviews of task `of`, looks at that task. If the task was retried first, a
    retried review is given the newer try, and says nothing about this one."""
    return bool(t["review_of"]) or not t["after"] or of in t["after"]


def _standing(tries: list[dict]) -> dict:
    """The try that speaks for a review and its retries: the latest. "changes" stands until a later try gives a verdict."""
    given = next((x for x in reversed(tries) if x["verdict"]), None)
    return given if given and given["verdict"] == "changes" else tries[-1]


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.lock = threading.RLock()
        self.con = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self.con.row_factory = sqlite3.Row
        with self.lock:
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.execute("PRAGMA secure_delete=ON")
            self.con.executescript(SCHEMA)
            with self.tx():   # all or nothing: sqlite3 would otherwise autocommit the rename and create
                self._migrate_chats()
            cols = {r[1] for r in self.con.execute("PRAGMA table_info(tasks)")}
            if "nudged" not in cols:
                self.con.execute("ALTER TABLE tasks ADD COLUMN nudged REAL")
            for name, kind in TASK_COLUMNS.items():
                if name not in cols:
                    self.con.execute(f'ALTER TABLE tasks ADD COLUMN "{name}" {kind}')
            for table, added in (("backlog", ("milestone", "priority", "due")), ("events", ("event", "ref"))):
                have = {r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}
                for name in added:
                    if name not in have:
                        kind = TASK_COLUMNS[name] if table == "backlog" else "TEXT"
                        self.con.execute(f'ALTER TABLE {table} ADD COLUMN "{name}" {kind}')
            if "project_id" not in {r[1] for r in self.con.execute("PRAGMA table_info(backlog)")}:
                self.con.execute("ALTER TABLE backlog ADD COLUMN project_id INTEGER")
            if "by_pm" not in {r[1] for r in self.con.execute("PRAGMA table_info(hire_requests)")}:
                self.con.execute("ALTER TABLE hire_requests ADD COLUMN by_pm INTEGER NOT NULL DEFAULT 0")
            if "by" not in {r[1] for r in self.con.execute("PRAGMA table_info(template_applications)")}:
                self.con.execute("ALTER TABLE template_applications ADD COLUMN by TEXT NOT NULL DEFAULT 'owner'")
            if "options" not in {r[1] for r in self.con.execute("PRAGMA table_info(thread_messages)")}:
                self.con.execute("ALTER TABLE thread_messages ADD COLUMN options TEXT")
            if "seen" not in {r[1] for r in self.con.execute("PRAGMA table_info(plan_samples)")}:
                self.con.execute("ALTER TABLE plan_samples ADD COLUMN seen REAL")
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
            cols = {r[1] for r in self.con.execute("PRAGMA table_info(agents)")}
            if "denied" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN denied TEXT NOT NULL DEFAULT '[]'")
            if "release" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN release INTEGER NOT NULL DEFAULT 0")
            if "role_note" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN role_note TEXT NOT NULL DEFAULT ''")
            if "retired" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
            if "created" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN created REAL NOT NULL DEFAULT 0")
            for name in ("task_tokens", "task_minutes", "month_tokens"):   # caps; 0: none
                if name not in cols:
                    self.con.execute(f"ALTER TABLE agents ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
            if new_operator := "operator" not in cols:
                self.con.execute("ALTER TABLE agents ADD COLUMN operator INTEGER NOT NULL DEFAULT 0")
            if not self.con.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
                for i, a in enumerate(DEFAULT_AGENTS):
                    self._insert_agent(dict(a, sort=i, fallback=FALLBACK.get(a["id"], [])))
            elif not self.con.execute("SELECT 1 FROM meta WHERE key='team_v2'").fetchone():
                self._upgrade_team()
            if new_operator and not self.con.execute("SELECT 1 FROM agents WHERE id='operator'").fetchone():
                self._insert_agent(dict(next(a for a in DEFAULT_AGENTS if a["id"] == "operator"), sort=50))
            self.con.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('team_v2', 'true')")
            self.con.commit()

    # ---------- helpers ----------
    def _migrate_chats(self) -> None:
        """Give PM conversations a platform-neutral identity while retaining the old Claude column."""
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(chats)")}
        if "platform" in cols and "conversation_id" in cols:
            self.con.execute("CREATE UNIQUE INDEX IF NOT EXISTS chats_identity ON chats "
                             "(platform, COALESCE(NULLIF(conversation_id, ''), claude_id))")
            self._chat_compat_trigger()
            if self.con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chats_legacy'").fetchone():
                self._recover_chats()
            return
        # Rebuild so identity is unique per platform. Keep claude_id populated for old Sidus readers/writers.
        self.con.execute("DROP INDEX IF EXISTS chats_identity")
        self.con.execute("ALTER TABLE chats RENAME TO chats_legacy")
        self.con.execute("""CREATE TABLE chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'claude',
            conversation_id TEXT NOT NULL DEFAULT '',
            claude_id TEXT UNIQUE,
            started REAL NOT NULL,
            ended REAL,
            title TEXT,
            note TEXT
        )""")
        self.con.execute("""INSERT INTO chats (id, platform, conversation_id, claude_id, started, ended, title, note)
            SELECT id, 'claude', claude_id, claude_id, started, ended, title, note FROM chats_legacy""")
        self.con.execute("DROP TABLE chats_legacy")
        self.con.execute("CREATE UNIQUE INDEX chats_identity ON chats "
                         "(platform, COALESCE(NULLIF(conversation_id, ''), claude_id))")
        self._chat_compat_trigger()

    def _recover_chats(self) -> None:
        """Merge back the rows an interrupted migration left in chats_legacy."""
        # Chats seen since then stay newest: open_chat() goes by id.
        top = self.con.execute("SELECT MAX(id) FROM (SELECT id FROM chats UNION ALL SELECT id FROM chats_legacy)").fetchone()[0]
        since = self.con.execute("SELECT MIN(started) FROM chats").fetchone()[0]
        self.con.execute("UPDATE chats SET id=id+?", (top or 0,))
        for r in self.con.execute("SELECT * FROM chats_legacy ORDER BY id").fetchall():
            found = self.con.execute("SELECT id FROM chats WHERE platform='claude' AND conversation_id=?",
                                     (r["claude_id"],)).fetchone()
            if found:   # seen again since: one chat, from its first start
                self.con.execute("UPDATE chats SET started=MIN(started, ?), ended=COALESCE(ended, ?), "
                                 "title=COALESCE(?, title), note=COALESCE(note, ?) WHERE id=?",
                                 (r["started"], r["ended"], r["title"], r["note"], found["id"]))
            else:   # an open one is over if another chat has started since
                self.con.execute("INSERT INTO chats (id, platform, conversation_id, claude_id, started, ended, title, note) "
                                 "VALUES (?, 'claude', ?, ?, ?, ?, ?, ?)",
                                 (r["id"], r["claude_id"], r["claude_id"], r["started"],
                                  since if r["ended"] is None else r["ended"], r["title"], r["note"]))
        self.con.execute("DROP TABLE chats_legacy")

    def _chat_compat_trigger(self) -> None:
        """Let an older Sidus insert a Claude row using only its original columns."""
        self.con.execute("""CREATE TRIGGER IF NOT EXISTS chats_legacy_insert AFTER INSERT ON chats
            WHEN NEW.conversation_id = '' AND NEW.claude_id IS NOT NULL
            BEGIN
                UPDATE chats SET conversation_id=NEW.claude_id WHERE id=NEW.id;
            END""")

    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            cur = self.con.execute(sql, args)
            self.con.commit()
            return cur.lastrowid

    @contextmanager
    def tx(self):
        """One write transaction: other processes can't change what is read in it before it is written."""
        with self.lock:
            if not self.con.in_transaction:
                self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
                self.con.commit()
            except BaseException:
                self.con.rollback()
                raise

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
        a = dict(_stored(a), created=time.time())
        cols = ["id", "is_pm", "created"] + [f for f in (*AGENT_FIELDS, "runtime", "provider") if f in a]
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

    def _check_operator(self, current: dict, a: dict, owner: bool) -> None:
        """Rules for an agent that is, was or becomes an operator. Only the owner makes one or turns one on."""
        new = {**current, **a}
        given = bool(new.get("operator")) != bool(current.get("operator"))
        if not given and not new.get("operator"):
            return
        if not owner and (given or new.get("enabled", 1) and not current.get("enabled")):
            raise ValueError("Only the owner can make an agent an operator or turn one on.")
        if given and current:
            if self.q(f"SELECT 1 FROM tasks WHERE agent=? AND status IN ({','.join('?' * len(OPEN))})", (current["id"], *OPEN)):
                raise ValueError("This agent has open tasks. Cancel or finish them first.")
            if self.q("SELECT 1 FROM schedules WHERE owner=?", (current["id"],)):
                raise ValueError("This agent has scheduled tasks. Give them to someone else first.")
        if new.get("operator"):
            if current and self.q("SELECT 1 FROM connections WHERE agent=?", (current["id"],)):
                raise ValueError("An operator runs outside the sandbox, so it can't have connections. Delete them first.")
            if new.get("is_pm"):
                raise ValueError("The project manager can't be an operator.")
            if new.get("homelab"):
                raise ValueError("An operator can't have homelab access.")
            if new.get("adapter", "claude") != "claude":
                raise ValueError("An operator runs in Claude Code: on other platforms Sidus can't record its tool calls.")
            a["fallback"] = []

    def set_release_agent(self, on: bool) -> None:
        """The owner's setting release_agent was turned on or off. The only place that makes a release agent."""
        a = self.agent(RELEASE_AGENT["id"])
        if a and not a["release"]:
            if on:
                raise ValueError(f"{a['nick']} already uses the id {a['id']}. Remove that agent first.")
            return
        with self.tx() as con:
            if on and not a:
                codex = self.pm()["adapter"] == "codex"   # it runs on a plan, like Codex or Claude
                self._insert_agent({**RELEASE_AGENT, **({"adapter": "codex", "model": ""} if codex else {})})
            con.execute("UPDATE agents SET enabled=?, release=1 WHERE id=?", (int(on), RELEASE_AGENT["id"]))

    def _check_release(self, current: dict, a: dict) -> None:
        """Rules for changing the release agent."""
        if not current["release"]:
            return
        new = {**current, **a}
        if new["operator"] or new["homelab"]:
            raise ValueError("The release agent can't be an operator or have homelab access.")
        if new["tier"] != "plan" or new["adapter"] not in ("claude", "codex"):
            raise ValueError("The release agent runs on a Claude or ChatGPT plan.")
        if new["enabled"] and not (self.get_meta("policy") or {}).get("release_agent"):
            raise ValueError("Turn the release agent on in Settings > Automation.")
        a["fallback"] = []

    def add_agent(self, agent_id: str, fields: dict, *, owner: bool = False) -> dict:
        """owner: the signed-in owner asked for this."""
        with self.tx():
            self.insert_agent(agent_id, fields, owner=owner)
        return self.agent(agent_id)

    def insert_agent(self, agent_id: str, fields: dict, *, owner: bool = False) -> dict:
        """add_agent without the commit. Call it inside tx()."""
        if not ID_RE.fullmatch(agent_id or ""):
            raise ValueError("An agent id is 1-40 lower-case letters, digits or dashes.")
        if self.agent(agent_id):
            raise ValueError(f"An agent with id {agent_id} already exists.")
        tier = adapters.get(fields.get("adapter") or "claude").tier
        a = clean_agent(dict({"nick": agent_id.title(), "sort": 100, "tier": tier}, **fields))
        _can_enable(a)
        self._check_operator({}, a, owner)
        self._insert_agent(dict(a, id=agent_id, is_pm=0))
        return self.agent(agent_id)

    def touch_agent(self, current: dict, changes: dict) -> None:
        """Note that the agent was turned on or edited, which changing it back doesn't undo. current: the agent before
        `changes`. Call it in the transaction that writes them."""
        what = []
        if "enabled" in changes and (current["enabled"] or changes["enabled"]):
            what.append("on")
        if any(k not in ("enabled", "retired") and v != current.get(k) for k, v in changes.items()):
            what.append("edited")
        for w in what:
            self.con.execute("INSERT OR IGNORE INTO agent_touched (agent, created, what) VALUES (?,?,?)",
                             (current["id"], current["created"], w))

    def touched(self, a: dict) -> set[str]:
        return {r["what"] for r in self.q("SELECT what FROM agent_touched WHERE agent=? AND created=?",
                                          (a["id"], a["created"]))}

    def update_agent(self, agent_id: str, fields: dict, *, owner: bool = False) -> dict:
        current = self.agent(agent_id)
        if not current:
            raise KeyError(agent_id)
        a = clean_agent(fields)
        if "denied" in a and not owner:
            raise ValueError("Only the owner's web sign-in can change denied access.")
        if current["is_pm"]:
            self._check_backer(current, a, owner)
        _can_enable({**current, **a})
        self._check_operator(current, a, owner)
        self._check_release(current, a)
        changes = dict(a)
        a = _stored(a)
        if a.get("enabled"):
            a["retired"] = 0   # if it is turned off again, that isn't the manager's doing
        if a:
            with self.tx() as con:
                self.touch_agent(current, changes)
                may = self.get_meta("policy") or {}
                if current["is_pm"] and may.get("pm_same_authority") and any(k in a and a[k] != current[k] for k in BACKER):
                    self.set_meta("policy", {**may, "pm_same_authority": False})   # it was given to what it ran on before
                con.execute(f"UPDATE agents SET {','.join(f'{k}=?' for k in a)} WHERE id=?", [*a.values(), agent_id])
        return self.agent(agent_id)

    @staticmethod
    def _check_backer(current: dict, a: dict, owner: bool) -> None:
        """Rules for what the project manager runs on."""
        if not any(k in a and a[k] != current[k] for k in BACKER):
            return
        if not owner:
            raise ValueError("Only the owner can change what the project manager runs on.")
        if a.get("adapter", current["adapter"]) != current["adapter"]:
            a.setdefault("model", "")    # the old one belongs to the other platform
            a.setdefault("server", "")
        new = {**current, **a}
        p = adapters.get(new["adapter"])
        if not p.pm:
            raise ValueError(f"The project manager can't run on {p.label}.")
        if p.needs_model and not new["model"]:
            raise ValueError(f"{p.label} needs a model, {p.model_hint}.")
        if p.needs_server and not new["server"]:
            raise ValueError(f"{p.label} needs a model server. Add one in Settings.")
        a["tier"] = p.tier

    def delete_agent(self, agent_id: str) -> None:
        a = self.agent(agent_id)
        if not a:
            raise KeyError(agent_id)
        if a["is_pm"]:
            raise ValueError("The project manager can't be removed.")
        if self.q("SELECT 1 FROM schedules WHERE owner=?", (agent_id,)):
            raise ValueError("This agent has scheduled tasks. Give them to someone else first.")
        if self.q(f"SELECT 1 FROM tasks WHERE agent=? AND status IN ({','.join('?' * len(OPEN))})", (agent_id, *OPEN)):
            raise ValueError("This agent has open tasks. Cancel or finish them first.")
        connections.forget(self, agent_id)
        self.x("DELETE FROM agents WHERE id=?", (agent_id,))

    # ---------- tasks ----------
    def task(self, task_id: int) -> dict | None:
        r = self.q("SELECT * FROM tasks WHERE id=?", (task_id,))
        return _task(r[0]) if r else None

    def tree(self, before: int | None = None, limit: int = 100) -> tuple[list[dict], bool]:
        """The newest tasks with all their reviews, and whether there are older ones."""
        rows = self.q(f"SELECT * FROM tasks WHERE review_of IS NULL AND {LATEST} AND id<? ORDER BY id DESC LIMIT ?",
                      (before or 1 << 60, limit + 1))
        more, rows = len(rows) > limit, rows[:limit]
        ids = [r["id"] for r in rows]
        rows += self.q(f"SELECT * FROM tasks WHERE review_of IN ({','.join('?' * len(ids))})", ids) if ids else []
        return [_task(r) for r in rows], more

    def tasks(self, status: str | None = None, limit: int = 200, scripts: str = "none") -> list[dict]:
        """Script runs are left out: nothing has to happen to them. scripts: none, latest (one per schedule) or all."""
        where = {"none": "COALESCE(mode, '') != 'script'", "latest": LATEST, "all": "1"}[scripts]
        args: tuple = ()
        if status == "open":
            where, args = f"{where} AND status IN ({','.join('?' * len(OPEN))})", OPEN
        elif status:
            where, args = f"{where} AND status=?", (status,)
        rows = self.q(f"SELECT * FROM tasks WHERE {where} ORDER BY id DESC LIMIT ?", (*args, limit))
        return [_task(r) for r in rows]

    def create_task(self, title: str, brief: str, agent: str, cwd: str, after: list[int] | None = None, *,
                    kind: str = "read", criteria: list[str] | None = None, minutes: float | None = None,
                    token_budget: int | None = None, manager: str = "pm", why: str = "", difficulty: str = "normal",
                    risk: str = "", private: bool | None = None, homelab: bool = False, review: bool = False,
                    tester: bool = False, review_of: int | None = None, retry_of: int | None = None,
                    allow_pm: bool = False, thread: int | None = None, operator: bool = False,
                    milestone: int | None = None, priority: int = 2, due: str | None = None,
                    hook: int | None = None, conflict_of: int | None = None, project_id: int | None = None,
                    proposed: bool = False) -> dict:
        title, brief = (title or "").strip(), (brief or "").strip()
        if not title or not brief:
            raise ValueError("A task needs a title and a goal.")
        a = self.agent(agent)
        if not a or a["is_pm"] and not allow_pm:
            raise ValueError(f"No worker called {agent}.")
        if not a["enabled"]:
            raise ValueError(f"{a['nick']} is turned off.")
        check_operator(a, operator)
        if operator:
            # Schedules, threads, reviews and other sessions hand out tasks under other names.
            if manager != "pm" or thread or review_of:
                raise ValueError("Only the project manager or the owner can give an operator tasks.")
            kind = "read"   # no branch: what it changes is the machine
        from . import access
        if no := access.release_refuses(a, {"hook": hook, "thread": thread, "review_of": review_of}):
            raise ValueError(f"{a['nick']} {no}.")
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
        if hook and (a["is_pm"] or kind != "read" or homelab or thread or review_of):
            raise ValueError("A webhook can only start a read-only task of a worker.")
        grants = access.grants(a, {"kind": kind, "homelab": homelab, "thread": thread, "hook": hook})
        if kind == "code" and not grants["code"]:
            raise ValueError(f"{a['nick']} is not allowed to change project code.")
        if homelab and not grants["homelab"]:
            raise ValueError(f"{a['nick']} is not allowed homelab access.")
        from . import routing
        if not homelab and routing.full_homelab(a["id"]):
            raise ValueError(f"{a['nick']} only takes homelab tasks.")
        if review and kind != "code":
            raise ValueError("Only code tasks can be reviewed.")
        plan = self._plan(milestone, priority, due)
        row = dict(title=title, brief=brief, agent=agent, cwd=cwd, status="waiting", after=json.dumps(after),
                   created=time.time(), kind=kind, criteria=json.dumps(criteria), minutes=minutes, token_budget=token_budget,
                   manager=(manager or "pm")[:60], why=(why or "").strip()[:500] or None, difficulty=difficulty,
                   risk=(risk or "").strip()[:500] or None, private=None if private is None else int(private),
                   homelab=int(homelab), operator=int(operator), review=int(review), tester=int(tester), review_of=review_of,
                   retry_of=retry_of, conflict_of=conflict_of, thread=thread, hook=hook, project_id=project_id,
                   proposed=int(proposed), **plan)
        with self.tx() as con:
            tid = con.execute(f"INSERT INTO tasks ({','.join(f'\"{k}\"' for k in row)}) VALUES ({','.join('?' * len(row))})",
                              tuple(row.values())).lastrowid
            self._event("task.status", tid, agent, None, row["status"])
        self.log("task", f"#{tid} {title} handed to {a['nick']}", task=tid, agent=agent)
        return self.task(tid)

    def set_task(self, task_id: int, **fields) -> dict:
        bad = set(fields) - {"status", "approved", "session", "conversation", "started", "finished", "result",
                             "reported", "cost_usd", "tokens", "agent", "nudged", "token", "login_until", "login_hash", "repo", "base",
                             "base_branch", "branch", "worktree", "tests", "files", "collected", "merge", "merge_note", "why",
                             "attempts", "ran_as", "held", "after", "review", "reviewed", "verdict", "unreported",
                             "scheduled", "mode", "run_id", "paused_s", "built_from", "sidus_check", "limits_applied",
                             "damage", "end_why", "first_check", "proposed"}
        if bad:
            raise ValueError(f"Can't set {', '.join(sorted(bad))}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"Unknown status {fields['status']}")
        if fields.get("status") == "needs_you":   # a schedule takes only later messages as the answer
            self.set_meta(f"blocked_at:{task_id}", time.time())
        fields = {k: json.dumps(v) if k in TASK_JSON else v for k, v in fields.items()}
        with self.tx() as con:
            old = con.execute('SELECT status, "merge" FROM tasks WHERE id=?', (task_id,)).fetchone()
            con.execute(f"UPDATE tasks SET {','.join(f'\"{k}\"=?' for k in fields)} WHERE id=?", [*fields.values(), task_id])
            for k in ("status", "merge"):
                if old and k in fields and fields[k] != old[k]:
                    agent = con.execute("SELECT agent FROM tasks WHERE id=?", (task_id,)).fetchone()["agent"]
                    self._event(f"task.{k}", task_id, agent, old[k], fields[k])
        return self.task(task_id)

    def move_task(self, task_id: int, old: str, new: str) -> bool:
        """Change a status only if it is still `old`: agents' MCP servers write this database too."""
        with self.tx() as con:
            cur = con.execute("UPDATE tasks SET status=? WHERE id=? AND status=?", (new, task_id, old))
            if cur.rowcount == 1 and old != new:
                agent = con.execute("SELECT agent FROM tasks WHERE id=?", (task_id,)).fetchone()["agent"]
                self._event("task.status", task_id, agent, old, new)
            return cur.rowcount == 1

    def conflict_tasks(self) -> list[dict]:
        return [_task(r) for r in self.q("SELECT * FROM tasks WHERE conflict_of IS NOT NULL ORDER BY id")]

    def reviews(self, task_id: int, every: bool = False) -> list[dict]:
        """The reviews and tests of a task. A retry replaces the one it takes over from; `every` gives all tries."""
        lines: dict[int, list[dict]] = {}
        for r in self.q("""WITH RECURSIVE line(id, first) AS (
                               SELECT id, id FROM tasks WHERE review_of=?
                               UNION SELECT t.id, line.first FROM tasks t JOIN line ON t.retry_of=line.id)
                           SELECT t.*, MIN(line.first) AS first_try FROM tasks t JOIN line ON line.id=t.id
                           GROUP BY t.id ORDER BY t.id""", (task_id,)):
            first, t = r.pop("first_try"), _task(r)
            if checks(t, task_id):
                lines.setdefault(first, []).append(t)
        if every:
            return sorted((t for tries in lines.values() for t in tries), key=lambda t: t["id"])
        return [_standing(tries) for tries in lines.values()]

    def retries(self, task_id: int) -> list[dict]:
        return [_task(r) for r in self.q("SELECT * FROM tasks WHERE retry_of=? ORDER BY id", (task_id,))]

    # ---------- backlog ----------
    def backlog(self) -> list[dict]:
        return self.q("SELECT * FROM backlog ORDER BY id")

    def _plan(self, milestone: int | None, priority: int, due: str | None) -> dict:
        """The planning fields of a task or backlog item, checked."""
        if milestone is not None and not self.q("SELECT 1 FROM milestones WHERE id=?", (milestone,)):
            raise ValueError(f"Milestone {milestone} doesn't exist.")
        return {"milestone": milestone, "priority": check_priority(priority), "due": check_date(due)}

    def set_plan(self, table: str, item_id: int, fields: dict, by: str = "owner") -> dict:
        """Set milestone, priority or due on a task or backlog item. A task's earlier and later tries
        and their reviews follow it: the board and milestones only hide a retried task that is beside its retry."""
        if bad := set(fields) - {"milestone", "priority", "due"} - ({"project_id"} if table == "backlog" else set()):
            raise ValueError(f"Can't set {', '.join(sorted(bad))}")
        with self.tx() as con:
            rows = self.q(f"SELECT * FROM {table} WHERE id=?", (item_id,))
            if not rows:
                raise KeyError(item_id)
            plan = self._plan(**{k: fields.get(k, rows[0][k]) for k in ("milestone", "priority", "due")})
            sql = f"UPDATE {table} SET milestone=?, priority=?, due=? WHERE id"
            if table == "tasks":   # back to the first try, then every retry and review from there
                sql = f"""WITH RECURSIVE
                    up(id) AS (SELECT ? UNION SELECT t.retry_of FROM tasks t JOIN up ON t.id=up.id WHERE t.retry_of),
                    family(id) AS (SELECT id FROM up UNION
                                   SELECT t.id FROM tasks t JOIN family f ON t.retry_of=f.id OR t.review_of=f.id)
                    {sql} IN (SELECT id FROM family)"""
                con.execute(sql, (item_id, *plan.values()))
            else:
                if "project_id" in fields:
                    plan["project_id"] = fields["project_id"]
                con.execute(f"UPDATE backlog SET {', '.join(f'{k}=?' for k in plan)} WHERE id=?", (*plan.values(), item_id))
        if fields:
            what = f"task #{item_id}" if table == "tasks" else f"backlog item {item_id}"
            self.log("plan", f"{by}: {what}: " + ", ".join(f"{k}={plan[k]!r}" for k in fields),
                     task=item_id if table == "tasks" else None)
        return plan

    def add_backlog(self, text: str, by: str = "owner", *, milestone: int | None = None, priority: int = 2,
                    due: str | None = None, project_id: int | None = None) -> dict:
        text = (text or "").strip()
        if not text or len(text) > 2000:
            raise ValueError("A backlog item is 1 to 2,000 characters.")
        plan = self._plan(milestone, priority, due)
        item = self.x("INSERT INTO backlog (text, added, by, project_id, milestone, priority, due) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (text, time.time(), by[:60], project_id, *plan.values()))
        return self.q("SELECT * FROM backlog WHERE id=?", (item,))[0]

    def remove_backlog(self, item_id: int) -> None:
        if not self.q("SELECT 1 FROM backlog WHERE id=?", (item_id,)):
            raise KeyError(item_id)
        self.x("DELETE FROM backlog WHERE id=?", (item_id,))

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

    def sample_plans(self, plans: dict, now: float) -> None:
        """Keep each limit window's usage when it changed, at most every SAMPLE_EVERY, for SAMPLE_KEEP.
        `seen` follows the readings' own time, so that unchanged can be told from not read."""
        with self.tx() as con:
            con.execute("DELETE FROM plan_samples WHERE at<?", (now - SAMPLE_KEEP,))
            for platform, windows in (plans or {}).items():
                for w in windows:
                    last = con.execute('SELECT rowid, resets, pct, at FROM plan_samples WHERE platform=? AND "window"=? '
                                       "ORDER BY at DESC LIMIT 1", (platform, w["name"])).fetchone()
                    read = min(w.get("as_of") or now, now)
                    same = last and (last["resets"], last["pct"]) == (w["resets"], w["pct"])
                    if same:
                        con.execute("UPDATE plan_samples SET seen=MAX(COALESCE(seen, at), ?) WHERE rowid=?", (read, last["rowid"]))
                    elif not last or now - last["at"] >= SAMPLE_EVERY:
                        con.execute('INSERT INTO plan_samples (platform, "window", resets, pct, at, seen) VALUES (?, ?, ?, ?, ?, ?)',
                                    (platform, w["name"], w["resets"], w["pct"], now, read))

    # ---------- PM chats ----------
    def chat_seen(self, conversation_id: str, now: float | None = None, platform: str = "claude") -> dict:
        self.x("INSERT OR IGNORE INTO chats (platform, conversation_id, claude_id, started) VALUES (?, ?, ?, ?)",
               (platform, conversation_id, conversation_id if platform == "claude" else None, now or time.time()))
        return self.chat(conversation_id, platform)

    def chat(self, conversation_id: str, platform: str | None = None) -> dict | None:
        """platform: only needed if two could have used the same id."""
        r = self.q("SELECT * FROM chats WHERE conversation_id=? AND platform=COALESCE(?, platform)", (conversation_id, platform))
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

    def end_chat(self, conversation_id: str, ended: float, note: str | None, title: str | None,
                 platform: str = "claude") -> None:
        self.chat_seen(conversation_id, ended, platform)
        self.x("UPDATE chats SET ended=?, note=?, title=COALESCE(?, title) WHERE platform=? AND conversation_id=?",
               (ended, note, title, platform, conversation_id))

    def chats(self, limit: int = 200) -> list[dict]:
        return self.q("SELECT * FROM chats ORDER BY started DESC LIMIT ?", (limit,))

    # ---------- activity ----------
    def log(self, kind: str, text: str, task: int | None = None, agent: str | None = None) -> int:
        return self.x("INSERT INTO events (ts, kind, task, agent, text) VALUES (?,?,?,?,?)",
               (time.time(), kind, task, agent, text[:1000]))

    def _event(self, event: str, task: int, agent: str, old: str | None, new: str | None) -> None:
        self.add_event(event, {"task": task, "from": old, "to": new},
                       f"#{task} {event.split('.')[1]}: {old or 'none'} to {new or 'none'}", task, agent)

    def add_event(self, event: str, ref: dict, text: str, task: int | None = None, agent: str | None = None) -> None:
        """A structured row, inside the caller's transaction. Only this writes `event` and `ref`."""
        self.con.execute("INSERT INTO events (ts, kind, task, agent, text, event, ref) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (time.time(), event.split(".")[0], task, agent, text, event, json.dumps(ref)))

    def events(self, limit: int = 100, before: int | None = None) -> list[dict]:
        """The activity log, without the structured rows."""
        return self.q("SELECT id, ts, kind, task, agent, text FROM events WHERE event IS NULL AND id<? ORDER BY id DESC LIMIT ?",
                      (before or 1 << 62, limit))


# every task, but of a schedule's script runs only the newest
LATEST = ("(COALESCE(mode, '') != 'script' OR id IN (SELECT MAX(id) FROM tasks WHERE mode='script' GROUP BY scheduled))")


def _task(r: dict) -> dict:
    for k in TASK_JSON:
        r[k] = json.loads(r.get(k) or ("{}" if k in ("sidus_check", "damage") else "[]"))
    return r


def _agent(r: dict) -> dict:
    for k in ("folders", "fallback", "denied"):
        r[k] = json.loads(r.get(k) or "[]")
    return r


def _stored(a: dict) -> dict:
    """An agent's fields as columns."""
    a = dict(a)
    for k in ("folders", "fallback", "denied"):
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


def check_operator(agent: dict, operator) -> None:
    """Operator tasks are for operators, and operators get nothing else."""
    if bool(operator) != bool(agent["operator"]):
        raise ValueError(f"{agent['nick']} only takes operator tasks." if agent["operator"]
                         else f"{agent['nick']} isn't an operator, so it can't take operator tasks.")


def check_priority(priority) -> int:
    if priority not in PRIORITIES:
        raise ValueError("Priority is 1, 2 or 3.")
    return int(priority)


def check_date(day: str | None) -> str | None:
    if not day:
        return None
    try:
        if date.fromisoformat(day).isoformat() == day:
            return day
    except (TypeError, ValueError):
        pass
    raise ValueError("A date looks like 2027-01-31.")


def clean_agent(f: dict) -> dict:
    from ..notify.telegram import scrub   # not at the top: it reads the settings

    out: dict = {}
    for k, v in f.items():
        if k not in AGENT_FIELDS:
            continue
        if k in ("nick", "role", "strengths", "limits", "model", "server"):
            v = str(v or "").strip()
            if k == "nick" and not v:
                raise ValueError("An agent needs a name.")
            v = scrub(v)[:60] if k in ("nick", "role") else v[:2000]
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
        elif k == "denied":
            if not isinstance(v, (list, tuple)) or any(x not in access.KEYS for x in v):
                raise ValueError("Denied access must be a list of known access keys.")
            v = list(dict.fromkeys(v))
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
        elif k in ("enabled", "homelab", "operator"):
            v = int(bool(v))
        elif k == "sort":
            v = int(v)
        elif k in ("task_tokens", "task_minutes", "month_tokens"):
            v = int(v)
            if v < 0:
                raise ValueError("A cap is 0 (none) or more.")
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
