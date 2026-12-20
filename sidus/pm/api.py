"""/api/pm: agents (names, roles, models, soul files), tasks and the activity log.

Starting tasks and posting results back to the PM is runner.py's job; these routes only record decisions."""
from __future__ import annotations

import asyncio
import hmac
import os
import re
import time
from types import SimpleNamespace
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from ..config import env, settings
from ..files import inside_workspace
from ..store import kv_get
from .. import asks, tmux
from . import adapters
from . import db as pmdb
from . import runner as pmrunner
from . import costs, routing, sandbox, souls, worktrees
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


def runner() -> pmrunner.Runner:
    global _runner
    if _runner is None or _runner.d is not db():
        _runner = pmrunner.Runner(db(), agents_dir(), settings.data_dir, claude_pct=claude_pct, usage=usage, plans=plans, notify=_notify,
                                  pm_cwd=settings.workspaces[0], activity=_last_activity, title=_chat_title)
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
    fallback: list[str] | None = None


def _fields(body: AgentIn) -> dict:
    f = {k: v for k, v in body.model_dump(exclude={"id"}).items() if v is not None}
    f["folders"] = [os.path.expanduser(x.strip()) for x in f.get("folders", []) if x.strip()]
    for x in f["folders"]:
        if not os.path.isabs(x) or not inside_workspace(x):
            raise HTTPException(400, f"{x} isn't a folder inside a workspace.")
    if body.folders is None:
        del f["folders"]
    return f


@router.get("/agents")
async def list_agents():
    pct = claude_pct()
    return {"agents": [_agent_view(a, pct) for a in await _run(db().agents)], "claude_pct": pct,
            "colors": pmdb.COLORS, "adapters": [a.info() for a in adapters.adapters().values()],
            "sandbox": {"on": sandbox.enabled(), "problem": await asyncio.to_thread(sandbox.problem)},
            "connect": connect_command()}


@router.post("/agents")
async def add_agent(body: AgentIn):
    a = await _run(db().add_agent, body.id, _fields(body))
    return _agent_view(a, claude_pct())


@router.patch("/agents/{agent_id}")
async def update_agent(agent_id: str, body: AgentIn):
    a = await _run(db().update_agent, agent_id, _fields(body))
    return _agent_view(a, claude_pct())


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str):
    await _run(db().delete_agent, agent_id)
    return {"ok": True}


def _agent_or_404(agent_id: str) -> dict:
    a = db().agent(agent_id)
    if not a:
        raise KeyError(agent_id)
    return a


class SoulIn(BaseModel):
    text: str


@router.get("/agents/{agent_id}/soul")
async def get_soul(agent_id: str):
    a = await _run(_agent_or_404, agent_id)
    return await _run(souls.read, agents_dir(), a)


@router.put("/agents/{agent_id}/soul")
async def put_soul(agent_id: str, body: SoulIn):
    a = await _run(_agent_or_404, agent_id)
    return await _run(souls.write, agents_dir(), a, body.text)


@router.delete("/agents/{agent_id}/soul")
async def reset_soul(agent_id: str):
    a = await _run(_agent_or_404, agent_id)
    return await _run(souls.reset, agents_dir(), a)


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
    review: bool = False


def create_task(title: str, brief: str, agent: str, cwd: str, after: list[int], **more) -> dict:
    cwd = os.path.realpath(os.path.expanduser(cwd or ""))
    if not os.path.isdir(cwd):
        raise ValueError(f"Folder not found: {cwd}")
    if not inside_workspace(cwd):
        raise ValueError("The folder must be inside a workspace.")
    if more.get("kind") == "code":
        worktrees.need_repo(cwd)
    return db().create_task(title, brief, agent, cwd, after, **more)


def _shown(t: dict) -> dict:
    return {k: v for k, v in t.items() if k != "token"}


@router.get("/tasks")
async def list_tasks(status: str = "", limit: int = 200):
    return {"tasks": [_shown(t) for t in await _run(db().tasks, status or None, max(1, min(limit, 1000)))], **db().limits()}


