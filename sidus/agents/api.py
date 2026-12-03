"""/api/agents: the Agents page. Reads agents.db and the crontab; starts and pauses jobs. No model is involved."""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import psutil
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..codex_sessions import codex_index
from ..config import settings
from .. import schedules
from ..sessions import index
from . import cron, crontab
from . import db as adb

router = APIRouter(prefix="/api/agents")
DB_PATH = adb.db_path(settings.data_dir)
OUT_DIR = adb.output_dir(settings.data_dir)
SHIM = settings.data_dir / "bin" / "sidus-run"
_lock = threading.Lock()
_con: sqlite3.Connection | None = None
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r(?!\n)")


def con() -> sqlite3.Connection:
    global _con
    if _con is None:
        _con = adb.connect(DB_PATH, shared=True)
    return _con


def q(sql: str, args=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in con().execute(sql, args).fetchall()]


def x(sql: str, args=()) -> int:
    with _lock:
        return con().execute(sql, args).rowcount


# ---------- the sidus-run command ----------

def write_shim() -> Path:
    """<data>/bin/sidus-run: starts the wrapper with this Sidus's Python and data folder. Rewritten at each start,
    so it follows updates and moves."""
    root = Path(__file__).resolve().parents[2]
    text = ("#!/bin/sh\n# Written by Sidus at startup. Records a job's runs for the Agents page: sidus-run --help\n"
            f"SIDUS_DATA_DIR={_sh(str(settings.data_dir))} PYTHONPATH={_sh(str(root))} "
            f"exec {_sh(sys.executable)} -m sidus.agents.run \"$@\"\n")
    SHIM.parent.mkdir(parents=True, exist_ok=True)
    if not SHIM.exists() or SHIM.read_text() != text:
        tmp = SHIM.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.chmod(0o755)
        tmp.replace(SHIM)
    return SHIM


