"""GET /api/studio/state: what the dashboard's office shows, polled every few seconds while it is open.

Kept cheap (SQLite and tmux only: no transcripts, routing or sandbox checks) and built field by field: no task goals,
tokens or commands. Not open to integration tokens: integrations.READ_ROUTES doesn't list it.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Response

from . import chat, tmux
from .notify.telegram import scrub
from .pm import api as pm_api, db as pmdb, runner as pmrunner

router = APIRouter(prefix="/api/studio")
RESULT_MAX = 300
TASK_COLS = "id, title, agent, status, merge, created, started, finished, result, session, conversation"


def _text(text: str | None, limit: int) -> str:
    return scrub(" ".join((text or "").split()))[:limit]


def _status(live: dict) -> str:
    """busy, waiting, idle, starting or exited. A trust-this-folder question counts as waiting."""
    screen = ""
    if not live["claude"]:
        try:
            screen = tmux.capture(live["name"], 0)
        except tmux.TmuxError:
            pass
    status = chat.phase(live, screen)
    return "waiting" if status == "trust" else status


def state() -> dict:
    d = pm_api.db()
    team = [a for a in d.agents() if a["enabled"]]
    marks = ",".join("?" * len(pmdb.OPEN))
    opened = d.q(f"SELECT {TASK_COLS} FROM tasks WHERE COALESCE(mode, '') != 'script' "
                 f"AND (status IN ({marks}) OR merge='proposed') ORDER BY id", pmdb.OPEN)
    last = {t["agent"]: t for t in d.q(
        f"SELECT {TASK_COLS} FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY agent ORDER BY finished DESC) AS n "
        "FROM tasks WHERE status IN ('done', 'failed') AND finished IS NOT NULL AND COALESCE(mode, '') != 'script') "
        "WHERE n=1")}

    live = {s["name"]: s for s in tmux.list_sessions()}
    status = {name: _status(s) for name, s in live.items()
              if s["agent"] not in ("opencode", "gemini") and (s["claude"] or s["agent"] in ("claude", "codex"))}

    def task(t: dict) -> dict:
        tab = t["session"] if t["session"] in live else None
        return {**{k: t[k] for k in ("id", "status", "merge", "created", "started", "finished")},
                "title": _text(t["title"], 200), "result": _text(t["result"], RESULT_MAX), "session": tab,
                "waiting": t["status"] == "running" and status.get(tab) == "waiting"}

    agents = []
    for a in team:
        out = {**{k: a[k] for k in ("id", "nick", "role", "color")}, "is_pm": bool(a["is_pm"]),
               "tasks": [task(t) for t in opened if t["agent"] == a["id"]],
               "last": task(last[a["id"]]) if a["id"] in last else None}
        if a["is_pm"]:
            pm = pmrunner.PM_SESSION
            out["tab"] = {"name": pm, "status": status[pm], "created": live[pm]["created"]} if pm in status else None
        agents.append(out)

    needs = []

    def need(kind: str, id_, title: str, agent: str | None = None) -> None:
        needs.append({"kind": kind, "id": id_, "title": _text(title, 200), "agent": agent})

    for t in opened:
        kind = ("merge" if t["merge"] == "proposed" else t["status"] if t["status"] in ("needs_ok", "needs_you") else None)
        if kind:
            need(kind, t["id"], t["title"], t["agent"])
    for h in d.q("SELECT id, role FROM hire_requests WHERE status='owner'"):
        need("hire", h["id"], h["role"])
    for q in d.q("SELECT DISTINCT thread FROM thread_messages WHERE recipient='owner' AND state='pending'"):
        need("question", q["thread"], "A question for you")
    return {"now": time.time(), "agents": agents, "needs": needs}


@router.get("/state")
async def get_state(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(state)
