"""The sidus MCP tools. Workers get finish(); managers (the project manager, or any other session the owner connects)
get workers, delegate, status, collect, cancel and propose_merge.

    python -m sidus.pm.mcp worker | manager

is the stdio side that a CLI starts. It only passes messages on to Sidus, with a token that says who is calling, so
it needs nothing but SIDUS_URL and SIDUS_TOKEN or SIDUS_TOKEN_FILE. `Server` answers them inside Sidus (POST /api/pm/mcp).
Standard library only."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

from . import routing

PROTOCOL = "2025-06-18"
OUTAGE = 120          # seconds to keep trying while Sidus restarts
WAIT_MAX = 50         # longest collect(wait=...), under the tool time limits of the CLIs
FILES_MAX = 100
DIFF_MAX = 60_000

_int = {"type": "integer"}
_str = {"type": "string"}

WORKER_TOOLS = [{
    "name": "finish",
    "description": "Call this once, when the task is complete or you can't go on. Sidus closes the task, commits your "
                   "changes and sends the result to the manager.",
    "inputSchema": {"type": "object", "required": ["summary"], "properties": {
        "summary": {**_str, "description": "What you did or found, and anything left open. Sidus adds the list of "
                                           "changed files itself."},
        "status": {**_str, "enum": ["done", "failed", "blocked"],
                   "description": "done: finished and checked. failed: couldn't do it. blocked: needs an answer "
                                  "from the owner (put the question in summary)."},
        "tests": {"type": "array", "description": "Every check you ran, including ones that failed.",
                  "items": {"type": "object", "required": ["command", "passed"], "properties": {
                      "command": _str, "passed": {"type": "boolean"},
                      "details": {**_str, "description": "e.g. '42 passed', or the error."}}}},
    }},
}]

MANAGER_TOOLS = [
    {"name": "workers", "description": "The workers you can hand tasks to: name, role, platform, model, tier, what "
     "they're good at, limits, which folders they may work in, whether they can reach the homelab, whether a task for "
     "them needs the owner's approval right now, open tasks, and how much of the Claude and ChatGPT limits is used "
     "(percent).", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "delegate", "description": "Hand a task to a worker. It must stand on its own: the worker hasn't seen "
     "this chat. A code task gets its own git branch; nothing reaches the real checkout until the owner approves a "
     "merge. The branch starts from what is committed, so uncommitted changes aren't in it.",
     "inputSchema": {"type": "object", "required": ["title", "goal", "folder", "criteria", "difficulty", "why"], "properties": {
         "title": {**_str, "description": "Short, e.g. 'Add a theme toggle to Settings'."},
         "goal": {**_str, "description": "What to do, files involved, constraints, what you already know."},
         "criteria": {"type": "array", "items": _str, "description": "What has to be true when it's done, each one "
                                                                     "something the worker can check."},
         "folder": {**_str, "description": "Absolute path of the project folder."},
         "kind": {**_str, "enum": ["code", "read"], "description": "code (default): changes files in a git "
                  "repository. read: research, review or commands elsewhere; the folder is read-only."},
         "difficulty": {**_str, "enum": ["easy", "normal", "hard"], "description": "easy: small and exactly specified. "
                        "normal: a clear goal. hard: unclear design, or a mistake would be hard to undo."},
         "risk": {**_str, "description": "For hard: what makes it hard or risky. Opus needs this."},
         "private": {"type": "boolean", "description": "false if a free model's provider may keep what it reads. "
                     "Anything else keeps the task off free models."},
         "homelab": {"type": "boolean", "description": "true if it needs this computer's SSH keys."},
         "review": {"type": "boolean", "description": "Code tasks: have a reviewer and a tester check the result before you "
                    "get it."},
         "worker": {**_str, "description": "Worker id from workers(). Leave it out to get the cheapest one that fits."},
         "role": {**_str, "description": "Preferred role, e.g. 'tester'."},
         "platform": {**_str, "description": "Preferred platform, e.g. 'codex' or 'local'."},
         "why": {**_str, "description": "One line for the log: why hand this off, and why this worker if you name one."},
         "after": {"type": "array", "items": _int, "description": "Task ids that must finish first. A code task "
                   "builds on the branch of the last one in the same repository; a read task sees that branch."},
         "minutes": {"type": "number", "description": "Time budget. Sidus stops the task after it."},
         "tokens": {**_int, "description": "Token budget (new tokens, not cached ones)."}}}},
    {"name": "status", "description": "One task, with the last lines of its tab while it runs; or without an id, "
     "what is open, what ended recently and the limits.",
     "inputSchema": {"type": "object", "properties": {"id": _int}}},
    {"name": "collect", "description": "A task's result: status, summary, branch, changed files, tests, cost. Tasks "
     "from the project manager's chat are also announced there when they end.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {
         "id": _int, "wait": {**_int, "description": f"Wait up to this many seconds for it to end (at most {WAIT_MAX})."},
         "diff": {"type": "boolean", "description": "Include the diff."}}}},
    {"name": "cancel", "description": "Cancel an open task. What it changed so far stays on its branch.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": _int}}},
    {"name": "propose_merge", "description": "Ask the owner to merge a finished task's branch. Check the result first. "
     "Only the owner can merge.", "inputSchema": {"type": "object", "required": ["id", "why"], "properties": {
         "id": _int, "why": {**_str, "description": "What the owner gets, and how it was checked."}}}},
]

MANAGER_INSTRUCTIONS = ("Sidus hands tasks to worker agents on several platforms. Check workers() for who fits and what "
                        "needs approval, then delegate(). Read results with collect(). Merges are the owner's decision: "
                        "use propose_merge().")
WORKER_INSTRUCTIONS = "When your task is complete, or you can't go on, call finish() exactly once."


def view(t: dict, d) -> dict:
    """A task's result as managers see it."""
    a = d.agent(t["agent"])
    files = t["files"]
    out = {"id": t["id"], "title": t["title"], "status": t["status"], "ended": routing.settled(t) or t["status"] == "needs_you",
           "worker": a["nick"] if a else t["agent"], "kind": t["kind"], "folder": t["cwd"], "summary": t["result"],
           "tests": t["tests"], "tokens": t["tokens"], "cost_usd": t["cost_usd"],
           "minutes": round((t["finished"] - t["started"]) / 60, 1) if t["finished"] and t["started"] else None}
    if t["branch"]:
        out.update(branch=t["branch"], would_merge_into=t["base_branch"], merge=t["merge"] or "not proposed",
                   files=[f"{f['status']} {f['path']} +{f['added']} -{f['removed']}" for f in files[:FILES_MAX]],
                   files_changed=len(files))
    elif t["kind"] == "code" and t["collected"]:
        out["files_changed"] = 0
    if t["attempts"]:
        out["earlier_workers"] = [{"worker": (d.agent(x["agent"]) or {}).get("nick", x["agent"]), "stopped_because": x["why"]}
                                  for x in t["attempts"]]
    if t["held"]:
        out["held"] = t["held"]
    if t["review"]:
        out["review"] = [{"task": r["id"], "by": (d.agent(r["agent"]) or {}).get("nick", r["agent"]), "status": r["status"],
                          "verdict": r["verdict"], "summary": r["result"], "tests": r["tests"]} for r in d.reviews(t["id"])] \
            or ("no reviewer could take it" if t["reviewed"] else "starts when the task is done")
    if t["review_of"]:
        out["verdict"] = t["verdict"]
    if t["merge_note"]:
        out["merge_note"] = t["merge_note"]
    return out