@router.post("/tasks")
async def add_task(body: TaskIn):
    return _shown(await _run(lambda: create_task(body.title, body.brief, body.agent, body.cwd, body.after, kind=body.kind,
                                                 criteria=body.criteria, minutes=body.minutes,
                                                 token_budget=body.token_budget, difficulty=body.difficulty,
                                                 private=body.private, homelab=body.homelab, review=body.review,
                                                 why="You picked this worker")))


@router.get("/tasks/{task_id}")
async def get_task(task_id: int):
    t = await _run(db().task, task_id)
    if not t:
        raise HTTPException(404, "No such task")
    return _shown(t)


def approve(task_id: int, agent: str = "") -> dict:
    d = db()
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
        pmdb.check_folder(a, t["cwd"])
        if t["homelab"] and not a["homelab"]:
            raise ValueError(f"{a['nick']} has no homelab access, and this task needs it.")
        fields.update(agent=agent, why="You picked this worker")
    t = d.set_task(task_id, **fields)
    who = d.agent(t["agent"])
    d.log("approval", f"You approved #{task_id} for {who['nick'] if who else t['agent']}", task=task_id, agent=t["agent"])
    return t


def cancel(task_id: int) -> dict:
    d = db()
    t = d.task(task_id)
    if not t:
        raise KeyError(task_id)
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
    if body.max_running is not None:
        if not 1 <= body.max_running <= 20:
            raise HTTPException(400, "Between 1 and 20 tasks can run at the same time.")
        db().set_meta("max_running", body.max_running)
    if body.paused is not None:
        db().set_meta("paused", body.paused)
    return db().limits()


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
    return "\n".join(l.rstrip() for l in text.strip().splitlines() if l.strip())[-3000:]


def mcp_server(token: str, manager: str) -> Server | None:
    """Who a token belongs to: the manager token, or a worker's while its task is open."""
    if not token:
        return None
    known = pmrunner.manager_token_file(settings.data_dir).read_text().strip()
    if hmac.compare_digest(token.encode(), known.encode()):
        return Server("manager", db(), manager=manager, workspaces=settings.workspaces, output=_output, notify=_notify)
    t = db().task_by_token(token)
    return Server("worker", db(), t["id"]) if t else None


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


def _chat_tokens(claude_id: str) -> int | None:
    from ..sessions import index
    return (adapters.base.log_usage(index.get(claude_id)) or {}).get("tokens")


