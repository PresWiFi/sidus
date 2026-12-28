"""/api/pm: agents (names, roles, models, soul files), tasks and the activity log.

Starting tasks and posting results back to the PM is runner.py's job; these routes only record decisions."""
from __future__ import annotations

import asyncio
import hmac
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from ..config import env, settings
from ..files import inside_workspace
from ..store import kv_get
from .. import asks, store, tmux
from . import access, adapters
from . import db as pmdb
from . import runner as pmrunner
from . import toollog
from . import authority, automation, backer, board, connections, costs, goals, deploy_request, forecast, hires, hooks, manager_box, memory, metrics, outbox, policy, proposals, routing, sandbox, scheduled, souls, teams, templates, threads, tool_access, worktrees
from .mcp import Server

router = APIRouter(prefix="/api/pm")
_db: pmdb.DB | None = None
USAGE_FRESH = 15 * 60  # older Claude usage than this counts as unknown


def db() -> pmdb.DB:
    global _db
    if _db is None:
        _db = pmdb.DB(settings.data_dir / "pm.db")
    return _db


_runner: pmrunner.Runner | None = None


def _notify(title: str, body: str) -> None:
    from ..notify.service import notifier
    try:
        notifier.add(title, body)
    except Exception:  # noqa: BLE001 - a phone notification is optional
        pass


def _waiting(items: dict, new: list) -> None:
    from ..notify.service import notifier
    notifier.sync_waiting(items, new)


def runner() -> pmrunner.Runner:
    global _runner
    if _runner is None or _runner.d is not db():
        _runner = pmrunner.Runner(db(), agents_dir(), settings.data_dir, claude_pct=claude_pct, usage=usage, plans=plans, notify=_notify,
                                  pm_cwd=settings.workspaces[0], activity=_last_activity, title=_chat_title,
                                  automate=True, chat_tokens=_chat_tokens,
                                  schedules=scheduled, waiting=_waiting)
    return _runner


def agents_dir() -> Path:
    return Path(env("AGENTS_DIR") or os.path.join(settings.workspaces[0], "agents")).expanduser()


