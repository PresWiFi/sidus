"""Scheduled tasks: a task template with a schedule, an owner from the Team and a mode. No model is involved here.

script: a fixed command run under sidus-run. A job with a crontab line keeps being started by cron; one made in Sidus
        without a line is started from tick(). Every run is mirrored as a finished task with no tokens.
agent:  each time it is due, tick() makes an ordinary task for the owner. It also gets a run in agents.db (trigger
        'agent'), so events, replies, pause and run history work the same for both modes.

A template's name is the job's name in agents.db, which also holds whether it is paused. Templates are in pm.db."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import threading
import time

from ..agents import api as jobs
from ..agents import cron
from ..agents import db as adb
from ..files import inside_workspace
from ..notify.telegram import scrub
from ..schedules import next_cron
from . import access, automation, worktrees
from . import db as pmdb

MODES = ("script", "agent")
TOKENS, MINUTES = 60_000, 20
FAILS = 3                      # agent runs that failed in a row before the schedule pauses itself
HOLD_WHY = f"Claude usage is at the daily check's {automation.HOLD}% hold"
lock = threading.RLock()      # the tick and Run now: a run and its task are made together
_SUGGEST = (("papershop", "builder"), ("launchlab", "principal-engineer"))


def templates(d) -> dict[str, dict]:
    return {r["name"]: r for r in d.q("SELECT * FROM schedules")}


def get(d, name: str) -> dict | None:
    r = d.q("SELECT * FROM schedules WHERE name=?", (name,))
    return r[0] if r else None


def _set(d, name: str, **fields) -> None:
    d.x(f"UPDATE schedules SET {','.join(f'{k}=?' for k in fields)} WHERE name=?", (*fields.values(), name))


def _suggest(d, name: str, job: cron.Job | None, cwd: str) -> str:
    text = f"{name} {cwd} {job.command if job else ''}".lower().replace("-", "").replace("_", "")
    owner = next((o for key, o in _SUGGEST if key in text), "engineer")
    return owner if d.agent(owner) else ""


def sync(d) -> None:
    """Jobs that already exist become script-mode templates with no owner and a suggestion for one. Nothing about them
    changes: not their crontab line, their history or who owns them once set."""
    known = templates(d)
    rows = {r["name"]: r for r in jobs.q("SELECT name, cwd FROM agents")}
    lines = {j.agent: j for j in cron.jobs() if j.agent}
    for name in sorted((set(rows) | set(lines)) - set(known)):
        job = lines.get(name)
        cwd = (rows.get(name) or {}).get("cwd") or ""
        d.x("INSERT OR IGNORE INTO schedules (name, title, grp, suggested, created, since) VALUES (?, ?, ?, ?, ?, ?)",
            (name, name, jobs._project(cwd, job and job.command), _suggest(d, name, job, cwd), time.time(), time.time()))


# ---------- creating and editing ----------

def _clean(d, t: dict) -> dict:
    if t["mode"] not in MODES:
        raise ValueError("The mode is script or agent.")
    t["title"] = scrub((t["title"] or "").strip())[:200] or t["name"]
    t["grp"] = (t["grp"] or "").strip()[:60]
    t["schedule"] = " ".join((t["schedule"] or "").split())
    if t["schedule"]:
        next_cron(t["schedule"], dt.datetime.now())   # raises ValueError
    a = d.agent(t["owner"]) if t["owner"] else None
    if t["owner"] and not a:
        raise ValueError(f"No Team member called {t['owner']}.")
    if a and a["operator"]:
        raise ValueError(f"{a['nick']} is an operator and can't own scheduled tasks.")
    if a and (no := access.release_refuses(a, {"scheduled": t["name"]})):
        raise ValueError(f"{a['nick']} {no}.")
    in_cron = cron.for_agent(t["name"])
    if in_cron and (t["schedule"] or t["mode"] == "agent"):
        raise ValueError(f"A crontab line already runs {t['name']}. Remove it first, or it would run twice.")
    t["cwd"] = os.path.realpath(os.path.expanduser(t["cwd"])) if t["cwd"] else ""
    if t["cwd"] and not os.path.isdir(t["cwd"]):
        raise ValueError(f"Folder not found: {t['cwd']}")
    t["command"], t["brief"] = (t["command"] or "").strip(), (t["brief"] or "").strip()
    t["minutes"] = float(t["minutes"] or MINUTES)
    t["token_budget"] = int(t["token_budget"] or TOKENS)
    if t["mode"] == "script":
        if not in_cron and t["schedule"] and not t["command"]:
            raise ValueError("A script task needs a command.")
        return t
    if not a:
        raise ValueError("An agent task needs an owner.")
    if not a["enabled"] and not a["is_pm"]:
        raise ValueError(f"{a['nick']} is turned off.")
    if not t["brief"] or len(t["brief"]) > pmdb.BRIEF_MAX:
        raise ValueError(f"An agent task needs a brief of up to {pmdb.BRIEF_MAX:,} characters.")
    if not t["cwd"] or not inside_workspace(t["cwd"]):
        raise ValueError("The folder must be inside a workspace.")
    pmdb.check_folder(a, t["cwd"])
    if t["kind"] not in pmdb.KINDS:
        raise ValueError(f"A task's kind is {' or '.join(pmdb.KINDS)}.")
    if t["kind"] == "code":
        worktrees.need_repo(t["cwd"])
        if not access.grants(a, {"kind": t["kind"]})["code"]:
            raise ValueError(f"{a['nick']} is not allowed to change project code.")
    if not 1 <= t["minutes"] <= 24 * 60:
        raise ValueError("The time budget is 1 to 1440 minutes.")
    if t["token_budget"] < 1000:
        raise ValueError("The token budget is at least 1000.")
    return t


FIELDS = ("title", "grp", "owner", "mode", "schedule", "brief", "command", "cwd", "kind", "minutes", "token_budget")


def create(d, name: str, fields: dict) -> dict:
    name = adb.check_name(name)
    sync(d)
    if get(d, name):
        raise ValueError(f"A scheduled task called {name} already exists.")
    t = _clean(d, {"name": name, "title": "", "grp": "", "owner": "", "mode": "script", "schedule": "", "brief": "",
                   "command": "", "cwd": "", "kind": "read", "minutes": MINUTES, "token_budget": TOKENS,
                   **{k: v for k, v in fields.items() if k in FIELDS and v is not None}})
    now = time.time()
    jobs.x("INSERT OR IGNORE INTO agents (name, cwd, first_seen, last_seen) VALUES (?, ?, ?, ?)", (name, t["cwd"] or None, now, now))
    row = {"name": name, **{k: t[k] for k in FIELDS}, "created": now, "since": now, "last_fired": now}
    d.x(f"INSERT INTO schedules ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    d.log("task", f"Scheduled task {t['title']} created", agent=t["owner"] or None)
    return get(d, name)


def update(d, name: str, fields: dict) -> dict:
    sync(d)
    old = get(d, name)
    if not old:
        raise KeyError(name)
    t = _clean(d, {**old, **{k: v for k, v in fields.items() if k in FIELDS and v is not None}})
    changed = {k: t[k] for k in FIELDS if t[k] != old[k]}
    now = time.time()
    if "owner" in changed:
        changed.update(suggested="", since=now)
    if "schedule" in changed or "mode" in changed:
        changed.update(last_fired=now, failures=0)
    if changed:
        _set(d, name, **changed)
        if "owner" in changed:
            d.log("task", f"Scheduled task {t['title']}: owner is now {(d.agent(t['owner']) or {}).get('nick', 'nobody')}",
                  agent=t["owner"] or None)
    return get(d, name)


def confirm(d, name: str, owner: str) -> dict:
    """The owner's answer to a suggestion: who it belongs to, or nobody ('')."""
    update(d, name, {"owner": owner})
    _set(d, name, suggested="")
    return get(d, name)