class Server:
    """Answers MCP messages for one caller. `output(task)` gives the last lines of a running task's tab."""

    def __init__(self, role: str, d, task_id: int | None = None, *, manager: str = "pm", workspaces=(),
                 output=None, notify=None):
        self.role, self.d, self.task_id, self.manager = role, d, task_id, manager
        self.workspaces = [os.path.realpath(w) for w in workspaces]
        self.output, self.notify = output or (lambda t: ""), notify or (lambda title, body: None)

    @property
    def claude_pct(self) -> float | None:
        return self.d.get_meta("claude_pct")

    def tools(self) -> list[dict]:
        if self.role != "worker":
            return MANAGER_TOOLS
        t = self.d.task(self.task_id or 0)
        if not t or not t["review_of"]:
            return WORKER_TOOLS
        tool = json.loads(json.dumps(WORKER_TOOLS[0]))
        tool["inputSchema"]["properties"]["verdict"] = {
            **_str, "enum": ["approve", "changes"], "description": "approve: can be merged as it is. changes: something has to be "
                                                                  "fixed first; say what in summary."}
        tool["inputSchema"]["required"].append("verdict")
        return [tool]

    def call(self, name: str, a: dict):
        if name not in {t["name"] for t in self.tools()}:
            raise ValueError(f"Unknown tool {name}")
        return getattr(self, "t_" + name)(**a)

    # ---------- worker ----------
    def t_finish(self, summary: str, status: str = "done", tests: list | None = None, verdict: str | None = None):
        t = self.d.task(self.task_id or 0)
        if not t:
            raise ValueError("Sidus has no task for this session.")
        if t["status"] not in ("running", "needs_you"):
            raise ValueError(f"Task #{t['id']} is already {t['status']}.")
        new = {"done": "done", "failed": "failed", "blocked": "needs_you"}.get(status)
        if not new:
            raise ValueError("status must be done, failed or blocked")
        if t["review_of"] and new == "done" and verdict not in ("approve", "changes"):
            raise ValueError("verdict must be approve or changes")
        if len(summary) > 8000:
            raise ValueError(f"The summary is {len(summary):,} characters; the limit is 8,000. Shorten it and call finish again.")
        checks = []
        for x in (tests or [])[:50]:
            if not isinstance(x, dict) or not str(x.get("command") or "").strip() or not isinstance(x.get("passed"), bool):
                raise ValueError("Each test needs a command and passed (true or false).")
            checks.append({"command": str(x["command"])[:500], "passed": x["passed"], "details": str(x.get("details") or "")[:2000]})
        self.d.set_task(t["id"], status=new, result=summary.strip(), tests=checks, reported=None,
                        verdict=verdict if t["review_of"] and new == "done" else None,
                        finished=time.time() if new != "needs_you" else None)
        who = self.d.agent(t["agent"])
        self.d.log("task", f"#{t['id']} {new.replace('_', ' ')} by {who['nick'] if who else t['agent']}",
                   task=t["id"], agent=t["agent"])
        return f"Recorded. Task #{t['id']} is {new.replace('_', ' ')}. Stop now and change nothing more."

    # ---------- manager ----------
    def t_workers(self):
        from . import adapters, db as pmdb
        open_by: dict = {}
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
                        "runs_at_once": a["max_tasks"], "homelab": bool(a["homelab"]),
                        "needs_approval_now": pmdb.needs_approval(a, self.claude_pct, self.d.get_meta("plans")),
                        "only_for_hard_work": routing.premium(a), "falls_back_to": a["fallback"],
                        "unavailable": (routing.unavailable(self.d, a) or (None,))[0],
                        "open_tasks": open_by.get(a["id"], [])})
        return {"workers": out, **self.d.limits(), "claude_5h_pct": self.claude_pct, **(self.d.get_meta("usage") or {})}

    def t_delegate(self, title: str, goal: str, folder: str, criteria: list | None = None, kind: str = "code",
                   worker: str = "", role: str = "", platform: str = "", why: str = "", after: list | None = None,
                   minutes: float | None = None, tokens: int | None = None, difficulty: str = "normal", risk: str = "",
                   private: bool | None = None, homelab: bool = False, review: bool = False):
        cwd = os.path.realpath(os.path.expanduser(folder))
        if not os.path.isdir(cwd):
            raise ValueError(f"Folder not found: {cwd}")
        if self.workspaces and not any(cwd == w or cwd.startswith(w.rstrip("/") + "/") for w in self.workspaces):
            raise ValueError("The folder must be inside a Sidus workspace.")
        if kind == "code":
            from .worktrees import need_repo
            need_repo(cwd)
        if not why.strip():
            raise ValueError("Say why in one line. Every handoff is logged with its reason.")
        if difficulty not in routing.DIFFICULTY:
            raise ValueError("difficulty is easy, normal or hard.")
        if difficulty == "hard" and not risk.strip():
            raise ValueError("Hard work needs risk: what is unclear, or what would be hard to undo.")
        spec = {"cwd": cwd, "difficulty": difficulty, "private": private, "homelab": homelab}
        if worker:
            a = self.d.agent(worker)
            if a and (no := routing.unfit(a, spec)):
                raise ValueError(f"{a['nick']} {no}.")
        else:
            a, how = routing.pick(self.d, spec, role, platform)
            worker, why = a["id"], f"{why.strip()[:300]} ({a['nick']}: {how})"
        t = self.d.create_task(title, goal, worker, cwd, after or [], kind=kind, criteria=criteria, minutes=minutes,
                               token_budget=tokens, manager=self.manager, why=why, difficulty=difficulty, risk=risk,
                               private=private, homelab=homelab, review=review)
        self.d.log("routing", f"#{t['id']}: {t['why']}" + (f" Hard: {t['risk']}" if t["risk"] else ""), task=t["id"], agent=worker)
        paused = " Sidus is paused, so it waits until the owner resumes." if self.d.limits()["paused"] else ""
        return {"task": t["id"], "worker": worker, "why": t["why"],
                "status": "handed off; Sidus starts it (or asks the owner) within a few seconds." + paused}

    def _task(self, id) -> dict:
        t = self.d.task(int(id))
        if not t:
            raise ValueError(f"No task {id}")
        return t

    def t_status(self, id: int | None = None):
        if id is None:
            short = lambda t: {k: t[k] for k in ("id", "title", "agent", "status", "kind", "merge")}  # noqa: E731
            ended = [t for t in self.d.tasks(limit=60) if t["status"] in ("done", "failed", "cancelled")][:10]
            return {"open": [short(t) for t in self.d.tasks("open")], "ended": [short(t) for t in ended], **self.d.limits()}
        t = self._task(id)
        out = {**view(t, self.d), "goal": t["brief"], "criteria": t["criteria"], "after": t["after"],
               "why": t["why"], "difficulty": t["difficulty"]}
        if t["status"] in ("running", "needs_you") and (tail := self.output(t)):
            out["screen"] = tail
        return out

    def t_collect(self, id: int, wait: int = 0, diff: bool = False):   # the stdio side does the waiting
        t = self._task(id)
        out = view(t, self.d)
        if not out["ended"]:
            out["note"] = "It hasn't ended yet."
        if diff and t["branch"] and t["merge"] not in ("merged", "discarded"):
            from . import worktrees
            out["diff"] = worktrees.diff(t, DIFF_MAX)
        return out

    def t_cancel(self, id: int):
        from . import db as pmdb
        t = self._task(id)
        if t["status"] not in pmdb.OPEN:
            raise ValueError(f"Task {id} isn't open.")
        self.d.set_task(t["id"], status="cancelled", finished=time.time())
        self.d.log("task", f"#{t['id']} cancelled by the {'project manager' if self.manager == 'pm' else self.manager}",
                   task=t["id"], agent=t["agent"])
        return f"Task #{t['id']} cancelled."

    def t_propose_merge(self, id: int, why: str):
        t = self._task(id)
        if not t["branch"] or not t["collected"] or t["merge"] in ("merged", "discarded"):
            raise ValueError(f"Task #{t['id']} has no finished branch to merge.")
        if not routing.settled(t):
            raise ValueError(f"The review of task #{t['id']} isn't finished.")
        self.d.set_task(t["id"], merge="proposed", merge_note=why.strip()[:1000])
        self.d.log("approval", f"#{t['id']} {t['title']}: merge proposed", task=t["id"], agent=t["agent"])
        self.notify("A merge needs your OK", f"#{t['id']} {t['title']}")
        return f"The owner has been asked to merge {t['branch']} into {t['base_branch']}. They decide on the Tasks page."

    # ---------- protocol ----------
    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return None  # notification
        try:
            if method == "initialize":
                result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or PROTOCOL,
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "sidus", "version": "2"},
                          "instructions": WORKER_INSTRUCTIONS if self.role == "worker" else MANAGER_INSTRUCTIONS}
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