@router.get("/costs")
async def get_costs(days: int = 30):
    since = time.time() - days * 86400 if days > 0 else 0
    def read() -> dict:
        return {**costs.summary(db(), since, _chat_tokens, runner().used), "plans": plans(),
                "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()}}
    return await _run(read)


# ---------- the PM's own tab ----------

def pm_state() -> dict:
    live = next((x for x in tmux.list_sessions() if x["name"] == pmrunner.PM_SESSION), None)
    pm = db().pm()
    return {"agent": pm, "session": live["name"] if live else None,
            "status": ((live or {}).get("claude") or {}).get("status") if live else None,
            "needs_ok": len(db().tasks("needs_ok")) + sum(t["merge"] == "proposed" for t in db().tasks()), "open": len(db().tasks("open"))}


REPORT_RE = re.compile(r'^\[Sidus\] Task #(\d+) ')
TASK_RE = re.compile(r'"task"\s*:\s*(\d+)')


def _transcript_path(claude_id: str) -> Path | None:
    root = settings.claude_dir / "projects"
    return next(iter(root.glob(f"*/{claude_id}.jsonl")), None) if claude_id else None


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


def chat_items(claude_id: str | None, limit: int = 600) -> list[dict]:
    """The PM's conversation as display items. Handoffs (delegate calls) and Sidus's task reports get their own
    roles so the page can show them as cards."""
    from ..sessions import transcript
    path = _transcript_path(claude_id or "")
    if not path:
        return []
    items = transcript(SimpleNamespace(path=path), limit)
    for it in items:
        if it["role"] == "tool" and (it.get("name") or "").endswith("__delegate"):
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
    status = ((live or {}).get("claude") or {}).get("status") if live else None
    items = chat_items((live or {}).get("claude_id"))
    ids = {it["task"] for it in items if it.get("task")}
    tasks = {t["id"]: {k: t[k] for k in ("id", "title", "agent", "status", "session", "result")}
             for t in (db().task(i) for i in ids) if t}
    question = None
    if status == "waiting" or (live and not status):
        try:
            question = tmux.capture(pmrunner.PM_SESSION, 30)
        except tmux.TmuxError:
            pass
    open_asks = asks.pending().get((live or {}).get("claude_id") or "", [])
    if (live or {}).get("screen_status") != "waiting":
        open_asks = [a for a in open_asks if a["kind"] == "question"]
    return {"asks": open_asks, "session": live["name"] if live else None, "status": status, "items": items, "tasks": tasks,
            "claude_id": (live or {}).get("claude_id"), "rotation": bool(db().get_meta("rotation")),
            "previous": next((c for c in db().chats(5) if c["ended"]), None),
            "pm": db().pm(),
            "cwd": settings.workspaces[0],
            "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()},
            "question": question}


def restore_options(item: dict) -> dict | bool | None:
    """How tmux.restore reopens a tab of the PM or a task (see Runner.restore_options)."""
    return runner().restore_options(item)


def open_pm() -> dict:
    """Start the PM's tab if it isn't running."""
    tabs = tmux.list_sessions(with_live=False)
    if not any(x["name"] == pmrunner.PM_SESSION for x in tabs):
        # Before 0.17.1 a reboot brought the PM's chat back under another name and without its tools. Take it over.
        chat = db().open_chat()
        stray = next((x for x in tabs if chat and x["claude_id"] == chat["claude_id"]), None)
        if stray:
            tmux.stop(stray["name"])
        tmux.new_session(settings.workspaces[0], **pmrunner.pm_session_kwargs(db(), agents_dir()),
                         **({"resume": chat["claude_id"]} if stray else {}))
        db().log("chat", f"{db().pm()['nick']}'s chat started")
    return pm_state()


@router.get("/state")
async def state():
    return await _run(pm_state)


@router.get("/chat")
async def chat():
    return await _run(pm_chat)


class SendIn(BaseModel):
    text: str = ""
    key: str = ""


def _say(text: str) -> bool:
    from ..chat import deliver
    live = next((x for x in tmux.list_sessions() if x["name"] == pmrunner.PM_SESSION), None)
    if not live:
        raise ValueError("The chat isn't running yet.")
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
            c["title"] = _chat_title(c["claude_id"])
        out.append(c)
    return {"chats": out}


def past_chat(claude_id: str) -> dict:
    c = db().chat(claude_id)
    if not c:
        raise KeyError(claude_id)
    items = chat_items(claude_id, 5000)
    ids = {it["task"] for it in items if it.get("task")}
    note = None
    if c["note"]:
        try:
            note = Path(c["note"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return {"chat": c, "items": items, "note": note, "pm": db().pm(), "cwd": settings.workspaces[0],
            "tasks": {t["id"]: {k: t[k] for k in ("id", "title", "agent", "status", "session", "result")}
                      for t in (db().task(i) for i in ids) if t},
            "agents": {a["id"]: {k: a[k] for k in ("nick", "role", "color")} for a in db().agents()}}


@router.get("/chats")
async def chats():
    return await _run(chat_list)


@router.get("/chats/{claude_id}")
async def chat_one(claude_id: str):
    if not re.fullmatch(r"[0-9a-f-]{8,64}", claude_id):
        raise HTTPException(404, "Not found")
    return await _run(past_chat, claude_id)


@router.post("/new-chat")
async def new_chat():
    """Ask for a fresh chat: the runner gets a handoff note from the PM, then restarts it (within a few seconds,
    or once the PM finishes what it's doing)."""
    if db().get_meta("rotation"):
        raise HTTPException(409, "A new chat is already being started")
    db().set_meta("rotate_now", True)
    return {"ok": True}


@router.post("/session")
async def start_pm():
    try:
        return await _run(open_pm)
    except tmux.TmuxError as e:
        raise HTTPException(400, str(e))