def forget(d, name: str) -> None:
    d.x("DELETE FROM schedules WHERE name=?", (name,))


def resumed(d, name: str) -> None:
    d.x("UPDATE schedules SET failures=0, last_fired=? WHERE name=?", (time.time(), name))


# ---------- running ----------

def open_task(d, name: str) -> dict | None:
    r = d.q(f"SELECT id, status FROM tasks WHERE scheduled=? AND status IN ({','.join('?' * len(pmdb.OPEN))})",
            (name, *pmdb.OPEN))
    return r[0] if r else None


def _running(name: str) -> bool:
    jobs._settle_running()
    return bool(jobs.q("SELECT 1 FROM runs WHERE agent=? AND status='running'", (name,)))


def run(d, t: dict, manual: bool = False, hook: int | None = None) -> dict:
    """Start one run of a template that cron doesn't start. hook: the webhook delivery that asks for it, see hooks.py."""
    with lock:
        if t["mode"] == "agent" and (o := open_task(d, t["name"])):
            raise ValueError(f"{t['name']} is waiting for your answer." if o["status"] == "needs_you"
                             else f"{t['name']} is already running.")
        return _run(d, t, manual, hook)


def _run(d, t: dict, manual: bool, hook: int | None = None) -> dict:
    if t["mode"] == "script":
        if not t["command"]:
            raise KeyError(t["name"])
        shell = f"/bin/sh -c {shlex.quote(t['command'])}"
        cron.start(cron.wrapped_command(t["name"], t["cwd"] or os.path.expanduser("~"), shell, str(jobs.write_shim())),
                   manual=manual)
        return {"started": True, "how": "command"}
    run_id = new_run(t["name"], t["cwd"], manual)
    try:
        a = d.agent(t["owner"])
        task = d.create_task(t["title"], t["brief"], t["owner"], t["cwd"], kind=t["kind"], minutes=t["minutes"],
                             token_budget=t["token_budget"], manager="schedule", hook=hook,
                             why=f"Scheduled task {t['name']}" + (f", webhook delivery {hook}" if hook else ""),
                             allow_pm=bool(a and a["is_pm"]))
    except ValueError as e:
        _end_run(run_id, "failed", f"Couldn't start: {e}")
        _failed(d, t, str(e))
        raise
    d.set_task(task["id"], scheduled=t["name"], mode="agent", run_id=run_id)
    return {"started": True, "how": "task", "task": task["id"]}