def claude_pct() -> float | None:
    """The Claude 5-hour window's utilization, or None if Sidus hasn't read it recently."""
    u = kv_get("last_usage") or {}
    try:
        from datetime import datetime
        age = time.time() - datetime.fromisoformat(u["fetched_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    if age > USAGE_FRESH:
        return None
    return next((l["utilization"] for l in u.get("limits", []) if l.get("key") == "five_hour"), None)


def usage() -> dict:
    """Weekly limits for the PM, leaving out readings that are missing or old."""
    out: dict = {}
    if claude_pct() is not None:
        week = next((l["utilization"] for l in (kv_get("last_usage") or {}).get("limits", [])
                     if l.get("key") == "seven_day"), None)
        if week is not None:
            out["claude_7d_pct"] = week
    codex = kv_get("last_codex_usage") or {}
    if time.time() - (codex.get("as_of") or 0) < 86400:
        for w in codex.get("windows") or []:   # a free plan has one window of 30 days, the others 5 hours and a week
            m = w.get("window_minutes")
            if m and w.get("used_percent") is not None:
                out[f"chatgpt_{m // 1440}d_pct" if m >= 1440 else f"chatgpt_{m // 60}h_pct"] = w["used_percent"]
    return out


def plans() -> dict:
    """Every Claude and ChatGPT limit window, for routing.py."""
    from datetime import datetime
    out: dict = {"claude": [], "codex": []}
    u = kv_get("last_usage") or {}
    try:
        as_of = datetime.fromisoformat(u["fetched_at"]).timestamp()
        for l in u.get("limits", []):
            minutes = 300 if l["key"] == "five_hour" else 10080 if l["key"].startswith("seven_day") else None
            if minutes:
                model = "" if minutes == 300 else l["key"].removeprefix("seven_day").strip("_")
                if model and model not in ("opus", "sonnet", "haiku", "fable"):
                    continue   # a window for something else, such as other apps
                out["claude"].append({"name": "Claude 5-hour" if minutes == 300 else f"Claude weekly{' ' + model.title() if model else ''}",
                                      "minutes": minutes, "pct": l["utilization"], "as_of": as_of, "only": model,
                                      "resets": datetime.fromisoformat(l["resets_at"]).timestamp() if l.get("resets_at") else None})
    except (KeyError, TypeError, ValueError):
        pass
    c = kv_get("last_codex_usage") or {}
    for w in c.get("windows") or []:
        m = w.get("window_minutes")
        if w.get("used_percent") is not None:
            out["codex"].append({"name": f"ChatGPT {_span(m)}", "minutes": m or 10080, "pct": w["used_percent"],
                                 "as_of": c.get("as_of") or 0, "resets": w.get("resets_at")})
    return out


def _span(minutes: int | None) -> str:
    if not minutes:
        return "plan"
    return "weekly" if minutes == 10080 else f"{minutes // 1440}-day" if minutes >= 1440 else f"{minutes // 60}-hour"


async def _run(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except KeyError:
        raise HTTPException(404, "Not found")
    except ValueError as e:
        raise HTTPException(400, str(e))


def _agent_view(a: dict, pct: float | None) -> dict:
    a = dict(a)
    a["needs_approval"] = pmdb.needs_approval(a, pct, plans()) if not a["is_pm"] else False
    a["unavailable"] = (routing.unavailable(db(), a) or (None,))[0] if a["enabled"] else None
    a["soul_path"] = str(souls.path(agents_dir(), a["id"]))
    return a


# ---------- agents ----------

class AgentIn(BaseModel):
    id: str = ""
    nick: str | None = None
    role: str | None = None
    color: str | None = None
    adapter: str | None = None
    server: str | None = None
    model: str | None = None
    tier: str | None = None
    strengths: str | None = None
    limits: str | None = None
    auto: str | None = None
    auto_limit: int | None = None
    enabled: bool | None = None
    folders: list[str] | None = None
    max_tasks: int | None = None
    homelab: bool | None = None
    operator: bool | None = None
    fallback: list[str] | None = None
    task_tokens: int | None = None
    task_minutes: int | None = None
    month_tokens: int | None = None
    denied: list[str] | None = None


def _fields(body: AgentIn) -> dict:
    f = {k: v for k, v in body.model_dump(exclude={"id"}).items() if v is not None}
    f["folders"] = [os.path.expanduser(x.strip()) for x in f.get("folders", []) if x.strip()]
    for x in f["folders"]:
        if not os.path.isabs(x) or not inside_workspace(x):
            raise HTTPException(400, f"{x} isn't a folder inside a workspace.")
    if body.folders is None:
        del f["folders"]
    return f


# What an agent may do; names, colours and budgets aren't recorded.
ACCESS = ("enabled", "homelab", "operator", "folders", "denied", "auto", "auto_limit", "adapter", "server", "model", "tier",
          "fallback")


def _record_access(what: str, agent_id: str, old: dict, new: dict) -> None:
    if lines := memory.changes(old, new, ACCESS, f"agent:{agent_id}"):
        memory.decide(db(), f"You {what} agent {agent_id}.\n" + "\n".join(lines.values()), lines)


@router.get("/agents")
async def list_agents():
    pct = claude_pct()
    return {"agents": [_agent_view(a, pct) for a in await _run(db().agents)], "claude_pct": pct,
            "colors": pmdb.COLORS, "adapters": [a.info() for a in adapters.adapters().values()],
            "sandbox": {"on": sandbox.enabled(), "problem": await asyncio.to_thread(sandbox.problem)},
            "connect": connect_command()}


@router.get("/tools")
async def list_tools():
    """Read-only: Team > Tools."""
    return await _run(tool_access.overview, db())


@router.post("/agents")
async def add_agent(body: AgentIn):
    def add() -> dict:
        a = db().add_agent(body.id, _fields(body), owner=True)   # owner: the sign-in guard in app.py
        _record_access("added", a["id"], {}, a)
        return a
    a = await _run(add)
    return _agent_view(a, claude_pct())


@router.patch("/agents/{agent_id}")
async def update_agent(agent_id: str, body: AgentIn):
    def update() -> dict:
        old = db().agent(agent_id)
        fields = _fields(body)
        if old and old["is_pm"] and any(k in fields and fields[k] != old[k] for k in pmdb.BACKER):
            with runner().lock:
                moved = fields.get("adapter", old["adapter"]) != old["adapter"]   # the model then belongs to the other platform
                backer.pick(db(), fields.pop("adapter", old["adapter"]),
                            *(fields.pop(k, "" if moved else old[k]) for k in ("model", "server")))
        a = db().update_agent(agent_id, fields, owner=True)
        _record_access("changed", agent_id, old, a)
        return a
    try:
        a = await _run(update)
    except tmux.TmuxError as e:
        raise HTTPException(400, str(e))
    if body.enabled is False or body.operator is False:
        await _run(runner().close_operators, agent_id)
    return _agent_view(a, claude_pct())


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str):
    def delete() -> None:
        old = db().agent(agent_id)
        if connections.of(db(), agent_id):
            runner().close_connected(agent_id)
        db().delete_agent(agent_id)
        _record_access("removed", agent_id, old, {})
    await _run(delete)
    return {"ok": True}


# ---------- an agent's own connections: only here, behind the owner's web sign-in ----------

class ConnectionIn(BaseModel):
    name: str | None = None
    host: str | None = None
    port: int | None = None
    user: str | None = None
    ssh: bool = False                # only when adding: have Sidus make a key
    token: object = None             # any type: a refused one would come back in FastAPI's own error message
    token_env: str | None = None


class HostKeyIn(BaseModel):
    fingerprint: str


def _connection_fields(body: ConnectionIn) -> dict:
    return {k: v for k, v in body.model_dump(exclude={"ssh", "token"}).items() if v is not None}


def _connections(agent_id: str) -> dict:
    a, d = _agent_or_404(agent_id), db()
    rows = connections.of(d, agent_id)
    return {"connections": [connections.view(d, c) for c in rows], "refused": connections.cannot_have(a),
            "problem": connections.problem(d, a, runner().list_sessions)}


def _change_connection(agent_id: str, what: str, change) -> dict:
    """Make a change while no tab holds the old connections, and record it without key or token."""
    _agent_or_404(agent_id)
    r, d = runner(), db()
    with r.lock:
        r.close_connected(agent_id)
        c = change(d)
    where = f"{c['user'] + '@' if c['user'] else ''}{c['host']}:{c['port']}"
    with d.lock:
        event = d.log("approval", f"You {what} connection {c['name']} ({where}) of {agent_id}", agent=agent_id)
        memory.decide(d, f"You {what} connection {c['name']} ({where}) of agent {agent_id}.", [f"agent:{agent_id}.connections"], events=[event])
    return _connections(agent_id)


@router.get("/agents/{agent_id}/connections")
async def list_connections(agent_id: str):
    return await _run(_connections, agent_id)


@router.post("/agents/{agent_id}/connections")
async def add_connection(agent_id: str, body: ConnectionIn):
    return await _run(_change_connection, agent_id, "added", lambda d: connections.add(
        d, agent_id, _connection_fields(body), ssh=body.ssh, token=body.token))


@router.patch("/agents/{agent_id}/connections/{connection_id}")
async def change_connection(agent_id: str, connection_id: int, body: ConnectionIn):
    return await _run(_change_connection, agent_id, "changed", lambda d: connections.change(
        d, agent_id, connection_id, _connection_fields(body), token=body.token))


@router.delete("/agents/{agent_id}/connections/{connection_id}")
async def delete_connection(agent_id: str, connection_id: int):
    return await _run(_change_connection, agent_id, "deleted", lambda d: connections.remove(d, agent_id, connection_id))


@router.post("/agents/{agent_id}/connections/{connection_id}/scan")
async def scan_connection(agent_id: str, connection_id: int):
    def scan() -> dict:
        connections.scan(db(), agent_id, connection_id)
        return _connections(agent_id)
    return await _run(scan)


@router.post("/agents/{agent_id}/connections/{connection_id}/host-key")
async def confirm_host_key(agent_id: str, connection_id: int, body: HostKeyIn):
    return await _run(_change_connection, agent_id, "confirmed the host key of", lambda d: connections.confirm(
        d, agent_id, connection_id, body.fingerprint))


def _agent_or_404(agent_id: str) -> dict:
    a = db().agent(agent_id)
    if not a:
        raise KeyError(agent_id)
    return a


def _soul_touched(a: dict) -> None:
    """The owner changed the soul file: a template undo keeps the worker, also if the text is changed back."""
    with db().tx():
        db().touch_agent(a, {"soul": True})


class SoulIn(BaseModel):
    text: str


@router.get("/agents/{agent_id}/soul")
async def get_soul(agent_id: str):
    a = await _run(_agent_or_404, agent_id)
    return await _run(souls.read, agents_dir(), a)


@router.put("/agents/{agent_id}/soul")
async def put_soul(agent_id: str, body: SoulIn):
    a = await _run(_agent_or_404, agent_id)
    soul = await _run(souls.write, agents_dir(), a, body.text)
    await _run(_soul_touched, a)
    return soul


@router.delete("/agents/{agent_id}/soul")
async def reset_soul(agent_id: str):
    a = await _run(_agent_or_404, agent_id)
    soul = await _run(souls.reset, agents_dir(), a)
    await _run(_soul_touched, a)
    return soul


# ---------- tasks ----------

class TaskIn(BaseModel):
    title: str
    brief: str
    agent: str
    cwd: str
    after: list[int] = []
    kind: str = "code"
    criteria: list[str] = []
    minutes: float | None = None
    token_budget: int | None = None
    difficulty: str = "normal"
    private: bool | None = None
    homelab: bool = False
    operator: bool = False
    review: bool = False


def create_task(title: str, brief: str, agent: str, cwd: str, after: list[int], **more) -> dict:
    cwd = os.path.realpath(os.path.expanduser(cwd or ""))
    if not os.path.isdir(cwd):
        raise ValueError(f"Folder not found: {cwd}")
    if not inside_workspace(cwd):
        raise ValueError("The folder must be inside a workspace.")
    if more.get("kind") == "code" and not more.get("operator"):
        worktrees.need_repo(cwd)
    return db().create_task(title, brief, agent, cwd, after, **more)


PLAN = ("milestone", "priority", "due")


def _merge_refusal(t: dict) -> str:
    """Why merging the task would be refused now; "" if it wouldn't."""
    try:
        return policy.untested(db(), runner()._mergeable(t["id"]))
    except (KeyError, ValueError, OSError) as e:
        return str(e)


def _shown(t: dict) -> dict:
    hidden = ("token",) if automation.planning(db()) else ("token", *PLAN)
    return {k: v for k, v in t.items() if k not in hidden}


def _reviews(t: dict) -> dict:
    """What the Tasks page says about a task's reviews: the ones that count (db.reviews), and for damage also an
    earlier try that answered yes or unsure."""
    counting = db().reviews(t["id"])
    ids = {x["id"] for x in counting}
    damage = [x for x in db().reviews(t["id"], every=True)
              if x["id"] in ids or (x["damage"] or {}).get("answer") in ("yes", "unsure")]
    return {"reviews": [{k: x[k] for k in ("id", "agent", "status", "verdict")} for x in counting],
            "damage_reviews": [{k: x[k] for k in ("agent", "damage")} for x in damage]}


@router.get("/tasks")
async def list_tasks(status: str = "", limit: int = 200):
    def read() -> dict:
        talk = threads.of_tasks(db())
        pick = lambda: db().tasks(status or None, max(1, min(limit, 1000)), "latest")  # noqa: E731
        tasks = pick()
        for t in tasks:
            policy.void_damage(db(), t)
            policy.void_check(db(), t)
        tasks = pick()
        project_of = board.resolver(db(), store.projects())
        return {"tasks": [_shown(t) | _reviews(t) | {"project": project_of(t),"threads": talk.get(t["id"], []),
                                        "merge_refusal": _merge_refusal(t)} for t in tasks], **db().limits()}
    return await _run(read)


@router.post("/tasks")
async def add_task(body: TaskIn):
    return _shown(await _run(lambda: create_task(body.title, body.brief, body.agent, body.cwd, body.after, kind=body.kind,
                                                 criteria=body.criteria, minutes=body.minutes,
                                                 token_budget=body.token_budget, difficulty=body.difficulty,
                                                 private=body.private, homelab=body.homelab, review=body.review, operator=body.operator,
                                                 why="You picked this worker")))


@router.get("/tasks/{task_id}/calls")
async def task_calls(task_id: int):
    t = await _run(db().task, task_id)
    if not t:
        raise HTTPException(404, "No such task")
    a = await _run(db().agent, t["agent"])
    platform = (t["ran_as"] or {}).get("adapter") or (a["adapter"] if a else "claude")
    return {**await _run(toollog.calls, db(), task_id), "recorded": platform == "claude"}


@router.get("/tasks/{task_id}")
async def get_task(task_id: int):
    def read() -> dict | None:
        t = db().task(task_id)
        if t:
            policy.void_damage(db(), t)
            policy.void_check(db(), t)
            t = db().task(task_id)
        return t and _shown(t) | _reviews(t) | {"merge_refusal": _merge_refusal(t),
                                               "project": board.resolver(db(), store.projects())(t)}
    t = await _run(read)
    if not t:
        raise HTTPException(404, "No such task")
    return t


def approve(task_id: int, agent: str = "") -> dict:
    d = db()
    with d.lock:   # undoing a team change can give the task to another worker (teams.py)
        t = d.task(task_id)
        if not t:
            raise KeyError(task_id)
        if t["status"] != "needs_ok":
            raise ValueError("This task isn't waiting for approval.")
        fields: dict = {"approved": time.time(), "status": "queued"}
        if agent and agent != t["agent"]:
            a = d.agent(agent)
            if not a or a["is_pm"] or not a["enabled"]:
                raise ValueError(f"No worker called {agent}.")
            pmdb.check_operator(a, t["operator"])
            pmdb.check_folder(a, t["cwd"])
            if t["homelab"] and not a["homelab"]:
                raise ValueError(f"{a['nick']} has no homelab access, and this task needs it.")
            if routing.full_homelab(agent) or routing.full_homelab(t["agent"]):
                raise ValueError("A task can't move to or from the homelab worker. Cancel it and make a new one.")
            if a["release"] or (d.agent(t["agent"]) or {}).get("release"):
                raise ValueError("A task can't move to or from the release agent. Cancel it and make a new one.")
            if connections.needs(d, d.agent(t["agent"]), t):
                raise ValueError("This task is for a worker with connections of its own. Cancel it and make a new one.")
            fields.update(agent=agent, why="You picked this worker")
        a = d.agent(fields.get("agent", t["agent"]))
        grants = access.grants(a or {}, t)
        if t["kind"] == "code" and not grants["code"]:
            raise ValueError(f"{a['nick']} is not allowed to change project code.")
        if t["homelab"] and not grants["homelab"]:
            raise ValueError(f"{a['nick']} is not allowed homelab access.")
        t = d.set_task(task_id, **fields)
        who = d.agent(t["agent"])
        with d.lock:
            event = d.log("approval", f"You approved #{task_id} for {who['nick'] if who else t['agent']}", task=task_id, agent=t["agent"])
            memory.decide(d, f"You approved task #{task_id} for agent {t['agent']}.", [f"approve:{task_id}"], events=[event], task=t)
        return t


def cancel(task_id: int) -> dict:
    d = db()
    t = d.task(task_id)
    if not t:
        raise KeyError(task_id)
    if t["mode"] == "script":
        raise ValueError("A script run can't be cancelled here. Pause the scheduled task instead.")
    if t["status"] not in pmdb.OPEN:
        raise ValueError("This task has already ended.")
    t = d.set_task(task_id, status="cancelled", finished=time.time())
    d.log("task", f"#{task_id} cancelled", task=task_id, agent=t["agent"])
    return t


class ApproveIn(BaseModel):
    agent: str = ""


@router.post("/tasks/{task_id}/approve")
async def approve_task(task_id: int, body: ApproveIn):
    return _shown(await _run(approve, task_id, body.agent))


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: int):
    return _shown(await _run(cancel, task_id))


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: int):
    return _shown(await _run(runner().retry, task_id))


