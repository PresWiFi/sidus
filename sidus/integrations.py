"""Integration tokens: read-only access for another app, such as a dashboard, or one incoming webhook. See
docs/integrations.md.

`Gate` sits in front of every route and WebSocket. A request that carries an integration token gets through only if
its exact method and path are in its scope's ROUTES, so a route added later is closed to tokens until it is listed there.
The /api/v1 answers are built field by field from what a summary needs, never by passing on an internal record:
no prompts, transcripts, briefs, results, commands, paths, tmux names or tokens.
"""
from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from . import __version__, chat, projects as projects_mod, store, tmux
from .agents import api as jobs
from .codex_sessions import codex_index
from .config import settings
from .notify.telegram import scrub
from .pm import api as pm_api, db as pmdb, deploy_request, hires, hooks, threads
from .sessions import index

PREFIX = "sidus_int_"
SCOPE = "read"
READ_ROUTES = frozenset({("GET", "/api/v1/sessions"), ("GET", "/api/v1/attention"), ("GET", "/api/v1/machines"),
                         ("GET", "/api/v1/tasks")})
ROUTES = {SCOPE: READ_ROUTES, "hook": frozenset({("POST", "/api/v1/hook")})}
STATE = "sidus.integration"     # set on the ASGI scope once a token was accepted for this request
MAX_TOKENS = 20
MAX_NAME = 60
USED_EVERY = 60                 # seconds between writes of "last used"
ANSWER_TITLE = "Answer a teammate's question"    # an answer task's own title quotes the question


# ---------- tokens ----------

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()    # 256 random bits: nothing to guess, so no slow hash


def create(name: str, scope: str = SCOPE) -> dict:
    """A new token. The only time its text exists outside the caller's hands is in this return value."""
    name = " ".join((name or "").split())
    if not 0 < len(name) <= MAX_NAME:
        raise ValueError(f"Give the token a name of up to {MAX_NAME} characters")
    if sum(t["scope"] == scope for t in store.integration_tokens()) >= MAX_TOKENS:   # each kind is listed on its own
        raise ValueError(f"There are already {MAX_TOKENS} tokens. Revoke one first.")
    token = PREFIX + secrets.token_urlsafe(32)
    return {**store.add_integration_token(name, scope, _hash(token)), "token": token}


def check(token: str) -> dict | None:
    """The stored record, read from the database every time so revoking works on the next request."""
    row = store.integration_token(_hash(token))
    if row and time.time() - (row["last_used"] or 0) > USED_EVERY:
        store.integration_token_used(row["id"])
    return row