def new_run(name: str, cwd: str, manual: bool) -> int:
    """The run in agents.db that goes with an agent task."""
    with jobs._lock:
        return jobs.con().execute(
            "INSERT INTO runs (agent, started, status, cwd, command, trigger) VALUES (?, ?, 'running', ?, ?, 'agent')",
            (name, time.time(), cwd, "manual" if manual else "schedule")).lastrowid


def _end_run(run_id: int, status: str, output: str) -> None:
    data = output.encode()
    jobs.OUT_DIR.mkdir(parents=True, exist_ok=True)
    (jobs.OUT_DIR / f"{run_id}.log").write_bytes(data)
    jobs.x("UPDATE runs SET status=?, ended=?, exit_code=?, output_bytes=? WHERE id=?",
           (status, time.time(), {"ok": 0, "failed": 1}.get(status), len(data), run_id))


def _failed(d, t: dict, why: str, notify=None) -> None:
    n = (get(d, t["name"]) or t)["failures"] + 1
    _set(d, t["name"], failures=n)
    if n >= FAILS:
        jobs.set_paused(t["name"], True)
        d.log("task", f"Scheduled task {t['title']} paused after {n} failures in a row", agent=t["owner"] or None)
        (notify or jobs_notify)(f"{t['title']} is paused", f"It failed {n} times in a row. Last: {why[:300]}")


def jobs_notify(title: str, body: str) -> None:
    from .api import _notify
    _notify(title, body)


def _finish_agent_runs(d, notify) -> None:
    for r in jobs.q("SELECT id, agent, status, ended FROM runs WHERE trigger='agent' AND status IN ('running', 'blocked')"):
        found = d.q("SELECT id, status, result, collected FROM tasks WHERE run_id=? AND mode='agent'", (r["id"],))
        task = found[0] if found else None
        if task and task["status"] == "needs_you":
            # Answered in its tab and blocked again: the run is still 'blocked' from the first time.
            if r["status"] == "running" or float(d.get_meta(f"blocked_at:{task['id']}") or 0) > r["ended"]:
                _block(d, r, task, notify)
            continue
        if task and task["status"] in pmdb.OPEN:
            continue
        status = "ok" if task and task["status"] in ("done", "cancelled") else "failed"
        _end_run(r["id"], status, f"Task #{task['id']} {task['status']}\n\n{task['result'] or ''}\n" if task
                 else "Its task is gone.\n")
        if r["status"] == "blocked":   # its questions are moot now
            jobs.x("UPDATE events SET dismissed=? WHERE run_id=? AND reply=1 AND dismissed IS NULL", (time.time(), r["id"]))
        t = get(d, r["agent"])
        if not t:
            continue
        if task and task["status"] == "done":
            _set(d, t["name"], failures=0)
        elif task and task["status"] == "failed":
            _failed(d, t, task["result"] or "no result", notify)


