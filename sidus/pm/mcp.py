"""MCP server (stdio, standard library only) that agents started by Sidus get.

    python -m sidus.pm.mcp worker   # finish(): a worker reports its result. Needs SIDUS_TASK_ID.
    python -m sidus.pm.mcp pm       # the project manager's tools: workers, delegate, tasks, task, cancel

Both need SIDUS_PM_DB (path to pm.db). Like sidus-run with agents.db, this writes the database directly;
Sidus's runner picks the changes up on its next tick.
"""
from __future__ import annotations

import json
import os
import sys
import time

from . import adapters
from . import db as pmdb

PROTOCOL = "2025-06-18"

WORKER_TOOLS = [{
    "name": "finish",
    "description": "Call this once, when the task is complete or you can't go on. Sidus closes the task and sends "
                   "your summary to the project manager.",
    "inputSchema": {"type": "object", "required": ["summary"], "properties": {
        "summary": {"type": "string", "description": "What you changed, how you checked it, anything left open."},
        "status": {"type": "string", "enum": ["done", "failed", "blocked"],
                   "description": "done: finished and checked. failed: couldn't do it. blocked: needs an answer "
                                  "from the owner (put the question in summary)."},
    }},
}]

PM_TOOLS = [
    {"name": "workers", "description": "The workers you can hand tasks to: name, role, platform, model, tier, what "
     "they're good at, limits, which folders they may work in, whether a task for them needs the owner's approval right now, open tasks, and how much of "
     "the Claude and ChatGPT limits is used (percent).", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "delegate", "description": "Hand a task to a worker. Sidus opens a tab for it and posts the result "
     "into this chat when it finishes. The brief must stand on its own: the worker hasn't seen this chat.",
     "inputSchema": {"type": "object", "required": ["title", "brief", "worker", "why", "cwd"], "properties": {
         "title": {"type": "string", "description": "Short, e.g. 'Add a theme toggle to Settings'."},
         "brief": {"type": "string", "description": "Goal, files involved, constraints, how to check the result."},
         "worker": {"type": "string", "description": "Worker id from workers()."},
         "why": {"type": "string", "description": "One line: why this worker, and for Opus why the engineer "
                                                    "wouldn't do."},
         "cwd": {"type": "string", "description": "Absolute path of the project folder to work in."},
         "after": {"type": "array", "items": {"type": "integer"},
                   "description": "Task ids that must finish first."}}}},
    {"name": "tasks", "description": "Recent tasks with status and result summary.",
     "inputSchema": {"type": "object", "properties": {
         "status": {"type": "string", "description": "open, done, failed, or empty for all."}}}},
    {"name": "task", "description": "One task in full: brief, worker, status, result.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
    {"name": "cancel", "description": "Cancel an open task.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
]

PM_INSTRUCTIONS = ("Sidus project manager tools. Hand work to workers with delegate(); check workers() first for "
                   "who fits and what needs approval. Results arrive in this chat as messages from Sidus.")
WORKER_INSTRUCTIONS = "When your task is complete, or you can't go on, call finish() exactly once."


def _short(t: dict) -> dict:
    return {k: t[k] for k in ("id", "title", "agent", "status", "result", "after", "cwd")}


class Server:
    def __init__(self, role: str, d: pmdb.DB, task_id: int | None = None):
        self.role, self.d, self.task_id = role, d, task_id

    @property
    def claude_pct(self) -> float | None:
        return self.d.get_meta("claude_pct")

    def tools(self) -> list[dict]:
        return WORKER_TOOLS if self.role == "worker" else PM_TOOLS

    def call(self, name: str, a: dict):
        if name not in {t["name"] for t in self.tools()}:
            raise ValueError(f"Unknown tool {name}")
        return getattr(self, "t_" + name)(**a)

    # worker
    def t_finish(self, summary: str, status: str = "done"):
        t = self.d.task(self.task_id or 0)
        if not t:
            raise ValueError("Sidus has no task for this session.")
        if t["status"] not in ("running", "needs_you"):
            raise ValueError(f"Task #{t['id']} is already {t['status']}.")
        new = {"done": "done", "failed": "failed", "blocked": "needs_you"}.get(status)
        if not new:
            raise ValueError("status must be done, failed or blocked")
        self.d.set_task(t["id"], status=new, result=summary.strip()[:8000], reported=None,
                        finished=time.time() if new != "needs_you" else None)
        who = self.d.agent(t["agent"])
        self.d.log("task", f"#{t['id']} {new.replace('_', ' ')} by {who['nick'] if who else t['agent']}",
                   task=t["id"], agent=t["agent"])
        return f"Recorded. Task #{t['id']} is {new.replace('_', ' ')}. You can stop now."

    # pm
    def t_workers(self):
        open_by = {}
        for t in self.d.tasks("open"):
            open_by.setdefault(t["agent"], []).append(t["id"])
        out = []
        for a in self.d.agents():
            if a["is_pm"] or not a["enabled"]:
                continue
            out.append({"id": a["id"], "name": a["nick"], "role": a["role"],
                        "platform": adapters.get(a["adapter"]).label,
                        "model": a["model"] or "(default)", "tier": a["tier"], "good_at": a["strengths"],
                        "limits": a["limits"], "only_in": a["folders"] or "any workspace folder",
                        "runs_at_once": a["max_tasks"], "needs_approval_now": pmdb.needs_approval(a, self.claude_pct),
                        "open_tasks": open_by.get(a["id"], [])})
        return {"workers": out, "claude_5h_pct": self.claude_pct, **(self.d.get_meta("usage") or {})}

    def t_delegate(self, title: str, brief: str, worker: str, cwd: str, after: list | None = None, why: str = ""):
        cwd = os.path.realpath(os.path.expanduser(cwd))
        if not os.path.isdir(cwd):
            raise ValueError(f"Folder not found: {cwd}")
        allowed = [w for w in os.environ.get("SIDUS_PM_WORKSPACES", "").split(os.pathsep) if w]
        if allowed and not any(cwd == os.path.realpath(w) or cwd.startswith(os.path.realpath(w).rstrip("/") + "/")
                               for w in allowed):
            raise ValueError("The folder must be inside a Sidus workspace.")
        t = self.d.create_task(title, brief, worker, cwd, after or [])
        if why.strip():
            self.d.log("routing", f"#{t['id']}: {why.strip()[:300]}", task=t["id"], agent=worker)
        return {"task": t["id"], "status": "handed off; Sidus starts it (or asks the owner) within a few seconds"}

    def t_tasks(self, status: str = ""):
        return {"tasks": [_short(t) for t in self.d.tasks(status or None, 50)]}

    def t_task(self, id: int):
        t = self.d.task(int(id))
        if not t:
            raise ValueError(f"No task {id}")
        return t

    def t_cancel(self, id: int):
        t = self.d.task(int(id))
        if not t or t["status"] not in pmdb.OPEN:
            raise ValueError(f"Task {id} isn't open.")
        self.d.set_task(t["id"], status="cancelled", finished=time.time())
        self.d.log("task", f"#{t['id']} cancelled by the project manager", task=t["id"], agent=t["agent"])
        return f"Task #{t['id']} cancelled."

    # protocol
    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return None  # notification
        try:
            if method == "initialize":
                result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or PROTOCOL,
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "sidus", "version": "1"},
                          "instructions": WORKER_INSTRUCTIONS if self.role == "worker" else PM_INSTRUCTIONS}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools()}
            elif method == "tools/call":
                p = msg.get("params") or {}
                try:
                    out = self.call(p.get("name"), p.get("arguments") or {})
                    text = out if isinstance(out, str) else json.dumps(out, indent=1, default=str)
                    result = {"content": [{"type": "text", "text": text}], "isError": False}
                except (ValueError, TypeError) as e:
                    result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
        except Exception as e:  # keep the server alive
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    role = argv[0] if argv else ""
    if role not in ("worker", "pm") or not os.environ.get("SIDUS_PM_DB"):
        print(__doc__, file=sys.stderr)
        return 2
    srv = Server(role, pmdb.DB(os.environ["SIDUS_PM_DB"]), int(os.environ.get("SIDUS_TASK_ID") or 0) or None)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        out = srv.handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