class Gate:
    """ASGI middleware, outermost."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        given = Headers(scope=scope).getlist("authorization") if scope["type"] in ("http", "websocket") else []
        if not any(PREFIX in v for v in given):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 4403, "reason": "Not open to integration tokens"})
        kind, _, token = given[0].partition(" ")
        row = check(token.strip()) if len(given) == 1 and kind.lower() == "bearer" else None
        if not row:
            why = JSONResponse({"detail": "Unknown or revoked integration token"}, 401, {"WWW-Authenticate": "Bearer"})
        elif (scope["method"], scope["path"]) not in ROUTES.get(row["scope"], ()):
            why = JSONResponse({"detail": "Integration tokens can't use this route"}, 403)
        else:
            scope[STATE] = row["id"]
            return await self.app(scope, receive, send)
        await why(scope, receive, send)


# ---------- managing them: the web sign-in only ----------

admin = APIRouter(prefix="/api/integrations")


class TokenIn(BaseModel):
    name: str


@admin.get("")
async def list_tokens():
    """Without those of webhooks, which are listed with their hook."""
    return {"tokens": [t for t in store.integration_tokens() if t["scope"] == SCOPE]}


@admin.post("")
async def create_token(body: TokenIn, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return create(body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))


@admin.delete("/{token_id}")
async def revoke_token(token_id: int):
    if not store.delete_integration_token(token_id):
        raise HTTPException(404, "No such token")
    await asyncio.to_thread(hooks.revoke, pm_api.db(), token_id)
    return {"ok": True}


class HookIn(BaseModel):
    name: str
    action: str
    template: str = ""
    fields: list[dict] = []
    per_day: int = 6


class HookChange(BaseModel):
    on: bool | None = None
    per_day: int | None = None


@admin.get("/hooks")
async def list_hooks():
    return await pm_api._run(hooks.view, pm_api.db())


@admin.post("/hooks")
async def create_hook(body: HookIn, response: Response):
    """An incoming webhook with a token of its own, which is only in this answer."""
    response.headers["Cache-Control"] = "no-store"

    def go() -> dict:
        d = pm_api.db()
        checked = hooks.clean(d, action=body.action, template_name=body.template, fields=body.fields, per_day=body.per_day)
        token = create(body.name, "hook")
        try:
            hook = hooks.add(d, token, checked)
        except Exception:
            store.delete_integration_token(token["id"])
            raise
        return {"id": hook["id"], "name": hook["name"], "token": token["token"]}
    return await pm_api._run(go)


@admin.patch("/hooks/{hook_id}")
async def change_hook(hook_id: int, body: HookChange):
    await pm_api._run(lambda: hooks.update(pm_api.db(), hook_id, on=body.on, per_day=body.per_day))
    return {"ok": True}


# ---------- /api/v1 ----------

router = APIRouter(prefix="/api/v1")
STATES = {"busy": "working", "waiting": "waiting", "trust": "waiting", "idle": "idle", "starting": "starting",
          "exited": "exited", "stopped": "stopped"}


def _clean(text: str | None) -> str | None:
    """Names and titles are free text, so anything that looks like a credential is hidden."""
    return scrub(" ".join(text.split()))[:200] if text else None


def _state(live: dict | None) -> str:
    screen = ""
    if live and not live["claude"]:     # only then can it be Claude Code's "trust this folder" question
        try:
            screen = tmux.capture(live["name"], 0)
        except tmux.TmuxError:
            pass
    return STATES[chat.phase(live, screen)]


def _answer_tasks() -> list[dict]:
    return pm_api.db().q("SELECT id, conversation FROM tasks WHERE thread IS NOT NULL")


def _answers(answer: list[dict], sid: str | None, live: dict | None, title: str | None) -> bool:
    """Whether a session is an answer task's. An earlier attempt is only known by its tab's label, "#<task> ..."."""
    tab, label = (live or {}).get("name"), (title or "").split(" ", 1)[0]
    return any((sid and t["conversation"] == sid) or tab == f"task-{t['id']}" or label == f"#{t['id']}" for t in answer)


def _session(log: dict, live: dict | None, meta: dict, answer: list[dict]) -> dict:
    launch = (live or {}).get("launch") or {}
    # A chat nobody named is titled with its first prompt. That one is left out.
    named = log.get("full_title") or log.get("title") if log.get("named") else None
    sid = log.get("id") or (live or {}).get("claude_id")
    title = meta.get("name") or named or (live or {}).get("label")
    return {"id": sid,
            "title": ANSWER_TITLE if _answers(answer, sid, live, title) else _clean(title),
            "agent": log.get("agent") or (live or {}).get("agent") or launch.get("agent") or "shell",
            "state": _state(live), "folder": _clean(Path(log.get("cwd") or (live or {}).get("cwd") or "").name),
            "started": log.get("started") or (live or {}).get("created"),
            "updated": log.get("updated") or (live or {}).get("activity"),
            "archived": bool(meta.get("archived"))}


def sessions_view(limit: int = 200, tmux_names: bool = False) -> list[dict]:
    """Open sessions first, then the latest closed ones. `tmux_names` is for the web sign-in only."""
    logs = {s["id"]: s for s in index.list() + codex_index.list()}
    meta, live = store.all_meta(), tmux.list_sessions()
    answer = _answer_tasks()
    out = [_session(logs.get(t["claude_id"], {}), t, meta.get(t["claude_id"], {}), answer) for t in live]
    if tmux_names:
        out = [{**s, "tmux": t["name"]} for s, t in zip(out, live)]
    shown = {t["claude_id"] for t in live}
    closed = sorted((s for s in logs.values() if s["id"] not in shown), key=lambda s: -(s["updated"] or 0))
    out.sort(key=lambda s: -(s["updated"] or 0))
    return (out + [_session(s, None, meta.get(s["id"], {}), answer) for s in closed[:max(0, limit - len(out))]])[:limit]


def attention_view(owner: bool = False) -> list[dict]:
    """What waits on the owner, newest first. Says what and where, not the question's text.
    `owner` (the web Inbox, never a token) adds the tmux name of a waiting session, and links one without an id."""
    d = pm_api.db()
    out = []

    answer = {t["id"] for t in _answer_tasks()}

    def add(kind: str, id_, title: str | None, since: float | None, link: str) -> None:
        if kind in ("task_approval", "task_blocked", "merge") and id_ in answer:
            title = ANSWER_TITLE
        out.append({"kind": kind, "id": id_, "title": _clean(title), "since": since, "link": link})

    for s in sessions_view(1000, tmux_names=owner):
        if s["state"] == "waiting":
            name = s.get("tmux")
            link = f"#/s/{s['id']}" if s["id"] else f"#/t/{name}" if name else "#/"
            add("session", s["id"], s["title"], s["updated"], link)
            if name:
                out[-1]["tmux"] = name
    for t in d.tasks("needs_ok", 1000):
        add("task_approval", t["id"], t["title"], t["created"], f"#/tasks/{t['id']}")
    for t in d.tasks("needs_you", 1000):
        if not t["scheduled"]:      # a scheduled run's question is a job event, below
            add("task_blocked", t["id"], t["title"], t["finished"] or t["started"], f"#/tasks/{t['id']}")
    for t in d.tasks(None, 1000):
        if t["merge"] == "proposed":
            add("merge", t["id"], t["title"], t["finished"], f"#/tasks/{t['id']}")
    for h in hires.listing(d):
        if h["status"] == "owner":
            add("hire", h["id"], h["role"], h["reviewed"] or h["created"], "#/tasks")
    for t in threads.listing(d):
        if t["needs_you"]:
            add("question", t["id"], "A question for you", t["updated"], f"#/conversations/{t['id']}")
    if jobs.DB_PATH.exists():
        for e in jobs.needs_view():
            add("job", e["id"], e["agent"], e["ts"], f"#/job/{e['agent']}")
        for r in jobs.failing():
            add("job_failing", r["id"], r["agent"], r["ended"] or r["started"], f"#/job/{r['agent']}")
    return sorted(out, key=lambda i: -(i["since"] or 0))


def inbox_view() -> list[dict]:
    """The web Inbox: attention_view, plus failed tasks nobody has retried and a deploy waiting for a click."""
    d = pm_api.db()
    out = attention_view(owner=True)
    tasks = d.tasks(None, 1000)
    retried = {t["retry_of"] for t in tasks}
    out += [{"kind": "task_failed", "id": t["id"], "title": _clean(t["title"]), "since": t["finished"] or t["started"],
             "link": f"#/tasks/{t['id']}"} for t in tasks
            if t["status"] == "failed" and t["id"] not in retried and not t["scheduled"] and not t["thread"]]
    if d.get_meta(deploy_request.KEY):
        out.append({"kind": "deploy", "id": 0, "title": "A deploy is waiting", "since": None, "link": "#/tasks"})
    dismissed = set(d.get_meta(DISMISSED) or [])
    out = [i for i in out if not (i["kind"] == "task_failed" and i["id"] in dismissed)]
    out += [{"kind": "working", "id": t["id"], "title": ANSWER_TITLE if t["thread"] else _clean(t["title"]),
             "since": t["started"], "link": f"#/tasks/{t['id']}"} for t in tasks
            if t["status"] == "running" and t["mode"] != "script"]
    _describe(d, out, {t["id"]: t for t in tasks})
    return out


DISMISSED = "inbox_dismissed"   # failed tasks the owner took off the Inbox; the tasks themselves stay
PRIORITY = {1: "High", 2: "Normal", 3: "Low"}


def _describe(d, items: list[dict], tasks: dict[int, dict]) -> None:
    """What the web Inbox shows on a row and in its side panel. Never part of /api/v1."""
    team = {a["id"]: a for a in d.agents()}
    projects = store.projects()
    names = {p["id"]: p["name"] for p in projects}
    planned = {r["id"]: r["project_id"] for r in d.q(
        "SELECT m.id, g.project_id FROM milestones m JOIN goals g ON g.id = m.goal")}
    tabs = {t["name"] for t in tmux.list_sessions(with_live=False)}
    asked = {r["thread"]: r for r in d.q("SELECT thread, sender, text FROM thread_messages WHERE recipient='owner' "
                                         "AND kind='question' AND state='pending' ORDER BY id DESC")}
    events = {e["id"]: e for e in jobs.needs_view()} if any(i["kind"] == "job" for i in items) else {}

    def who(agent_id: str) -> dict | None:
        a = team.get(agent_id)
        return a and {"nick": _clean(a["nick"]), "role": _clean(a["role"]), "color": a["color"]}

    for i in items:
        kind = i["kind"]
        if kind in ("task_approval", "task_blocked", "task_failed", "merge", "working") and (t := tasks.get(i["id"])):
            a = team.get(t["agent"]) or {}
            pid = planned.get(t["milestone"]) or (t["project_id"] if t["project_id"] in names else None) or projects_mod.suggest(projects, t["cwd"], None)
            access_text = ("This machine, as root" if t["operator"] else
                           "Project code, on its own branch" if t["kind"] == "code" else "Nothing, it only reads")
            i.update(agent=who(t["agent"]), project=_clean(names.get(pid) or Path(t["cwd"]).name),
                     priority=PRIORITY.get(t["priority"], "Normal"), model=(t["ran_as"] or {}).get("model") or a.get("model"),
                     tier=a.get("tier"), access=access_text + (", and the homelab" if t["homelab"] else ""))
            if kind in ("task_blocked", "task_failed"):
                i["note"] = _clean(" ".join((t["result"] or "").split())[:200])
            if kind == "task_blocked" and t["session"] in tabs:
                i["tab"] = t["session"]
            if kind == "merge":
                i["check"] = (t["sidus_check"] or {}).get("state")
        elif kind == "question" and (q := asked.get(i["id"])):
            i.update(agent=who(q["sender"]), note=_clean(" ".join(q["text"].split())[:200]))
        elif kind == "job" and (e := events.get(i["id"])):
            i.update(note=_clean(" ".join((e["text"] or "").split())[:500]), reply=bool(e["reply"]), job=e["agent"])
        elif kind == "job_failing":
            i["job"] = i["title"]


@admin.post("/attention/failed/{task_id}/dismiss")
async def dismiss_failed(task_id: int):
    def run() -> None:
        d = pm_api.db()
        with d.lock:
            t = d.task(task_id)
            if not t:
                raise KeyError(task_id)
            if t["status"] != "failed":
                raise ValueError("Only a failed task can be dismissed.")
            d.set_meta(DISMISSED, sorted({*(d.get_meta(DISMISSED) or []), task_id}))
    await pm_api._run(run)
    return {"ok": True}


@admin.get("/attention")
async def inbox_attention():
    return {"items": await pm_api._run(inbox_view)}


def machines_view() -> list[dict]:
    """Sidus runs on one machine and manages sessions only there. A list, so more can be added without a v2."""
    live = [_state(t) for t in tmux.list_sessions()]
    return [{"id": "local", "name": settings.hostname, "sidus_version": __version__, "open_sessions": len(live),
             "working": live.count("working"), "waiting": live.count("waiting")}]


TASK_FIELDS = ("id", "agent", "status", "kind", "after", "merge", "verdict", "review_of", "retry_of", "created",
               "started", "finished", "tokens", "cost_usd")


def tasks_view(status: str = "", limit: int = 200) -> list[dict]:
    d = pm_api.db()
    team = {a["id"]: a for a in d.agents()}
    return [{**{k: t[k] for k in TASK_FIELDS}, "title": ANSWER_TITLE if t["thread"] else _clean(t["title"]), "session_id": t["conversation"],
             "agent_name": _clean(team[t["agent"]]["nick"]) if t["agent"] in team else None,
             "agent_role": _clean(team[t["agent"]]["role"]) if t["agent"] in team else None}
            for t in d.tasks(status or None, limit)]


async def _answer(response: Response, key: str, fn, *args) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {key: await asyncio.to_thread(fn, *args)}


@router.get("/sessions")
async def v1_sessions(response: Response, limit: int = 200):
    return await _answer(response, "sessions", sessions_view, max(1, min(limit, 1000)))


@router.get("/attention")
async def v1_attention(response: Response):
    return await _answer(response, "attention", attention_view)


@router.get("/machines")
async def v1_machines(response: Response):
    return await _answer(response, "machines", machines_view)


@router.get("/tasks")
async def v1_tasks(response: Response, status: str = "", limit: int = 200):
    if status and status != "open" and status not in pmdb.STATUSES:
        raise HTTPException(400, f"status is open or one of {', '.join(pmdb.STATUSES)}")
    return await _answer(response, "tasks", tasks_view, status, max(1, min(limit, 1000)))


# ---------- incoming webhooks ----------

_handling = 0     # requests to v1_hook at this moment; only the event loop changes it


async def _body(request: Request) -> bytes | None:
    """The body, or None if it is too long. Counted as it comes in: a Content-Length can be missing or wrong."""
    out = b""
    try:
        async with asyncio.timeout(hooks.READ_SECONDS):
            async for chunk in request.stream():
                out += chunk
                if len(out) > hooks.MAX_BODY:
                    return None
    except TimeoutError:
        raise hooks.Refused(408, f"The body didn't arrive within {hooks.READ_SECONDS} seconds") from None
    except ClientDisconnect:
        raise hooks.Refused(400, "The body was cut off") from None
    return out


@router.post("/hook", status_code=202)
async def v1_hook(request: Request, response: Response):
    """Stores a delivery and answers. What follows from it is up to hooks.tick and the owner."""
    global _handling
    response.headers["Cache-Control"] = "no-store"
    token = request.scope.get(STATE)
    if token is None:   # the owner's cookie got it past the guard; a page in their browser mustn't deliver
        raise HTTPException(403, "This route needs a webhook token")
    if _handling >= hooks.AT_ONCE:
        raise HTTPException(503, "Too many requests at once", {"Retry-After": "5"})
    _handling += 1
    try:
        d = pm_api.db()
        await asyncio.to_thread(hooks.admit, d, token)
        keys = request.headers.getlist("idempotency-key")
        if len(keys) != 1 or not hooks.KEY_RE.fullmatch(keys[0]):
            raise hooks.Refused(400, "Send one Idempotency-Key header of 1 to 200 characters, without spaces")
        delivery, repeated = await asyncio.to_thread(hooks.receive, d, token, keys[0], await _body(request), pm_api._notify)
        return {"delivery": delivery, "repeated": repeated}
    except hooks.Refused as e:
        raise HTTPException(e.status, str(e), {"Retry-After": str(e.retry_after)} if e.retry_after else None)
    finally:
        _handling -= 1