def _block(d, r: dict, task: dict, notify) -> None:
    """A run that needs the owner: it stops counting as running and waits under "Needs you" for an answer."""
    why = task["result"] or "No reason given."
    _end_run(r["id"], "blocked", f"Task #{task['id']} needs_you\n\n{why}\n")
    key = f"block_event:{r['id']}"
    with jobs._lock:   # an earlier block's "needs you" is replaced by this one; questions the agent raised itself stay
        jobs.con().execute("UPDATE events SET dismissed=? WHERE id=? AND dismissed IS NULL", (time.time(), d.get_meta(key)))
        event = adb.add_event(jobs.con(), r["agent"], why, "attention", run_id=r["id"], reply=True)
    d.set_meta(key, event)


def _resume_answered(d, resume, notify) -> None:
    """A blocked run the owner has answered goes on as a new task, which reads the answer. An answer is a reply to one of
    the run's questions, or anything sent after the block. An earlier message didn't see the question."""
    for task in d.q("SELECT id, scheduled, run_id FROM tasks WHERE mode='agent' AND status='needs_you'"):
        blocked = float(d.get_meta(f"blocked_at:{task['id']}") or 0) or None
        last = jobs.q("""SELECT MAX(ts) AS ts FROM replies WHERE agent=? AND taken IS NULL
                         AND (event_id IN (SELECT id FROM events WHERE run_id=? AND reply=1)
                              OR ts >= COALESCE(?, (SELECT ended FROM runs WHERE id=?)))""",
                      (task["scheduled"], task["run_id"], blocked, task["run_id"]))[0]["ts"]
        failed = f"resume_failed:{task['id']}"
        if not last or d.get_meta(failed) == last:
            continue
        try:
            resume(task["id"])
        except (KeyError, ValueError, OSError) as e:
            d.set_meta(failed, last)   # try again only after another reply
            why = f"Couldn't continue task #{task['id']}: {e}"
            with jobs._lock:
                adb.add_event(jobs.con(), task["scheduled"], why, "error")


def _mirror(d, t: dict, now: float) -> None:
    """A script run is a task too: finished, no model, no tokens."""
    if not t["owner"]:
        return
    since = max(t["since"], now - (adb.KEEP_DAYS - 1) * 86400)
    last = d.q("SELECT COALESCE(MAX(run_id), 0) AS m FROM tasks WHERE scheduled=? AND mode='script'", (t["name"],))[0]["m"]
    open_ids = [r["run_id"] for r in d.q("SELECT run_id FROM tasks WHERE scheduled=? AND mode='script' AND status='running'",
                                         (t["name"],))]
    rows = jobs.q(f"""SELECT * FROM runs WHERE agent=? AND trigger!='agent' AND
                      ((id > ? AND started >= ?) OR id IN ({','.join('?' * len(open_ids)) or 'NULL'})) ORDER BY id""",
                  (t["name"], last, since, *open_ids))
    for r in rows:
        status = {"running": "running", "ok": "done"}.get(r["status"], "failed")
        ended = None if status == "running" else r["ended"] or now
        result = None if status == "running" else "Ran without a model." if status == "done" else \
            f"The command {'stopped without finishing' if r['status'] == 'lost' else 'failed with exit code %s' % r['exit_code']}."
        if r["id"] in open_ids:
            d.x("UPDATE tasks SET status=?, finished=?, collected=?, result=? WHERE run_id=? AND mode='script'",
                (status, ended, ended, result, r["id"]))
            continue
        brief = (r["command"] or t["command"] or t["name"])[:pmdb.BRIEF_MAX]
        d.x("""INSERT INTO tasks (title, brief, agent, cwd, status, created, started, finished, collected, reported, result,
               tokens, cost_usd, manager, ran_as, scheduled, mode, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'schedule', ?, ?, 'script', ?)""",
            (t["title"], brief, t["owner"], r["cwd"] or t["cwd"] or "", status, r["started"], r["started"], ended, ended,
             r["started"], result, json.dumps({"adapter": "script", "model": "", "tier": "script"}), t["name"], r["id"]))
    for r in d.q("SELECT run_id FROM tasks WHERE scheduled=? AND mode='script' AND status='running'", (t["name"],)):
        if not jobs.q("SELECT 1 FROM runs WHERE id=?", (r["run_id"],)):
            d.x("UPDATE tasks SET status='failed', finished=?, collected=? WHERE run_id=? AND mode='script'",
                (now, now, r["run_id"]))