# ---------- backlog and automation ----------

class BacklogIn(BaseModel):
    text: str
    project_id: int | None = None


def _check_project(project_id: int | None) -> None:
    if project_id is not None and not store.project(project_id):
        raise HTTPException(400, f"Project {project_id} doesn't exist.")


@router.get("/backlog")
async def list_backlog():
    def read() -> list[dict]:
        project_of = board.resolver(db(), store.projects())
        return [_shown(x) | {"project": project_of(x)} for x in db().backlog()]
    return {"backlog": await _run(read)}


@router.post("/backlog")
async def add_backlog(body: BacklogIn):
    _check_project(body.project_id)
    return _shown(await _run(lambda: db().add_backlog(body.text, project_id=body.project_id)))


@router.delete("/backlog/{item_id}")
async def remove_backlog(item_id: int):
    await _run(db().remove_backlog, item_id)
    return {"ok": True}


class AutomationIn(BaseModel):
    daily: bool | None = None
    daily_time: str | None = None
    briefing: bool | None = None
    briefing_time: str | None = None
    alerts: bool | None = None
    ask_depth: int | None = None
    ask_open: int | None = None
    ask_daily: int | None = None
    ask_tokens: int | None = None
    ask_minutes: int | None = None
    ask_wait: int | None = None
    planning: bool | None = None
    templates: bool | None = None
    hooks_in: bool | None = None
    memory: bool | None = None
    memory_read: bool | None = None
    memory_write: bool | None = None