def _sh(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def on_path() -> str | None:
    """Where `sidus-run` resolves on PATH (cron's PATH included), if it's this Sidus's shim."""
    for d in ("/usr/local/bin", "/usr/bin", "/bin", *os.environ.get("PATH", "").split(":")):
        p = Path(d) / "sidus-run"
        if d and p.exists():
            try:
                if p.resolve() == SHIM.resolve():
                    return str(p)
            except OSError:
                pass
    return None


def command_path() -> str:
    """The path to write in crontab lines. Always absolute: user crontabs run with PATH=/usr/bin:/bin, so a bare
    `sidus-run` in /usr/local/bin isn't found."""
    return on_path() or str(SHIM)


def startup() -> None:
    try:
        write_shim()
    except OSError as e:
        print(f"Agents: couldn't write {SHIM}: {e}", flush=True)
    try:
        with _lock:
            adb.prune(con(), settings.data_dir)
    except sqlite3.Error as e:
        print(f"Agents: {e}", flush=True)


# ---------- reading ----------

def _alive(run: dict) -> bool:
    try:
        p = psutil.Process(run["pid"])
        return p.create_time() <= run["started"] + 2
    except (psutil.Error, TypeError):
        return False


def _settle_running() -> None:
    """Runs whose wrapper is gone (killed, machine restarted) become "lost" instead of running forever."""
    for r in q("SELECT id, pid, started FROM runs WHERE status = 'running'"):
        if not _alive(r):
            x("UPDATE runs SET status = 'lost', ended = COALESCE(ended, ?) WHERE id = ? AND status = 'running'",
              (time.time(), r["id"]))


def _project(cwd: str | None, command: str | None = None) -> str:
    if not cwd and command:
        m = re.search(r"\bcd\s+(\S+)", command)
        cwd = m.group(1).strip("'\"") if m else None
    return Path(cwd).name if cwd else ""


def _is_quiet(r: dict) -> bool:
    return r["status"] == "ok" and not r["events"] and not r["output_bytes"]


def agents_view() -> dict:
    _settle_running()
    now = time.time()
    jobs = cron.jobs()
    by_agent = {j.agent: j for j in jobs if j.agent}
    rows = {r["name"]: r for r in q("SELECT * FROM agents")}
    seen = {r["agent"] for r in q("SELECT DISTINCT agent FROM runs UNION SELECT DISTINCT agent FROM events")}
    names = sorted(set(rows) | set(by_agent) | seen)
    day = now - 86400
    counts = {r["agent"]: r for r in q("""SELECT agent, COUNT(*) AS runs, SUM(status IN ('failed','lost')) AS failed
                                           FROM runs WHERE started >= ? GROUP BY agent""", (day,))}
    out = []
    for name in names:
        a, job = rows.get(name) or {}, by_agent.get(name)
        recent = q("SELECT * FROM runs WHERE agent = ? ORDER BY started DESC LIMIT 25", (name,))
        running = next((r for r in recent if r["status"] == "running"), None)
        finished = [r for r in recent if r["status"] != "running"]
        streak = 0
        for r in finished:
            if r["status"] == "ok":
                break
            streak += 1
        last_event = q("SELECT ts, level, text, link FROM events WHERE agent = ? ORDER BY ts DESC LIMIT 1", (name,))
        talks = bool(q("""SELECT 1 FROM events WHERE agent = ? AND reply = 1
                          UNION ALL SELECT 1 FROM replies WHERE agent = ? LIMIT 1""", (name, name)))
        state = ("running" if running else "paused" if a.get("paused") else
                 "failed" if streak else "ok" if finished else "new")
        c = counts.get(name) or {}
        out.append({
            "name": name, "state": state, "paused": bool(a.get("paused")), "project": _project(a.get("cwd"), job and job.command),
            "cwd": a.get("cwd"), "command": a.get("command"),
            "schedule": job.view() if job else None,
            "last_run": _run_brief(finished[0]) if finished else None,
            "running": _run_brief(running) if running else None,
            "failing": streak, "runs_24h": c.get("runs") or 0, "failed_24h": c.get("failed") or 0,
            "skipped": a.get("skipped") or 0, "last_skipped": a.get("last_skipped"),
            "last_event": last_event[0] if last_event else None,
            "seen": bool(a), "accepts_replies": talks,
        })
    other = [{**j.view(), "suggest": _suggest(j), "name": _job_name(j)} for j in jobs if not j.agent]
    tasks = tasks_view()
    return {"agents": out, "needs": needs_view(out, tasks), "other_jobs": other, "tasks": tasks, "setup": setup_view(),
            "timezone": time.strftime("%Z")}


def tasks_view() -> list[dict]:
    """Sidus's own scheduled tasks (prompts sent to an agent session on a schedule), for the Agents page."""
    now = time.time()
    out = []
    for t in sorted(schedules.tasks(), key=lambda t: t["name"].lower()):
        hist = schedules.runs(t["id"])
        out.append({"id": t["id"], "name": t["name"], "agent": t.get("agent") or "claude", "enabled": bool(t.get("enabled")),
                    "summary": schedules.describe(t["schedule"]), "next_run": t.get("next_run") if t.get("enabled") else None,
                    "last_run": hist[0] if hist else None, "cwd": t.get("cwd"),
                    "runs_24h": sum(1 for r in hist if r["at"] > now - 86400 and r["result"] in ("sent", "started"))})
    return out


_REDIRECTS = re.compile(r"(?:\s+(?:\d?>>?|&>>?)\s*(?:&\d|\S+))+\s*$")
_SHELL_OPS = re.compile(r"\|\||&&|[;|{}()`]|\$\(")
_SCRIPT_EXT = {".py", ".sh", ".bash", ".js", ".mjs", ".ts", ".rb", ".pl", ".php"}
_GENERIC = {"python", "python3", "bash", "sh", "node", "uv", "run", "env", "nice", "ionice", "timeout", "test", "cd",
            "exec", "sudo", "flock", "true", "run-parts", "npx", "npm", "bun", "deno", "ruby", "perl", "php", ""}


def _parts(job: cron.Job) -> tuple[str, str, str]:
    """(prefix kept before sidus-run: cd and flock, the command it runs, trailing redirections)."""
    m = re.match(r"^(\s*(?:cd\s+\S+\s*&&\s*)?)(.*)$", job.command.strip())
    prefix, rest = m.group(1), m.group(2)
    lock = re.match(r"^(flock\s+(?:-\S+\s+)*\S+\s+)(.*)$", rest)
    if lock:
        prefix, rest = prefix + lock.group(1), lock.group(2)
    tail = ""
    r = _REDIRECTS.search(rest)
    if r and r.start() > 0:
        rest, tail = rest[:r.start()], r.group(0)
    return prefix, rest, tail


def _job_name(job: cron.Job) -> str:
    return _guess_name(_parts(job)[1])


def _suggest(job: cron.Job, name: str | None = None) -> str:
    """The same crontab line, run through sidus-run. A leading `cd` and `flock` stay outside (so a skipped overlap
    isn't recorded), trailing redirections stay at the end, and a command made of several commands (`a || b`,
    `a; b`, `{ ... }`) runs as one `/bin/sh -c '...'` so all of it is tracked, not just the first part."""
    prefix, rest, tail = _parts(job)
    name = name or _guess_name(rest)
    if _SHELL_OPS.search(rest):
        rest = "/bin/sh -c " + shlex.quote(rest)
    user = f"{job.user} " if job.user else ""
    return f"{job.schedule} {user}{prefix}{command_path()} {name} -- {rest}{tail}"


def _guess_name(command: str) -> str:
    """A name from the script or program the command runs: the last path or script in it, else the first word."""
    words = [w.strip("'\"") for w in re.split(r"[\s;&|<>{}()]+", command)]
    words = [w for w in words if w and not w.startswith("-") and "=" not in w]
    def base(w: str) -> str:
        b = Path(w).name.lower()
        if Path(b).suffix in _SCRIPT_EXT:
            b = Path(b).stem
        b = re.sub(r"[^a-z0-9._-]+", "-", b).strip("-.")[:64]
        if not b or b in _GENERIC or b.startswith("python") or not adb.NAME_RE.fullmatch(b) or b in adb.RESERVED:
            return ""
        return b
    paths = [w for w in words if "/" in w or Path(w).suffix in _SCRIPT_EXT]
    for w in reversed(paths):
        if base(w):
            return base(w)
    for w in words:
        if base(w):
            return base(w)
    return "my-job"


def _run_brief(r: dict) -> dict:
    return {k: r[k] for k in ("id", "started", "ended", "status", "exit_code", "trigger", "events", "output_bytes")}


def needs_view(agents: list[dict] | None = None, tasks: list[dict] | None = None) -> list[dict]:
    items = [{"kind": "event", **e} for e in
             q("""SELECT id, ts, agent, run_id, level, text, link, reply FROM events
                  WHERE level IN ('attention','error') AND dismissed IS NULL ORDER BY ts DESC LIMIT 100""")]
    for a in agents or []:
        if a["failing"] and not a["running"]:
            r = a["last_run"]
            items.append({"kind": "failing", "agent": a["name"], "ts": r["ended"] or r["started"], "run_id": r["id"],
                          "level": "error", "count": a["failing"], "exit_code": r["exit_code"], "status": r["status"]})
    for t in tasks or []:
        r = t["last_run"]
        if t["enabled"] and r and r["result"] == "error":
            items.append({"kind": "task", "task": t["id"], "agent": t["name"], "ts": r["at"], "level": "error",
                          "text": r.get("detail") or "The last run failed."})
    return sorted(items, key=lambda i: -(i["ts"] or 0))


def counts() -> dict:
    """For the sidebar badge. Two small queries; cheap enough for the 15 s overview poll."""
    attention = q("SELECT COUNT(*) AS n FROM events WHERE level IN ('attention','error') AND dismissed IS NULL")[0]["n"]
    latest = q("""SELECT r.status FROM runs r JOIN (SELECT agent, MAX(started) AS s FROM runs
                  WHERE status != 'running' GROUP BY agent) m ON r.agent = m.agent AND r.started = m.s""")
    tasks = sum(1 for t in schedules.tasks() if t.get("enabled") and (schedules.runs(t["id"]) or [{}])[0].get("result") == "error")
    return {"attention": attention, "failing": sum(1 for r in latest if r["status"] in ("failed", "lost")) + tasks}


def setup_view() -> dict:
    return {"shim": str(SHIM), "on_path": on_path(), "cmd": command_path(), "cron": shutil.which("crontab") is not None}


def activity(agent: str | None, before: float | None, limit: int) -> dict:
    before = before or time.time() + 1
    args: list = [before]
    where = "ts < ?"
    if agent:
        where += " AND agent = ?"
        args.append(agent)
    events = q(f"SELECT id, ts, agent, run_id, level, text, link, dismissed, reply FROM events WHERE {where} "
               f"ORDER BY ts DESC LIMIT ?", (*args, limit))
    sent = q(f"SELECT id, ts, agent, event_id, text, taken FROM replies WHERE {where} ORDER BY ts DESC LIMIT ?",
             (*args, limit))
    rwhere = "started < ? AND status IN ('failed','lost')" + (" AND agent = ?" if agent else "")
    runs = q(f"SELECT * FROM runs WHERE {rwhere} ORDER BY started DESC LIMIT ?", (*args, limit))
    items = [{"kind": "event", **e} for e in events] + \
            [{"kind": "run", "ts": r["started"], "agent": r["agent"], "run": _run_brief(r)} for r in runs] + \
            [{"kind": "reply", **r} for r in sent]
    items.sort(key=lambda i: -i["ts"])
    items = items[:limit]
    return {"items": items, "more": len(items) == limit}


def runs_view(agent: str, before: float | None, limit: int, quiet: bool) -> dict:
    _settle_running()
    before = before or time.time() + 1
    cond = "" if quiet else "AND NOT (status = 'ok' AND events = 0 AND output_bytes = 0)"
    rows = q(f"SELECT * FROM runs WHERE agent = ? AND started < ? {cond} ORDER BY started DESC LIMIT ?",
             (agent, before, limit))
    quiet_n = q("""SELECT COUNT(*) AS n FROM runs WHERE agent = ? AND status = 'ok' AND events = 0
                   AND output_bytes = 0""", (agent,))[0]["n"]
    return {"runs": [{**_run_brief(r), "quiet": _is_quiet(r)} for r in rows], "more": len(rows) == limit,
            "quiet_count": quiet_n}


def run_detail(run_id: int) -> dict:
    _settle_running()
    rows = q("SELECT * FROM runs WHERE id = ?", (run_id,))
    if not rows:
        raise KeyError(run_id)
    r = rows[0]
    events = q("SELECT id, ts, level, text, link, dismissed, reply FROM events WHERE run_id = ? ORDER BY ts", (run_id,))
    path = OUT_DIR / f"{run_id}.log"
    try:
        output = _ANSI.sub("", path.read_bytes().decode("utf-8", "replace"))
    except FileNotFoundError:
        output = None
    return {"run": r, "events": events, "output": output, "sessions": _sessions_during(r)}


def _sessions_during(r: dict) -> list[dict]:
    """Claude Code and Codex conversations that started in the run's folder while it ran (e.g. `claude -p`)."""
    cwd, start, end = r.get("cwd"), r["started"] - 2, (r["ended"] or time.time()) + 2
    if not cwd:
        return []
    index.refresh()
    codex_index.refresh()
    out = []
    for s in index.list() + codex_index.list():
        c, t = s.get("cwd") or "", s.get("started") or 0
        if (c == cwd or c.startswith(cwd.rstrip("/") + "/")) and start <= t <= end:
            out.append({k: s.get(k) for k in ("id", "title", "agent", "started", "updated", "tokens", "models")})
    return sorted(out, key=lambda s: s["started"] or 0)


# ---------- actions ----------

def run_now(name: str) -> dict:
    _settle_running()
    if q("SELECT 1 FROM runs WHERE agent = ? AND status = 'running'", (name,)):
        raise ValueError(f"{name} is already running.")
    job = cron.for_agent(name)
    if job:
        cron.start(job.command, job.env)
        return {"started": True, "how": "crontab"}
    rows = q("SELECT cwd, command FROM agents WHERE name = ?", (name,))
    if not rows or not rows[0]["command"]:
        raise KeyError(name)
    cron.start(cron.wrapped_command(name, rows[0]["cwd"] or "/", rows[0]["command"], str(write_shim())))
    return {"started": True, "how": "last command"}


def _wake(name: str) -> str:
    """After a reply: start the agent so it can read it, unless it's running (it reads replies itself)."""
    _settle_running()
    if q("SELECT 1 FROM runs WHERE agent = ? AND status = 'running'", (name,)):
        return "running"
    try:
        run_now(name)
        return "started"
    except (KeyError, ValueError):
        return "queued"  # nothing Sidus can start; the agent reads it on its next run


def reply(event_id: int, text: str) -> dict:
    rows = q("SELECT agent, reply, dismissed FROM events WHERE id = ?", (event_id,))
    if not rows:
        raise KeyError(event_id)
    e = rows[0]
    if not e["reply"]:
        raise ValueError("This event doesn't take a reply.")
    if e["dismissed"]:
        raise ValueError("This question was already answered or dismissed.")
    with _lock:
        c = con()
        adb.add_reply(c, e["agent"], text, event_id)
        c.execute("UPDATE events SET dismissed = ? WHERE id = ?", (time.time(), event_id))
    return {"agent": e["agent"], "status": _wake(e["agent"])}


def message(name: str, text: str) -> dict:
    if not q("""SELECT 1 FROM events WHERE agent = ? AND reply = 1 UNION ALL
                SELECT 1 FROM replies WHERE agent = ? LIMIT 1""", (name, name)):
        raise ValueError(f"{name} doesn't read messages. An agent opts in by asking a question (reply=True).")
    with _lock:
        adb.add_reply(con(), name, text)
    return {"agent": name, "status": _wake(name)}


def set_paused(name: str, paused: bool) -> None:
    now = time.time()
    with _lock:
        c = con()
        c.execute("""INSERT INTO agents (name, first_seen, last_seen) VALUES (?, ?, ?) ON CONFLICT(name) DO NOTHING""",
                  (name, now, now))
        c.execute("UPDATE agents SET paused = ?, paused_at = ?, skipped = CASE WHEN ? THEN 0 ELSE skipped END WHERE name = ?",
                  (1 if paused else 0, now if paused else None, 1 if paused else 0, name))


def dismiss(event_id: int | None, agent: str | None = None) -> int:
    now = time.time()
    if event_id is not None:
        return x("UPDATE events SET dismissed = ? WHERE id = ? AND dismissed IS NULL", (now, event_id))
    if agent:
        return x("UPDATE events SET dismissed = ? WHERE agent = ? AND dismissed IS NULL AND level IN ('attention','error')",
                 (now, agent))
    return x("UPDATE events SET dismissed = ? WHERE dismissed IS NULL AND level IN ('attention','error')", (now,))


def forget(name: str) -> None:
    if cron.for_agent(name):
        raise ValueError(f"{name} is still in the crontab. Remove its line first.")
    ids = [r["id"] for r in q("SELECT id FROM runs WHERE agent = ?", (name,))]
    with _lock:
        c = con()
        c.execute("DELETE FROM replies WHERE agent = ?", (name,))
        c.execute("DELETE FROM runs WHERE agent = ?", (name,))
        c.execute("DELETE FROM events WHERE agent = ?", (name,))
        c.execute("DELETE FROM agents WHERE name = ?", (name,))
    for i in ids:
        (OUT_DIR / f"{i}.log").unlink(missing_ok=True)


# ---------- routes ----------

async def _call(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except KeyError:
        raise HTTPException(404, "No such agent or run")
    except ValueError as e:
        raise HTTPException(409, str(e))


def _name(name: str) -> str:
    try:
        return adb.check_name(name)
    except ValueError as e:
        raise HTTPException(400, str(e))


class PauseIn(BaseModel):
    paused: bool


class DismissIn(BaseModel):
    agent: str = ""


class ReplyIn(BaseModel):
    text: str


@router.get("")
async def list_agents():
    return await _call(agents_view)


@router.get("/activity")
async def get_activity(agent: str = "", before: float | None = None, limit: int = Query(50, ge=1, le=200)):
    return await _call(activity, _name(agent) if agent else None, before, limit)


@router.get("/runs/{run_id}")
async def get_run(run_id: int):
    return await _call(run_detail, run_id)


@router.post("/events/{event_id}/dismiss")
async def dismiss_event(event_id: int):
    return {"dismissed": await _call(dismiss, event_id)}


@router.post("/events/{event_id}/reply")
async def reply_event(event_id: int, body: ReplyIn):
    return await _call(reply, event_id, body.text)


@router.post("/events/dismiss")
async def dismiss_events(body: DismissIn):
    return {"dismissed": await _call(dismiss, None, _name(body.agent) if body.agent else None)}


@router.get("/a/{name}/runs")
async def get_runs(name: str, before: float | None = None, limit: int = Query(30, ge=1, le=200), quiet: bool = False):
    return await _call(runs_view, _name(name), before, limit, quiet)


@router.post("/a/{name}/run")
async def post_run(name: str):
    return await _call(run_now, _name(name))


@router.post("/a/{name}/message")
async def post_message(name: str, body: ReplyIn):
    return await _call(message, _name(name), body.text)


@router.post("/a/{name}/pause")
async def post_pause(name: str, body: PauseIn):
    await _call(set_paused, _name(name), body.paused)
    return {"paused": body.paused}


@router.delete("/a/{name}")
async def delete_agent(name: str):
    await _call(forget, _name(name))
    return {"ok": True}


class ScheduleIn(BaseModel):
    type: str
    every: int | None = None
    minute: int | None = None
    time: str | None = None
    days: list[int] | None = None
    expr: str | None = None


class JobIn(BaseModel):
    name: str
    schedule: ScheduleIn
    cwd: str
    command: str


class JobEditIn(BaseModel):
    line: str
    schedule: ScheduleIn | None = None
    command: str | None = None


class LineIn(BaseModel):
    line: str


class TrackIn(BaseModel):
    line: str
    name: str


def _sched(s: ScheduleIn | None) -> dict | None:
    return s.model_dump(exclude_none=True) if s else None


def _cwd(path: str) -> str:
    from ..files import inside_workspace
    p = os.path.realpath(os.path.expanduser((path or "").strip()))
    if not inside_workspace(p):
        raise HTTPException(400, "Pick a folder inside your workspaces.")
    return p


@router.post("/jobs")
async def add_job(body: JobIn):
    line = await _call(crontab.add, _name(body.name), _sched(body.schedule), _cwd(body.cwd), body.command, command_path())
    return {"line": line}


@router.put("/a/{name}/job")
async def edit_job(name: str, body: JobEditIn):
    return {"line": await _call(crontab.edit, _name(name), body.line, _sched(body.schedule), body.command)}


@router.post("/a/{name}/job/remove")
async def remove_job(name: str, body: LineIn):
    await _call(crontab.remove, _name(name), body.line)
    return {"ok": True}


@router.post("/track")
async def track_job(body: TrackIn):
    return {"line": await _call(crontab.track, body.line, _name(body.name), _suggest)}