def _due(t: dict, now: float) -> bool:
    try:
        return next_cron(t["schedule"], dt.datetime.fromtimestamp(t["last_fired"] or t["created"])).timestamp() <= now
    except ValueError:
        return False


def tick(d, now: float | None = None, notify=None, resume=None) -> None:
    """Called from the runner's tick. A time missed while Sidus was down fires once."""
    with lock:
        _tick(d, now or time.time(), notify, resume)


def _tick(d, now: float, notify, resume) -> None:
    sync(d)
    _finish_agent_runs(d, notify)
    if resume:
        _resume_answered(d, resume, notify)
    paused = {r["name"] for r in jobs.q("SELECT name FROM agents WHERE paused=1")}
    for t in templates(d).values():
        if t["schedule"] and not cron.for_agent(t["name"]) and _due(t, now):
            _set(d, t["name"], last_fired=now)
            name = t["name"]
            if name in paused:
                jobs.x("UPDATE agents SET skipped=skipped+1, last_skipped=? WHERE name=?", (now, name))
            elif _running(name) or open_task(d, name):
                d.log("task", f"Scheduled task {t['title']} skipped: its last run is still going", agent=t["owner"] or None)
            else:
                try:
                    run(d, t)
                except (KeyError, ValueError, OSError) as e:
                    d.log("task", f"Scheduled task {t['title']} couldn't start: {e}", agent=t["owner"] or None)
        if t["mode"] == "script":
            _mirror(d, t, now)
    d.x("DELETE FROM tasks WHERE mode='script' AND created < ?", (now - adb.KEEP_DAYS * 86400,))


def hold(d, t: dict, a: dict, now: float) -> str | None:
    """Why a scheduled agent run may not start yet: the same limit the daily check puts on Claude work."""
    if not t.get("scheduled") or a["adapter"] != "claude":
        return None
    short, week = automation._claude(d, now)
    return HOLD_WHY if short is None or week is None or max(short, week) >= automation.HOLD else None


def waiting_replies(name: str) -> int:
    return jobs.q("SELECT COUNT(*) AS n FROM replies WHERE agent=? AND taken IS NULL", (name,))[0]["n"]


# ---------- for the pages ----------

def decorate(d, rows: list[dict]) -> None:
    """Adds the template to the rows of jobs.agents_view()."""
    found = templates(d)
    for a in rows:
        t = found.get(a["name"]) or {}
        a.update({k: t.get(k) for k in FIELDS if k not in ("command", "cwd", "schedule")}, group=t.get("grp") or a["project"],
                 command_text=t.get("command") or "", folder=t.get("cwd") or "", suggested=t.get("suggested") or "",
                 owner=t.get("owner") or "", mode=t.get("mode") or "script", in_crontab=bool(a["schedule"]))
        a["title"] = t.get("title") or a["name"]
        cronline = a.pop("schedule")
        if not cronline and t.get("schedule"):
            try:
                nxt = next_cron(t["schedule"], dt.datetime.now()).timestamp()
            except ValueError:
                nxt = None
            cronline = {"schedule": t["schedule"], "summary": cron.describe(t["schedule"]), "command": t["command"],
                        "source": "Sidus", "next_run": nxt}
        a["schedule"] = cronline
        a["cron"] = t.get("schedule") or ""


def valid_name(title: str) -> str:
    """A job name from a title."""
    return re.sub(r"[^a-z0-9._-]+", "-", title.lower()).strip("-._")[:64]