class MemoryStateIn(BaseModel):
    state: str
    why: str = ""


def _memory_page(d, limit: int, before: int | None, where: str, args: tuple) -> tuple[list[dict], bool]:
    """Newest first, older than `before`, filtered before the limit. Also whether there are older ones."""
    records = d.q(f"""SELECT r.*, t.text, i.id AS item, s.state, s.who AS state_who, s.at AS state_at,
                            s.why AS state_why
                     FROM mem_records r LEFT JOIN mem_text t ON t.record=r.id
                     LEFT JOIN mem_items i ON i.id=(SELECT MIN(id) FROM mem_items WHERE record=r.id)
                     LEFT JOIN mem_states s ON s.id=(SELECT MAX(id) FROM mem_states WHERE record=r.id)
                     WHERE (? IS NULL OR r.id < ?) AND {where} ORDER BY r.id DESC LIMIT ?""",
                  (before, before, *args, limit + 1))
    return records[:limit], len(records) > limit


@router.get("/memory")
async def get_memory(limit: int = 100, before: int | None = None, source: str | None = None,
                     timeline_before: int | None = None):
    """Owner's memory records and decision timeline (each paged), sources, state changes and the access log."""
    if not 1 <= limit <= 200:
        raise HTTPException(400, "Limit is 1 to 200.")
    d = db()
    records, more = _memory_page(d, limit, before, "(? IS NULL OR r.source_id=?)", (source, source))
    timeline, timeline_more = _memory_page(d, limit, timeline_before, "r.source_id LIKE 'decision/%'", ())
    sources = d.q("""SELECT source_id, group_concat(DISTINCT channel) AS channel, COUNT(*) AS records
                    FROM mem_records GROUP BY source_id ORDER BY MAX(id) DESC""")
    on = automation.get_settings(d)
    log = d.q("""SELECT s.id, s.record, s.state, s.who, s.at, s.why, r.author, r.source_id
                FROM mem_states s JOIN mem_records r ON r.id=s.record ORDER BY s.id DESC LIMIT 200""")
    reads = d.q("SELECT who, query, at FROM mem_reads ORDER BY id DESC LIMIT 200")
    return {"records": records, "more": more, "timeline": timeline, "timeline_more": timeline_more,
            "sources": sources, "state_log": log, "access_log": reads,
            "memory": on["memory"], "memory_read": on["memory_read"], "memory_write": on["memory_write"]}