# ---------- the stdio side ----------

def _token() -> str:
    if os.environ.get("SIDUS_TOKEN"):
        return os.environ["SIDUS_TOKEN"]
    with open(os.environ["SIDUS_TOKEN_FILE"], encoding="utf-8") as f:
        return f.read().strip()


def _post(msg: dict) -> dict | None:
    """Send one message to Sidus. While Sidus restarts, keep trying: a lost finish() would leave the task open."""
    req = urllib.request.Request(os.environ["SIDUS_URL"].rstrip("/") + "/api/pm/mcp", data=json.dumps(msg).encode(),
                                 headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json",
                                          "X-Sidus-Manager": os.environ.get("SIDUS_MANAGER") or "another session"})
    end = time.monotonic() + OUTAGE
    while True:
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise RuntimeError("Sidus doesn't accept this session's token; its task may have ended." if e.code == 401
                               else f"Sidus answered HTTP {e.code}")
        except urllib.error.URLError as e:
            # Only when it never got through: sending a delegate() twice would start two tasks.
            if not isinstance(e.reason, ConnectionRefusedError) or time.monotonic() > end:
                raise RuntimeError(f"Can't reach Sidus: {e.reason}")
            time.sleep(2)


def forward(msg: dict) -> dict | None:
    p = msg.get("params") or {}
    args = p.get("arguments") or {}
    waiting = msg.get("method") == "tools/call" and p.get("name") == "collect" and args.get("wait")
    end = time.monotonic() + min(WAIT_MAX, int(args["wait"])) if waiting else 0
    while True:
        try:
            out = _post(msg)
        except Exception as e:  # noqa: BLE001 - the CLI gets an answer whatever happens
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}} if "id" in msg else None
        if not waiting or time.monotonic() >= end:
            return out
        result = (out or {}).get("result") or {}
        if result.get("isError") or '"ended": true' in (result.get("content") or [{}])[0].get("text", ""):
            return out
        time.sleep(2)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if (argv[:1] or [""])[0] not in ("worker", "manager") or not os.environ.get("SIDUS_URL") \
            or not (os.environ.get("SIDUS_TOKEN") or os.environ.get("SIDUS_TOKEN_FILE")):
        print(__doc__, file=sys.stderr)
        return 2
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue   # notifications need no answer
        out = forward(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