@router.get("/memory/search")
async def search_memory(q: str = "", limit: int = 100, source: str | None = None):
    if not q.strip():
        return {"records": []}
    try:
        return {"records": memory.search(db(), memory.OWNER, q, limit, source)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/memory/graph/{item_id}")
async def memory_graph(item_id: int, depth: int = 2, limit: int = 50):
    try:
        return memory.graph(db(), memory.OWNER, item_id, depth, limit)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.patch("/memory/{record}/state")
async def set_memory_state(record: int, body: MemoryStateIn):
    if body.state not in ("confirmed", "withdrawn", "redacted"):
        raise HTTPException(400, "State must be confirmed, withdrawn, or redacted.")
    d = db()

    def change():
        if not memory.get(d, memory.OWNER, record):
            raise KeyError(record)
        memory.set_state(d, record, body.state, who="owner", why=body.why)
        return memory.get(d, memory.OWNER, record)

    try:
        return await asyncio.to_thread(change)   # redacting waits for other database readers
    except (RuntimeError, sqlite3.OperationalError) as e:   # e.g. erased, but the WAL is still busy: try again
        raise HTTPException(503, str(e)) from e
    except KeyError as e:
        raise HTTPException(404, "Memory record not found.") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/automation")
async def get_automation():
    return await _run(automation.get_settings, db())


@router.put("/automation")
async def put_automation(body: AutomationIn):
    return await _run(automation.set_settings, db(), body.model_dump(exclude_none=True))


# ---------- planning: the web sign-in only; the project manager's chat has its own tools in mcp.py ----------

class GoalIn(BaseModel):
    title: str | None = None
    note: str | None = None
    status: str | None = None
    priority: int | None = None
    due: str | None = None
    project_id: int | None = None


class MilestoneIn(BaseModel):
    goal: int | None = None
    title: str | None = None
    note: str | None = None
    starts: str | None = None
    due: str | None = None
    priority: int | None = None
    status: str | None = None
    position: int | None = None


class PlanIn(BaseModel):
    project_id: int | None = None   # backlog items only
    milestone: int | None = None
    priority: int | None = None
    due: str | None = None


class HooksIn(BaseModel):
    on: bool = False
    url: str = ""
    events: list[str] = []
    new_secret: bool = False


@router.get("/hooks-out")
async def get_hooks():
    """Outgoing webhooks. These two routes are for the owner's web sign-in: no MCP tool or token reaches them."""
    return await _run(outbox.view, db())


@router.put("/hooks-out")
async def set_hooks(body: HooksIn, response: Response):
    response.headers["Cache-Control"] = "no-store"
    def save() -> dict:
        before = outbox.view(db())
        out = outbox.configure(db(), **body.model_dump())
        after = outbox.view(db())
        lines = memory.changes(before, after, ("on", "events"), "hooks_out")
        # The URL's path or query may be a token, and the signing secret never goes in.
        if before["url"] != after["url"]:
            host = lambda u: urlsplit(u).hostname or "none"  # noqa: E731
            lines["hooks_out.url"] = f"url (host only): {host(before['url'])} -> {host(after['url'])}"
        if "secret" in out:
            lines["hooks_out.secret"] = "signing secret: a new one was made"
        if lines:
            memory.decide(db(), "You changed outgoing webhooks.\n" + "\n".join(lines.values()), lines)
        return out
    return await _run(save)


async def _plan(fn):
    """Like _run, but there is nothing here while planning is off."""
    def go():
        if not automation.planning(db()):
            raise KeyError("planning")
        return fn()
    return await _run(go)


# ---------- business templates: the web sign-in only. The project manager's own way is mcp.PRESET_TOOLS ----------

async def _templates(fn):
    """Like _run, but there is nothing here while templates are off."""
    def go():
        if not automation.templates(db()):
            raise KeyError("templates")
        return fn()
    return await _run(go)


class BackerIn(BaseModel):
    adapter: str
    model: str = ""
    server: str = ""
    team: bool = False   # at setup: the starter workers too
    same_authority: bool | None = None   # on a platform that only proposes: decide like on Claude


@router.get("/backer")
async def get_backer():
    """What the project manager runs on, and what it could."""
    return await _run(backer.view, db())


@router.post("/backer")
async def post_backer(body: BackerIn):
    def pick() -> dict:
        with runner().lock:   # no tick may open the chat in between
            return backer.pick(db(), body.adapter, body.model, body.server, team=body.team,
                               same_authority=body.same_authority)
    try:
        return await _run(pick)
    except tmux.TmuxError as e:
        raise HTTPException(400, str(e))


class OnboardingIn(BaseModel):
    preset: str = ""
    about: str = ""
    size: str = ""
    tools: str = ""
    first: str = ""


@router.get("/onboarding")
async def get_onboarding():
    """The work step of the setup wizard. Works while templates are off."""
    d = db()
    view = await _run(templates.view, d)
    return {"presets": view["templates"], "worker": view["worker"], "profile": templates.profile(d),
            "applied": [a["template"] for a in view["applications"] if not a["undone"]]}


@router.post("/onboarding")
async def post_onboarding(body: OnboardingIn):
    return await _run(lambda: templates.onboard(db(), agents_dir(), body.preset, body.model_dump()))


@router.get("/templates")
async def list_templates():
    return await _templates(lambda: templates.view(db()))


@router.post("/templates/{template_id}/apply")
async def apply_template(template_id: str):
    return await _templates(lambda: templates.apply(db(), agents_dir(), template_id))


@router.post("/template-applications/{application_id}/undo")
async def undo_template(application_id: int):
    return await _templates(lambda: templates.undo(db(), agents_dir(), application_id))


@router.get("/board")
async def get_board(project: str = ""):
    if project and project != "none" and not (project.isascii() and project.isdigit()):
        raise HTTPException(400, "project is a project id or \"none\".")
    return await _plan(lambda: board.board(db(), store.projects(), project) | {"inbox": hooks.inbox(db())})


class InboxIn(BaseModel):
    backlog: str | None = None   # what the owner wrote for the backlog; without it the delivery is dismissed


@router.post("/inbox/{delivery_id}")
async def close_delivery(delivery_id: int, body: InboxIn):
    """A webhook delivery the owner has read. Incoming webhooks themselves are in integrations.py."""
    return await _run(hooks.close, db(), delivery_id, body.backlog)


@router.get("/goals")
async def list_goals():
    return await _plan(lambda: {"goals": [g | {"milestones": [m | {"unfinished": goals.unfinished(db(), m["id"])}
                                                              for m in goals.milestones(db(), g["id"])]}
                                          for g in goals.goals(db())]})


@router.post("/goals")
async def add_goal(body: GoalIn):
    f = body.model_dump(exclude_unset=True)
    return await _plan(lambda: goals.create_goal(db(), f.pop("title", ""), **f))


@router.patch("/goals/{goal_id}")
async def edit_goal(goal_id: int, body: GoalIn):
    return await _plan(lambda: goals.update_goal(db(), goal_id, **body.model_dump(exclude_unset=True)))


@router.delete("/goals/{goal_id}")
async def delete_goal(goal_id: int):
    await _plan(lambda: goals.delete_goal(db(), goal_id))
    return {"ok": True}


@router.post("/milestones")
async def add_milestone(body: MilestoneIn):
    f = body.model_dump(exclude_unset=True)
    return await _plan(lambda: goals.create_milestone(db(), f.pop("goal", None), f.pop("title", ""), **f))


@router.patch("/milestones/{milestone_id}")
async def edit_milestone(milestone_id: int, body: MilestoneIn):
    return await _plan(lambda: goals.update_milestone(db(), milestone_id, owner=True, **body.model_dump(exclude_unset=True)))


@router.delete("/milestones/{milestone_id}")
async def delete_milestone(milestone_id: int):
    await _plan(lambda: goals.delete_milestone(db(), milestone_id))
    return {"ok": True}


@router.patch("/tasks/{task_id}/plan")
async def plan_task(task_id: int, body: PlanIn):
    return await _plan(lambda: db().set_plan("tasks", task_id, body.model_dump(exclude_unset=True)))


@router.patch("/backlog/{item_id}")
async def plan_backlog(item_id: int, body: PlanIn):
    _check_project(body.project_id)
    return await _plan(lambda: db().set_plan("backlog", item_id, body.model_dump(exclude_unset=True)))


class ReviewIn(BaseModel):
    on: bool = True


@router.post("/tasks/{task_id}/review")
async def review_task(task_id: int, body: ReviewIn):
    return _shown(await _run(runner().ask_review, task_id, body.on))


@router.get("/tasks/{task_id}/diff")
async def task_diff(task_id: int):
    def read() -> dict:
        t = db().task(task_id)
        if not t:
            raise KeyError(task_id)
        if not t["branch"] or t["merge"] in ("merged", "discarded"):
            raise ValueError("This task has no branch to show.")
        return {"diff": worktrees.diff(t)}
    return await _run(read)


@router.post("/tasks/{task_id}/merge")
async def merge_task(task_id: int):
    return _shown(await _run(runner().merge, task_id))


# Owner only: the sign-in guard in app.py covers these, and no MCP tool reaches them.
@router.post("/tasks/{task_id}/test-again")
async def test_again(task_id: int):
    """Only queues the test of the merge result. It never merges."""
    return _shown(await _run(runner().test_again, task_id))


@router.get("/merge-all")
async def merge_all_plan():
    keys = ("id", "title", "files", "tests", "sidus_check", "base_branch", "brings")
    return {"tasks": [{k: t[k] for k in keys} for t in await _run(runner().merge_plan)]}


class MergeAllIn(BaseModel):
    ids: list[int]   # what the owner was shown and confirmed


@router.post("/merge-all")
async def merge_all(body: MergeAllIn):
    return {"results": await _run(runner().merge_all, body.ids)}


@router.post("/tasks/{task_id}/discard")
async def discard_task(task_id: int):
    return _shown(await _run(runner().discard, task_id))


@router.post("/stop-all")
async def stop_all():
    return {"stopped": await _run(runner().stop_all)}


class LimitsIn(BaseModel):
    max_running: int | None = None
    paused: bool | None = None


@router.put("/limits")
async def put_limits(body: LimitsIn):
    old = db().limits()
    if body.max_running is not None:
        if not 1 <= body.max_running <= 20:
            raise HTTPException(400, "Between 1 and 20 tasks can run at the same time.")
        db().set_meta("max_running", body.max_running)
    if body.paused is not None:
        db().set_meta("paused", body.paused)
    new = db().limits()
    if lines := memory.changes(old, new, ("max_running", "paused"), "limits"):
        memory.decide(db(), "You changed task limits.\n" + "\n".join(lines.values()), lines)
    return new


# ---------- hire requests: the web sign-in, or the owner's Telegram button (decisions.py). With pm_hires on, the
# project manager decides through review_hire; no other agent can approve ----------

class HireApproveIn(BaseModel):
    enable_now: bool = False
    edits: dict = {}


class HireDeclineIn(BaseModel):
    reason: str = ""


@router.get("/hires")
async def list_hires():
    return {"hires": await _run(hires.listing, db()),
            "options": hires.options(db())}


def hire(hire_id: int, enable_now: bool = False, edits: dict | None = None) -> dict:
    return hires.approve(db(), hire_id, agents_dir(), enable_now=enable_now, edits=edits,
                         allowed_folder=lambda f: os.path.isdir(f) and inside_workspace(f))


@router.post("/hires/{hire_id}/approve")
async def approve_hire(hire_id: int, body: HireApproveIn):
    return await _run(hire, hire_id, body.enable_now, body.edits)


@router.post("/hires/{hire_id}/decline")
async def decline_hire(hire_id: int, body: HireDeclineIn):
    return await _run(hires.decline, db(), hire_id, body.reason)


# ---------- team changes: undoing one here takes the web sign-in. The project manager's own way is teams.py's tools ----------

@router.get("/team-changes")
async def list_team_changes():
    d = db()
    return {"changes": await _run(teams.history, d), "agents": {a["id"]: a["nick"] for a in await _run(d.agents)},
            "on": (await _run(policy.get_settings, d))["pm_team"]}


@router.post("/team-changes/{change_id}/undo")
async def undo_team_change(change_id: int):
    return await _run(lambda: teams.undo(runner(), change_id, "Undone on the Team > Changes page.", by="owner"))


# ---------- deploy requests: the web sign-in only, so the project manager can ask but not start one ----------

@router.get("/deploy-request")
async def get_deploy_request():
    return {"request": await _run(db().get_meta, deploy_request.KEY)}


@router.post("/deploy-request/{request_id}/approve")
async def approve_deploy(request_id: int):
    return {"deploy": await _run(deploy_request.approve, runner(), request_id)}


@router.post("/deploy-request/{request_id}/dismiss")
async def dismiss_deploy(request_id: int):
    await _run(deploy_request.dismiss, db(), request_id)
    return {"ok": True}


# ---------- conversations: the owner's view ----------

class ReplyIn(BaseModel):
    text: str


class MuteIn(BaseModel):
    muted: bool


def _team() -> dict:
    return {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()}


@router.get("/threads")
async def list_threads():
    return await _run(lambda: {"threads": threads.listing(db()), "agents": _team(), "muted": threads.muted(db())})


@router.get("/threads/{thread_id}")
async def get_thread(thread_id: int):
    def read() -> dict:
        try:
            t = threads.get(db(), thread_id)
        except ValueError:
            raise KeyError(thread_id)
        return {"thread": t, "messages": threads.messages(db(), thread_id), "agents": _team(), "muted": threads.muted(db())}
    return await _run(read)


@router.post("/threads/{thread_id}/reply")
async def reply_thread(thread_id: int, body: ReplyIn):
    await _run(threads.reply, db(), thread_id, body.text)
    return {"ok": True}


@router.post("/threads/{thread_id}/close")
async def close_thread(thread_id: int):
    await _run(threads.close, db(), thread_id)
    return {"ok": True}


@router.put("/mute/{agent_id}")
async def mute_member(agent_id: str, body: MuteIn):
    return {"muted": await _run(threads.mute, db(), agent_id, body.muted)}


# ---------- MCP: workers and managers call in here with a token instead of the web sign-in ----------

def connect_command() -> str:
    """Connects any Claude Code session on this machine as a manager."""
    import shlex
    env = {"SIDUS_URL": pmrunner.sidus_url(), "SIDUS_TOKEN_FILE": str(pmrunner.manager_token_file(settings.data_dir)),
           "PYTHONPATH": pmrunner.SIDUS_ROOT}
    import sys
    return " ".join(["claude mcp add sidus", *(f"-e {shlex.quote(f'{k}={v}')}" for k, v in env.items()), "--",
                     shlex.quote(sys.executable), "-m sidus.pm.mcp manager"])


def _output(t: dict) -> str:
    try:
        text = tmux.capture(t["session"], 30) if t["session"] else ""
    except tmux.TmuxError:
        return ""
    text = connections.hider(db(), t["agent"])(text)
    return "\n".join(l.rstrip() for l in text.strip().splitlines() if l.strip())[-3000:]


def mcp_server(token: str, manager: str) -> Server | None:
    """Who a token belongs to: the project manager's chat, another manager, or a worker while its task is open."""
    if not token:
        return None
    if hmac.compare_digest(token.encode(), pmrunner.pm_token_file(settings.data_dir).read_text().strip().encode()):
        return Server("manager", db(), manager="pm", workspaces=settings.workspaces, output=_output, notify=_notify, pm_chat=True, runner=runner)
    known = pmrunner.manager_token_file(settings.data_dir).read_text().strip()
    if hmac.compare_digest(token.encode(), known.encode()):
        return Server("manager", db(), manager=manager, workspaces=settings.workspaces, output=_output, notify=_notify)
    t = db().task_by_token(token)
    return Server("worker", db(), t["id"], workspaces=settings.workspaces, notify=_notify, runner=runner, token=token) if t else None


@router.post("/mcp")
async def mcp(request: Request):
    kind, _, token = (request.headers.get("authorization") or "").partition(" ")
    srv = await asyncio.to_thread(mcp_server, token.strip(), request.headers.get("x-sidus-manager") or "another session") \
        if kind.lower() == "bearer" else None
    if not srv:
        raise HTTPException(401, "Unknown token")
    try:
        msg = await request.json()
    except ValueError:
        raise HTTPException(400, "Not JSON")
    if not isinstance(msg, dict):
        raise HTTPException(400, "One message at a time")
    out = await asyncio.to_thread(srv.handle, msg)
    return out if out is not None else Response(status_code=204)


# ---------- activity ----------

@router.get("/activity")
async def activity(limit: int = 100, before: int = 0):
    return {"events": await _run(db().events, max(1, min(limit, 500)), before or None)}


@router.get("/tree")
async def tree(before: int = 0):
    """Tasks for the Activity page: who gave them out, who did them, and their reviews."""
    def read() -> dict:
        tasks, more = db().tree(before or None)
        for t in tasks:
            if t["started"] and not t["finished"] and t["tokens"] is None:
                t.update(runner().used(t) or {})
        return {"tasks": [{k: v for k, v in _shown(t).items() if k not in ("brief", "criteria", "files", "tests", "result")}
                          | {"result": (t["result"] or "")[:400]} for t in tasks],
                "more": more, "pm": db().pm(), "agents": {a["id"]: a for a in db().agents()},
                "platforms": {p.id: p.label for p in adapters.adapters().values()}}
    return await _run(read)


def _chat_used(conversation: str, what: str) -> float | None:
    return (_platform(conversation).chat_usage(conversation) or {}).get(what)


def _chat_tokens(conversation: str) -> int | None:
    return _chat_used(conversation, "tokens")


@router.get("/costs")
async def get_costs(days: int = 30):
    since = time.time() - days * 86400 if days > 0 else 0
    def read() -> dict:
        return {**costs.summary(db(), since, _chat_tokens, runner().used, lambda c: _chat_used(c, "cost_usd")), "plans": plans(),
                "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()}}
    return await _run(read)


@router.get("/metrics")
async def get_metrics():
    """For the owner's web sign-in: no MCP tool or token reaches it."""
    return await _run(metrics.summary, db())


@router.get("/forecast")
async def get_forecast():
    """For the owner's web sign-in, like the metrics."""
    return await _run(forecast.summary, db())


# The web sign-in only: no MCP tool decides, and integration tokens have their own route list.
@router.get("/proposals")
async def get_proposals():
    return {"proposals": await _run(proposals.listing, db())}


@router.post("/proposals/{proposal_id}/accept")
async def accept_proposal(proposal_id: int):
    await _run(proposals.accept, db(), proposal_id)
    return {"ok": True}


@router.post("/proposals/{proposal_id}/dismiss")
async def dismiss_proposal(proposal_id: int):
    await _run(proposals.dismiss, db(), proposal_id)
    return {"ok": True}


# ---------- the PM's own tab ----------

def pm_state() -> dict:
    live = next((x for x in tmux.list_sessions() if x["name"] == pmrunner.PM_SESSION), None)
    pm = db().pm()
    return {"agent": pm, "planning": automation.planning(db()), "session": live["name"] if live else None,
            "status": adapters.tab_status(live),
            "needs_ok": len(db().tasks("needs_ok")) + sum(t["merge"] == "proposed" for t in db().tasks())
            + sum(h["status"] == "owner" for h in hires.listing(db())) + bool(db().get_meta(deploy_request.KEY)), "open": len(db().tasks("open"))}


REPORT_RE = re.compile(r'^\[Sidus\] Task #(\d{1,9}) ')
TASK_RE = re.compile(r'"task"\s*:\s*(\d{1,9})(?!\d)')


def _platform(conversation: str) -> adapters.Adapter:
    """What one of the project manager's chats ran on. One that isn't recorded yet runs on what is picked now."""
    c = db().chat(conversation)
    return adapters.get(c["platform"] if c else db().pm()["adapter"])


def _transcript_path(conversation: str) -> Path | None:
    return _platform(conversation).chat_file(conversation) if conversation else None


def has_log(conversation: str) -> bool:
    """Whether it is one of the project manager's chats, with something said in it."""
    return bool(db().chat(conversation)) and _transcript_path(conversation) is not None


def _last_activity(claude_id: str) -> float | None:
    p = _transcript_path(claude_id)
    try:
        return p.stat().st_mtime if p else None
    except OSError:
        return None


def _chat_title(claude_id: str) -> str | None:
    for it in chat_items(claude_id, 5000):
        if it["role"] == "user" and it.get("text", "").strip():
            return " ".join(it["text"].split())[:120]
    return None


DELEGATE_RE = re.compile(r"(^|[^A-Za-z])delegate$")   # each CLI puts the server's name before it in its own way


def chat_items(claude_id: str | None, limit: int = 600, platform: str | None = None) -> list[dict]:
    """The PM's conversation as display items. Handoffs (delegate calls) and Sidus's task reports get their own
    roles so the page can show them as cards."""
    if not claude_id:
        return []
    items = (adapters.get(platform) if platform else _platform(claude_id)).chat_items(claude_id, limit)
    for it in items:
        if it["role"] == "tool" and DELEGATE_RE.search(it.get("name") or ""):
            m = TASK_RE.search(it.get("result") or "")
            if m:
                it["role"], it["task"] = "handoff", int(m.group(1))
        elif it["role"] == "user":
            m = REPORT_RE.match(it.get("text") or "")
            if m:
                it["role"], it["task"] = "report", int(m.group(1))
    return items


def pm_chat() -> dict:
    live = next((x for x in tmux.list_sessions() if x["name"] == pmrunner.PM_SESSION), None)
    status, platform = adapters.tab_status(live), adapters.get(adapters.tab_platform(live) if live else db().pm()["adapter"])
    items = chat_items((live or {}).get("claude_id"), platform=platform.id)
    ids = {it["task"] for it in items if it.get("task")}
    tasks = {t["id"]: {k: t[k] for k in ("id", "title", "agent", "status", "session", "result")}
             for t in (db().task(i) for i in ids) if t}
    question = None
    if manager_box.ended(live):
        status = "exited"
    if status in ("waiting", "exited") or (live and not status):
        try:
            question = tmux.capture(pmrunner.PM_SESSION, 30)
        except tmux.TmuxError:
            pass
    open_asks = asks.pending().get((live or {}).get("claude_id") or "", [])
    if (live or {}).get("screen_status") != "waiting":
        open_asks = [a for a in open_asks if a["kind"] == "question"]
    return {"sandboxed": manager_box.boxed(live), "asks": open_asks, "session": live["name"] if live else None, "status": status, "items": items, "tasks": tasks,
            "claude_id": (live or {}).get("claude_id"), "rotation": bool(db().get_meta("rotation")),
            "previous": next((c for c in db().chats(5) if c["ended"]), None),
            "pm": db().pm(),
            "platform": {"id": platform.id, "label": platform.label, "tested": platform.pm_tested, "note": platform.pm_note,
                         "limited": authority.limited(db())},
            "cwd": settings.workspaces[0],
            "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()},
            "question": question}


def restore_options(item: dict) -> dict | bool | None:
    """How tmux.restore reopens a tab of the PM or a task (see Runner.restore_options)."""
    return runner().restore_options(item)


def resume_options(claude_id: str, fork: bool = False) -> dict | None:
    """new_session arguments to reopen one of the PM's chats from the Sessions list or its chat page, in the same box as
    the PM's tab. None if it isn't one, or its sandbox is off: then it is resumed like any other chat."""
    d = db()
    if not manager_box.wanted(d) or not d.chat(claude_id):
        return None
    if not pmrunner.resumable(d, claude_id):
        raise ValueError(f"This chat ran on {_platform(claude_id).label}, or in another sandbox, so it can't be continued. "
                         "It stays in the chat history.")
    chat = d.open_chat()
    main = not fork and bool(chat and chat["claude_id"] == claude_id) \
        and not any(x["name"] == pmrunner.PM_SESSION for x in tmux.list_sessions(with_live=False))
    return {**pmrunner.pm_session_kwargs(d, agents_dir(), resume=claude_id, main=main), "fork": fork}


def open_pm(prompt: str = "") -> dict:
    """Start the PM's tab if it isn't running, or if its sandbox ended in it."""
    tabs = tmux.list_sessions(with_live=False)
    old = next((x for x in tabs if x["name"] == pmrunner.PM_SESSION), None)
    if manager_box.ended(old):
        tmux.stop(old["name"])
        tabs.remove(old)
        db().set_meta("pm_resume", old["claude_id"])
    if not any(x["name"] == pmrunner.PM_SESSION for x in tabs):
        # Before 0.17.1 a reboot brought the PM's chat back under another name and without its tools. Take it over.
        chat = db().open_chat()
        stray = next((x for x in tabs if chat and x["claude_id"] == chat["claude_id"]), None)
        if stray:
            db().set_meta("pm_resume", stray["claude_id"])   # in case the new tab can't start
            tmux.stop(stray["name"])
        again = stray["claude_id"] if stray else db().get_meta("pm_resume") or ""
        if again and (not stray and _last_activity(again) is None or not pmrunner.resumable(db(), again)):
            again = ""   # nothing was said in it, or it can't go on where the project manager runs now
        kw = pmrunner.pm_session_kwargs(db(), agents_dir(), resume=again)
        if prompt:
            kw["prompt"] = prompt
        project_id = None if again else db().get_meta("next_project")
        if project_id:
            kw["project_id"] = project_id
        tmux.new_session(settings.workspaces[0], **kw)
        db().set_meta("pm_resume", None)
        if not again:
            db().set_meta("next_project", None)
        db().log("chat", f"{db().pm()['nick']}'s chat started")
    return pm_state()


@router.get("/state")
async def state():
    return await _run(pm_state)


def pm_chat_since(rev: str) -> dict:
    """pm_chat(), or only that nothing changed since `rev`, so a poll doesn't send the whole chat again."""
    out = pm_chat()
    new = hashlib.sha256(json.dumps(out, sort_keys=True, default=str).encode()).hexdigest()
    if rev == new:
        return {"unchanged": True, **{k: out[k] for k in ("session", "status", "rotation")}}
    return {**out, "rev": new}


@router.get("/chat")
async def chat(rev: str = ""):
    return await _run(pm_chat_since, rev)


class SendIn(BaseModel):
    text: str = ""
    key: str = ""


def _say(text: str) -> bool:
    from ..chat import deliver
    live = next((x for x in tmux.list_sessions() if x["name"] == pmrunner.PM_SESSION), None)
    if not live:
        raise ValueError("The chat isn't running yet.")
    platform = adapters.get(adapters.tab_platform(live))
    if platform.needs_server and platform.id == db().pm()["adapter"]:   # one that is off would only show in the chat
        platform.pm_check(db().pm(), manager_box.boxed(live))
    if manager_box.ended(live):
        open_pm(text)
        return False
    return deliver(live, text)


@router.post("/send")
async def send(body: SendIn):
    """Type a message into the PM's chat, or press one key (to answer a question or interrupt)."""
    try:
        if body.key:
            await _run(tmux.send_key, pmrunner.PM_SESSION, body.key)
        elif body.text.strip():
            return {"ok": True, "answered": await _run(_say, body.text.strip()[:100_000])}
        else:
            raise HTTPException(400, "Nothing to send")
    except tmux.TmuxError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


def chat_list() -> dict:
    out = []
    for c in db().chats():
        if not c["ended"] and not c["title"]:
            c["title"] = _chat_title(c["conversation_id"])
        out.append(c)
    return {"chats": out}


def past_chat(claude_id: str, platform: str = "claude") -> dict:
    c = db().chat(claude_id, platform)
    if not c:
        raise KeyError(claude_id)
    items = chat_items(claude_id, 5000, platform)
    ids = {it["task"] for it in items if it.get("task")}
    note = None
    if c["note"]:
        note = pmrunner.read_note(c["note"])
    return {"chat": c, "items": items, "note": note, "pm": db().pm(), "cwd": settings.workspaces[0],
            "tasks": {t["id"]: {k: t[k] for k in ("id", "title", "agent", "status", "session", "result")}
                      for t in (db().task(i) for i in ids) if t},
            "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()}}


@router.get("/chats")
async def chats():
    return await _run(chat_list)


@router.get("/chats/{claude_id}")
async def chat_one(claude_id: str, platform: str = "claude"):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", claude_id) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", platform):
        raise HTTPException(404, "Not found")
    return await _run(past_chat, claude_id, platform)


class NewChatIn(BaseModel):
    project_id: int | None = None


@router.post("/new-chat")
async def new_chat(body: NewChatIn | None = None):
    """Ask for a fresh chat: the runner gets a handoff note from the PM, then restarts it (within a few seconds,
    or once the PM finishes what it's doing)."""
    if db().get_meta("rotation"):
        raise HTTPException(409, "A new chat is already being started")
    project_id = body.project_id if body else None
    if project_id is not None and not store.project(project_id):
        raise HTTPException(400, "That project doesn't exist any more")
    db().set_meta("next_project", project_id)
    db().set_meta("rotate_now", True)
    return {"ok": True}


@router.post("/session")
async def start_pm():
    try:
        return await _run(open_pm)
    except tmux.TmuxError as e:
        raise HTTPException(400, str(e))
