"""Moves PM tasks along. Called every few seconds from app.py; no model is involved here.

waiting -> needs_ok (Blake approves) or queued -> running (a tab opens) -> done / failed / needs_you (the worker
called finish(), its CLI ended, its tab closed or it ran out of time) -> collected (changes committed to the task's
branch) -> reviewed, if that was asked for (more tasks, made here) -> reported (the result was typed into the PM's chat
while it was idle). A task whose worker can't start or go on moves to the next worker in its fallback list.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from .. import tmux
from ..config import env, settings
from . import adapters
from . import db as pmdb
from . import routing, sandbox, souls, worktrees

PM_SESSION = "pm"
STARTUP_GRACE = 90       # a new tab may not show a live agent yet
IDLE_NUDGE = 60          # a Claude/Codex worker idle this long without finish() gets one reminder
IDLE_GIVE_UP = 300       # ...and is marked blocked this long after the reminder
NUDGE = ("If the task is complete, call the sidus finish tool now with your summary. "
         "If you can't go on, call it with status blocked and say what you need.")
RESUMED = ("[Sidus] The computer restarted while you were on this task. Check what is already done, then carry on. "
           "Call the sidus finish tool when the task is complete.")
RENEWED = ("[Sidus] Your sign-in ran out, so Sidus restarted you. Check what is already done, then carry on. "
           "Call the sidus finish tool when the task is complete.")
SIDUS_ROOT = str(Path(__file__).resolve().parents[2])
QUIET_BEFORE_ROTATE = 30 * 60   # the daily new chat waits until the PM's chat has been quiet this long
USAGE_AFTER, USAGE_UNTIL = 20, 600   # look up what a finished task used in this window, once its log has settled
REPORT_MAX = 1500        # characters of a summary typed into the PM's chat; collect() has all of it
SETTLE_MAX = 60          # collect a finished task once its worker is idle, or after this long
BUDGET_EVERY = 30        # how often to look up what a task with a token budget has used
HANDOFF_TIMEOUT = 10 * 60       # give up waiting for the handoff note after this long and start fresh anyway
NOTE_MAX = 12_000
HANDOFF_PROMPT = ("[Sidus] This chat is ending; Sidus starts a fresh one next. Write a handoff note for your next "
                  "chat to {path} (create the folder if needed): open and blocked tasks with their numbers and state, "
                  "decisions made, what the owner asked you to remember or follow up, and anything unfinished. "
                  "Markdown, under 400 words, facts only. Then reply with one line: Handoff written.")


def rotate_hour() -> int | None:
    """Local hour after which the PM gets a new chat each day (SIDUS_PM_ROTATE_HOUR, default 4; "off" disables)."""
    v = (env("PM_ROTATE_HOUR") or "4").strip().lower()
    if v in ("off", "no", "false", "none", ""):
        return None
    try:
        return max(0, min(23, int(v)))
    except ValueError:
        return 4


def task_timeout() -> float | None:
    """Seconds a task may run before Sidus stops it (SIDUS_TASK_TIMEOUT_MIN, default 240; 0 turns it off)."""
    try:
        minutes = float(env("TASK_TIMEOUT_MIN") or 240)
    except ValueError:
        minutes = 240
    return minutes * 60 if minutes > 0 else None


def day_start(now: float, hour: int) -> float:
    """The most recent local `hour`:00 at or before `now`."""
    t = time.localtime(now)
    start = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, 0, 0, 0, 0, -1))
    if start > now:
        y = time.localtime(now - 86400)
        start = time.mktime((y.tm_year, y.tm_mon, y.tm_mday, hour, 0, 0, 0, 0, -1))
    return start


def handoff_dir(base: Path, pm: dict) -> Path:
    return base / pm["id"] / "handoffs"


def latest_note(base: Path, pm: dict) -> Path | None:
    d = handoff_dir(base, pm)
    notes = sorted(d.glob("*.md")) if d.is_dir() else []
    return notes[-1] if notes else None


def sidus_url() -> str:
    host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(settings.host, settings.host)
    return f"http://{host}:{settings.port}"


def manager_token_file(data_dir: Path) -> Path:
    """The token that lets a session hand out tasks. Made on first use; only its owner can read it."""
    p = data_dir / "manager-token"
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    return p


def _mcp_server(role: str, **env) -> dict:
    return {"command": sys.executable, "args": ["-m", "sidus.pm.mcp", role],
            "env": {"SIDUS_URL": sidus_url(), "PYTHONPATH": SIDUS_ROOT, **env}}


def worker_prompt(t: dict, a: dict, cwd: str) -> str:
    parts = [f"You are {a['nick']} ({a['role'] or 'worker'}), working for Sidus on task #{t['id']}: {t['title']}",
             f"## Goal\n{t['brief']}"]
    if t["criteria"]:
        parts.append("## Done when\n" + "\n".join(f"- {c}" for c in t["criteria"]))
    if t["kind"] == "code":
        where = (f"Work in {cwd}. It is your own copy of {t['cwd']}, on its own git branch. Use paths in your copy, also "
                 "where the goal names files in the original. Files git ignores, such as dependencies and .env, aren't "
                 "in it.\nOnly edit files: git is read-only for you, and Sidus commits your changes when you finish. "
                 "Delete anything temporary first.")
    else:
        where = f"Work in {cwd}. It is read-only: report what you find, don't try to change files. /tmp is yours to use."
        if t["worktree"]:
            where = (f"Work in {cwd}. It is a throwaway copy of {t['cwd']} with the changes of task #{max(t['after'])} in it, "
                     "which aren't merged yet. You can build and run things there, but nothing you change is kept: report "
                     "what you find.")
    parts.append("## Where\n" + where)
    if t["kind"] == "code" and any(x.get("started") for x in t["attempts"]):
        parts.append("Another worker started this and couldn't go on. What it changed is already in the folder, unfinished "
                     "and unchecked. Look at `git status` and `git diff` first, then carry on from there.")
    if t["review_of"]:
        parts.append("Give your verdict in `finish`: approve if it can be merged as it is, changes if something has to be "
                     "fixed first.")
    if t["minutes"]:
        parts.append(f"You have {t['minutes']:g} minutes. Sidus stops the task after that.")
    parts.append("When the task is complete, or you can't go on, call the sidus `finish` tool exactly once, with a short "
                 "summary and every test or check you ran. Nobody is watching, so don't ask questions: if you need an "
                 "answer, finish with status blocked.")
    return "\n\n".join(parts)


def worker_home(data_dir: Path, agent_id: str) -> Path:
    return data_dir / "worker-homes" / agent_id


def make_box(t: dict, a: dict, cwd: str, data_dir: Path) -> sandbox.Box | None:
    """The sandbox for a task: what its worker can see."""
    if not sandbox.enabled():
        return None
    if problem := sandbox.problem():
        raise ValueError(problem)
    box = sandbox.Box(home=worker_home(data_dir, a["id"]), cwd=cwd, state=data_dir / "pm" / "tasks" / f"task-{t['id']}")
    for p in (box.home, box.state):
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
    for f in a["folders"]:
        if os.path.isdir(f):
            box.ro(f)
    if not t["worktree"]:
        box.ro(cwd)
    # A workspace can contain these, e.g. when it is the home folder.
    for p in (data_dir, settings.claude_dir, settings.codex_home, Path.home() / ".ssh", Path.home() / ".config"):
        box.hide(p)
    if t["repo"]:
        box.ro(worktrees.common_dir(t))
    if t["worktree"]:
        box.rw(t["worktree"])   # for a read task it is a copy that gets thrown away
        box.ro(os.path.join(t["worktree"], ".git"))
    if a["homelab"] and t["homelab"] and (Path.home() / ".ssh").is_dir():
        box.ro(Path.home() / ".ssh")
    return box


def job(t: dict, a: dict, d: pmdb.DB, base: Path, data_dir: Path) -> adapters.Job:
    """Everything an adapter needs to start a task. Gives the worker a new token; an earlier one stops working."""
    soul = souls.read(base, a)
    if not soul["custom"]:
        souls.write(base, a, soul["text"])  # some CLIs read it from disk
    cwd = worktrees.folder(t)
    box = make_box(t, a, cwd, data_dir)
    token = secrets.token_urlsafe(32)
    d.set_task(t["id"], token=hashlib.sha256(token.encode()).hexdigest())
    return adapters.Job(task=t, agent=a, prompt=worker_prompt(t, a, cwd), soul=soul["text"], soul_path=soul["path"],
                        mcp=_mcp_server("worker", SIDUS_TOKEN=token), data_dir=data_dir, cwd=cwd, box=box)


def report_text(t: dict, a: dict | None, d: pmdb.DB | None = None) -> str:
    who = f"{a['nick']} ({a['role']})" if a else t["agent"]
    state = {"done": "is done", "failed": "failed", "needs_you": "is blocked and needs an answer"}[t["status"]]
    summary = (t.get("result") or "No summary.").strip().replace("\n", " ")
    if len(summary) > REPORT_MAX:
        summary = summary[:REPORT_MAX] + " [...]"
    facts = ""
    if t["branch"]:
        facts += f" Branch {t['branch']}, {len(t['files'])} file{'s' if len(t['files']) != 1 else ''} changed."
    elif t["kind"] == "code" and t["collected"]:
        facts += " No files changed."
    if t["tests"]:
        bad = [x["command"] for x in t["tests"] if not x["passed"]]
        facts += f" Checks: {len(t['tests']) - len(bad)} of {len(t['tests'])} passed" + (f"; failed: {'; '.join(bad)[:300]}." if bad else ".")
    nick = lambda i: (d.agent(i) or {}).get("nick", i) if d else i  # noqa: E731
    for x in t["attempts"]:
        facts += f" {nick(x['agent'])} couldn't do it: {x['why'].rstrip('.')}."
    for r in d.reviews(t["id"]) if d and t["review"] else []:
        says = {"approve": "approves", "changes": "wants changes"}.get(r["verdict"], "gave no verdict")
        facts += f" {nick(r['agent'])} ({r['title'].split()[0].lower()}, #{r['id']}) {says}"
        facts += "." if r["verdict"] == "approve" else f": {(r['result'] or 'no reason given').strip()[:600]}".replace("\n", " ").rstrip(".") + "."
    return (f"[Sidus] Task #{t['id']} \"{t['title']}\" {state} ({who}).{facts} Summary: {summary} "
            f"Check it with collect({t['id']}) before you tell the owner" + (", then propose_merge." if t["branch"] else "."))


class Runner:
    def __init__(self, d: pmdb.DB, base: Path, data_dir: Path, *, claude_pct=lambda: None, usage=dict, plans=dict, notify=None,
                 new_session=tmux.new_session, list_sessions=tmux.list_sessions, send_text=tmux.send_message,
                 capture=tmux.capture, kill=tmux.stop, pm_cwd: str | None = None,
                 activity=lambda claude_id: None, title=lambda claude_id: None, rotate_at=rotate_hour,
                 timeout=task_timeout):
        self.d, self.base, self.data_dir = d, base, data_dir
        self.kill, self.pm_cwd, self.activity, self.title, self.rotate_at = kill, pm_cwd, activity, title, rotate_at
        self.usage, self.plans, self.timeout = usage, plans, timeout
        self.lock = threading.RLock()      # a tick, or a merge or stop from the web page: one at a time
        self._no_usage: set[int] = set()   # ended long ago and nothing in the logs
        self._budget_seen: dict[int, float] = {}
        self.claude_pct, self.notify = claude_pct, notify or (lambda title, body: None)
        self.new_session, self.list_sessions, self.send_text, self.capture = new_session, list_sessions, send_text, capture

    def tick(self, now: float | None = None) -> None:
        with self.lock:
            self._tick(now or time.time())

    def _tick(self, now: float) -> None:
        d = self.d
        pct = self.claude_pct()
        d.set_meta("claude_pct", pct)
        d.set_meta("usage", self.usage())
        d.set_meta("plans", self.plans())
        live = {s["name"]: s for s in self.list_sessions()}
        self._close_cancelled(live)
        self._collect(live, now)
        self._review(now)
        self._settle_waiting(now)
        self._start_queued(live, now)
        self._watch_running(live, now)
        self._record_usage(now)
        if not self._report(live):    # the PM is busy with a report this tick
            self._rotate(live, now)

    # ---------- the PM's chat: a fresh one each day, with a handoff note ----------
    def _rotate(self, live: dict, now: float) -> None:
        d = self.d
        pm = live.get(PM_SESSION)
        cid = (pm or {}).get("claude_id")
        status = ((pm or {}).get("claude") or {}).get("status")
        if cid:
            d.chat_seen(cid, now)
        r = d.get_meta("rotation")
        if r:  # waiting for the handoff note
            note = Path(r["path"])
            written = note.is_file() and note.stat().st_size > 0   # each note has its own timestamped name
            if not pm or (written and status == "idle") or now - r["since"] > HANDOFF_TIMEOUT:
                self._restart(r, now, written)
            return
        if not pm:
            d.set_meta("rotate_now", None)  # nothing to rotate; opening the chat starts a fresh one anyway
            return
        if status != "idle" or not cid:
            return
        if any(t["status"] in ("done", "failed", "needs_you") and not t["reported"] and t["manager"] == "pm"
               for t in d.tasks()):
            return  # let this chat hear about finished work first
        manual = d.get_meta("rotate_now")
        if not manual:
            hour = self.rotate_at()
            chat = d.chat(cid)
            last = self.activity(cid)
            if hour is None or last is None or chat["started"] >= day_start(now, hour) \
                    or now - last < QUIET_BEFORE_ROTATE:
                return
        stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(now))
        path = handoff_dir(self.base, d.pm()) / f"{stamp}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.activity(cid) is None:  # nothing was said in this chat: no note needed
            self._restart({"claude_id": cid, "path": str(path), "since": now}, now, False)
            return
        self.send_text(PM_SESSION, HANDOFF_PROMPT.format(path=path))
        d.set_meta("rotation", {"claude_id": cid, "path": str(path), "since": now, "manual": bool(manual)})
        d.set_meta("rotate_now", None)
        d.log("chat", f"{d.pm()['nick']} is writing a handoff note before a new chat")

    def _restart(self, r: dict, now: float, written: bool) -> None:
        d = self.d
        pm = d.pm()
        try:
            self.kill(PM_SESSION)
        except tmux.TmuxError:
            pass
        d.end_chat(r["claude_id"], now, r["path"] if written else None, self.title(r["claude_id"]))
        d.set_meta("rotation", None)
        d.set_meta("rotate_now", None)
        if self.pm_cwd:
            try:
                self.new_session(self.pm_cwd, **pm_session_kwargs(d, self.base))
            except tmux.TmuxError as e:
                d.log("chat", f"Couldn't start {pm['nick']}'s new chat: {e}")
                return
        d.log("chat", f"{pm['nick']} started a new chat" + ("" if written else " (no handoff note)"))

    def _settle_waiting(self, now: float) -> None:
        d = self.d
        for t in d.tasks("waiting"):
            deps = [d.task(i) for i in t["after"]]
            broken = [x for x in deps if not x or x["status"] in ("failed", "cancelled")]
            if broken:
                d.set_task(t["id"], status="failed", finished=time.time(),
                           result=f"Not started: task #{broken[0]['id'] if broken[0] else '?'} it depends on didn't finish.")
                continue
            if any(x["status"] != "done" or not x["collected"] or x["id"] != t["review_of"] and not routing.settled(x)
                   for x in deps):
                continue
            a = d.agent(t["agent"])
            # Find out now if its worker can't take it, so the owner is asked about the one who can.
            why, _ = routing.unavailable(d, a, now) or (None, None)
            if not why or not self._move(t, why, now):
                self._ready(t, a)

    def _adapter(self, t: dict) -> adapters.Adapter:
        a = self.d.agent(t["agent"])
        return adapters.get(a["adapter"] if a else "claude")   # a removed worker's tab still has to close

    def _stop(self, t: dict) -> None:
        try:
            self._adapter(t).stop(self, t)
        except tmux.TmuxError as e:
            self.d.log("task", f"#{t['id']}: couldn't close its tab: {e}", task=t["id"], agent=t["agent"])

    def _close_cancelled(self, live: dict) -> None:
        for t in self.d.tasks("cancelled"):
            if t["session"] in live:
                self._stop(t)
                live.pop(t["session"])

    def stop_all(self) -> int:
        """Cancel every open task, close its tab and start nothing until the owner resumes."""
        d = self.d
        d.set_meta("paused", True)
        ids = [t["id"] for t in d.tasks("open", 10_000)]
        for i in ids:
            d.set_task(i, status="cancelled", finished=time.time())
        with self.lock:   # a tick may have just opened another tab
            self._close_cancelled({s["name"]: s for s in self.list_sessions()})
        d.log("task", f"You stopped everything: {len(ids)} task{'s' if len(ids) != 1 else ''} cancelled, new ones wait")
        return len(ids)

    # ---------- results ----------
    def _collect(self, live: dict, now: float) -> None:
        """Commit what ended tasks changed and note which files. A worker gets a moment to stop after finish()."""
        d = self.d
        for t in d.tasks():
            if t["status"] not in ("done", "failed", "cancelled") or t["collected"]:
                continue
            tab = live.get(t["session"])
            if t["worktree"] and tab and self._adapter(t).status(tab) == "busy" and now - (t["finished"] or 0) < SETTLE_MAX:
                continue
            if t["worktree"]:
                self._gather(t, tab)
            d.set_task(t["id"], collected=now, token=None, held=None)

    def _gather(self, t: dict, tab: dict | None) -> None:
        d, a = self.d, self.d.agent(t["agent"])
        try:
            files = []
            if t["kind"] == "code":
                worktrees.commit(t, a["nick"] if a else t["agent"], t["result"] or t["status"])
                files = worktrees.changes(t)["files"]
            if files:
                d.set_task(t["id"], files=files)
                return
            if tab:
                self._stop(t)   # its folder is about to go
            worktrees.remove(t, drop_branch=True)
            d.set_task(t["id"], branch=None, worktree=None)
        except (ValueError, OSError) as e:
            d.set_task(t["id"], merge_note=f"Sidus couldn't collect its changes: {e} They may still be in {t['worktree']}.")
            d.log("task", f"#{t['id']}: couldn't collect its changes", task=t["id"], agent=t["agent"])

    def _mergeable(self, task_id: int) -> dict:
        t = self.d.task(task_id)
        if not t:
            raise KeyError(task_id)
        if not t["branch"] or not t["collected"] or t["merge"] in ("merged", "discarded"):
            raise ValueError("This task has no finished branch.")
        if not routing.settled(t):
            raise ValueError("Its review isn't finished. Wait for it, or cancel the review tasks first.")
        return t

    # ---------- reviews ----------
    def _review(self, now: float) -> None:
        """Have finished code checked before it is reported: one task for the reviewer and one for the tester."""
        d = self.d
        for t in d.tasks():
            if not t["review"] or t["reviewed"] or not t["collected"]:
                continue
            made = d.reviews(t["id"])
            if not made and t["status"] == "done" and t["branch"] and t["merge"] not in ("merged", "discarded"):
                made = self._start_reviews(t, now)
            if any(r["status"] in pmdb.OPEN or not r["collected"] for r in made):
                continue
            d.set_task(t["id"], reviewed=now)
            for r in made:
                d.set_task(r["id"], reported=now)   # the PM hears it with the task itself
            if made:
                good = sum(r["verdict"] == "approve" for r in made)
                d.log("task", f"#{t['id']} reviewed: {good} of {len(made)} approve", task=t["id"], agent=t["agent"])

    def _start_reviews(self, t: dict, now: float) -> list[dict]:
        d, made = self.d, []
        for kind, a in routing.reviewers(d, t, now):
            try:
                made.append(d.create_task(
                    f"{'Review' if kind == 'review' else 'Test'} #{t['id']}: {t['title']}"[:200], routing.review_brief(kind, t),
                    a["id"], t["cwd"], [t["id"]], kind="read", minutes=t["minutes"], manager=t["manager"],
                    why=f"{'Review' if kind == 'review' else 'Test'} asked for with #{t['id']}", difficulty=t["difficulty"],
                    private=None if t["private"] is None else bool(t["private"]), review_of=t["id"]))
            except ValueError as e:
                d.log("task", f"#{t['id']}: couldn't have it checked by {a['nick']}: {e}", task=t["id"], agent=a["id"])
        if not made:
            d.log("task", f"#{t['id']} wasn't reviewed: no reviewer or tester can take it", task=t["id"], agent=t["agent"])
        return made

    def ask_review(self, task_id: int, on: bool) -> dict:
        """The owner's switch on the Tasks page. On a finished task, the review starts right away."""
        with self.lock:
            t = self.d.task(task_id)
            if not t:
                raise KeyError(task_id)
            if t["kind"] != "code" or t["collected"] and (not t["branch"] or t["merge"] in ("merged", "discarded")):
                raise ValueError("There are no changes to review.")
            if t["collected"] and t["review"]:
                raise ValueError("It already has a review.")
            return self.d.set_task(task_id, review=int(on), **({"reported": None} if t["collected"] else {}))

    # ---------- who does it ----------
    def _move(self, t: dict, why: str, now: float) -> bool:
        """Give a task to the next worker in line. Its worker can't start it, or can't go on."""
        d, old = self.d, t["status"]
        a = routing.successor(d, t, now, routing.authors(d, t))
        if not a:
            return False
        attempt = {"agent": t["agent"], "why": why}
        if t["started"]:
            attempt["ran_as"] = t["ran_as"]
            used = self._used(t) or {}
            attempt.update(started=t["started"], ended=now, tokens=used.get("tokens"), cost_usd=used.get("cost_usd"))
            if any(s["name"] == t["session"] for s in self.list_sessions()):
                self._stop(t)
        if not d.move_task(t["id"], old, "queued"):
            return True   # it finished or was cancelled at the last moment
        t = d.set_task(t["id"], agent=a["id"], attempts=[*t["attempts"], attempt], approved=None, held=None, token=None,
                       session=None, conversation=None, started=None, nudged=None, login_until=None, result=None, ran_as={})
        before = d.agent(attempt["agent"])
        d.log("routing", f"#{t['id']} moved from {before['nick'] if before else attempt['agent']} to {a['nick']}: {why}",
              task=t["id"], agent=a["id"])
        self._ready(t, a)
        return True

    def _ready(self, t: dict, a: dict | None) -> None:
        """Everything it waited for is done: start it, or ask the owner."""
        d = self.d
        if a and not t["approved"] and pmdb.needs_approval(a, d.get_meta("claude_pct"), d.get_meta("plans")):
            if d.move_task(t["id"], t["status"], "needs_ok"):
                d.log("approval", f"#{t['id']} {t['title']} needs your OK for {a['nick']}", task=t["id"], agent=a["id"])
                self.notify(f"{a['nick']} needs your OK", f"#{t['id']} {t['title']}")
        elif t["status"] != "queued":
            d.move_task(t["id"], t["status"], "queued")

    def _blocked(self, t: dict, why: str, until: float | None, now: float) -> bool:
        """Its worker can't start it: move it, or keep it until the limit resets. False if neither is possible."""
        if self._move(t, why, now):
            return True
        if not until:
            return False
        if t["held"] != why:
            self.d.set_task(t["id"], held=why)
            if not t["held"]:
                self.d.log("routing", f"#{t['id']} waits: {why}", task=t["id"], agent=t["agent"])
                self.notify("A task is waiting for a limit", f"#{t['id']} {t['title']}: {why}")
        return True

    def _trouble(self, t: dict, why: str, now: float, ended: bool) -> None:
        """The platform stopped serving a running worker."""
        d, a = self.d, self.d.agent(t["agent"])
        if a:
            routing.mark_down(d, a, why, now)
        if self._move(t, why, now):
            return
        if ended or self._adapter(t).exits_when_done:
            if not ended:
                self._stop(t)
            d.set_task(t["id"], status="failed", finished=now, result=f"{why}. No other worker could take over.")
        else:
            d.set_task(t["id"], status="needs_you", result=f"{why}. No other worker can take over. When it works again, open "
                                                           "the tab and tell it to carry on, or cancel the task.")
            self.notify("A task is stuck", f"#{t['id']} {t['title']}: {why}")
        d.log("task", f"#{t['id']} stopped: {why}", task=t["id"], agent=t["agent"])

    def _clear(self, t: dict, drop_branch: bool) -> None:
        if any(s["name"] == t["session"] for s in self.list_sessions()):
            self._stop(t)
        worktrees.remove(t, drop_branch)

    def merge(self, task_id: int) -> dict:
        """The owner approved it: merge the branch into the checkout it came from."""
        with self.lock:
            t = self._mergeable(task_id)
            try:
                commit = worktrees.merge(t)
            except ValueError as e:
                self.d.set_task(task_id, merge_note=str(e))
                raise
            self.d.set_task(task_id, merge="merged", merge_note=f"Merged into {t['base_branch']} as {commit}.")
            self.d.log("approval", f"You merged #{task_id} {t['title']} into {t['base_branch']}", task=task_id, agent=t["agent"])
            try:
                self._clear(t, drop_branch=True)
            except ValueError as e:
                self.d.log("task", f"#{task_id}: merged, but couldn't clean up: {e}", task=task_id, agent=t["agent"])
            return self.d.task(task_id)

    def discard(self, task_id: int) -> dict:
        with self.lock:
            t = self._mergeable(task_id)
            self._clear(t, drop_branch=True)
            self.d.set_task(task_id, merge="discarded", merge_note=None)
            self.d.log("approval", f"You discarded the changes of #{task_id} {t['title']}", task=task_id, agent=t["agent"])
            return self.d.task(task_id)

    def _place(self, t: dict) -> dict:
        """Give a task its worktree: always for code, and for a look at another task's unmerged branch."""
        if t["worktree"] and os.path.isdir(t["worktree"]):
            return t
        repo = worktrees.repo_of(t["cwd"]) if t["kind"] == "code" or t["after"] else None
        earlier = [x for x in (self.d.task(i) for i in sorted(t["after"], reverse=True))
                   if x and repo and x["branch"] and x["repo"] == repo.top and x["merge"] not in ("merged", "discarded")]
        if t["review_of"] and not earlier:
            raise ValueError("The changes it should check are gone.")
        if t["kind"] != "code" and not earlier:
            return t
        made = worktrees.create(t, self.data_dir / "worktrees", earlier[0]["branch"] if earlier else None)
        return self.d.set_task(t["id"], **made)

    def restore_options(self, item: dict) -> dict | bool | None:
        """After a reboot: new_session arguments that bring the PM's or a running task's tab back with its name and
        tools. False leaves a finished task's tab closed; None means the tab isn't one of ours."""
        d, cid = self.d, item["claude_id"]
        chat = d.open_chat()
        if item.get("name") == PM_SESSION or (chat and chat["claude_id"] == cid):
            return {**pm_session_kwargs(d, self.base), "resume": cid}
        t = d.task_for(cid)
        if not t:
            return None
        a = d.agent(t["agent"])
        if t["status"] not in ("running", "needs_you") or not a:
            return False
        try:
            # A blocked one was waiting for an answer, and still is.
            return self._resumed(t, a, cid, RESUMED if t["status"] == "running" else "")
        except (ValueError, OSError):
            return False

    def _resumed(self, t: dict, a: dict, conversation: str, prompt: str) -> dict:
        adapter = adapters.get(a["adapter"])
        j = job(t, a, self.d, self.base, self.data_dir)
        kw = {**adapter.resume(j, conversation, prompt), "cwd": j.cwd}
        self.d.set_task(t["id"], nudged=None, login_until=adapter.login_until() if j.box else None)
        return kw

    def _renew_login(self, t: dict) -> None:
        """The access token a sandboxed worker was started with has run out: start its CLI again with a new one."""
        a = self.d.agent(t["agent"])
        try:
            kw = self._resumed(t, a, t["conversation"], RENEWED)
            self._stop(t)
            self.new_session(kw.pop("cwd"), **kw)
            self.d.log("task", f"#{t['id']} restarted with a new sign-in", task=t["id"], agent=t["agent"])
        except (ValueError, OSError, tmux.TmuxError) as e:
            self.d.set_task(t["id"], status="needs_you", result=f"Its sign-in ran out: {e}")
            self.d.log("task", f"#{t['id']} needs a new sign-in", task=t["id"], agent=t["agent"])

    def _start_queued(self, live: dict, now: float) -> None:
        d = self.d
        # A blocked worker that got its answer is working again.
        busy = Counter(t["agent"] for t in d.tasks("running") + [
            t for t in d.tasks("needs_you") if self._adapter(t).status(live.get(t["session"])) == "busy"])
        limits = d.limits()
        if limits["paused"]:
            return
        for t in sorted(d.tasks("queued"), key=lambda t: t["id"]):
            if busy.total() >= limits["max_running"]:
                return
            a = d.agent(t["agent"])
            if a and busy[a["id"]] >= a["max_tasks"]:
                continue
            try:
                adapter = adapters.get(a["adapter"] if a else "claude")
                why, until = routing.unavailable(d, a, now) or (None, None)
                if not why:
                    if sandbox.enabled() and (p := sandbox.problem()):
                        raise ValueError(p)
                    pmdb.check_folder(a, t["cwd"])   # it may have changed since the task was made
                    try:
                        adapter.check(a)
                    except ValueError as e:
                        why = str(e)
                if why:
                    if self._blocked(t, why, until, now):
                        continue
                    raise ValueError(why)
                t = self._place(t)
                j = job(t, a, d, self.base, self.data_dir)
                started = adapter.start(self, j)
                d.set_task(t["id"], login_until=adapter.login_until() if j.box else None, held=None)
            except (ValueError, OSError, tmux.TmuxError) as e:
                d.set_task(t["id"], status="failed", finished=now, result=f"Couldn't start: {e}")
                d.log("task", f"#{t['id']} couldn't start: {e}", task=t["id"], agent=t["agent"])
                continue
            d.set_task(t["id"], started=now, session=started["name"], conversation=started.get("claude_id"),
                       ran_as={k: a[k] for k in ("adapter", "model", "tier")})
            if not d.move_task(t["id"], "queued", "running"):
                continue   # cancelled while its tab was opening; the next tick closes the tab
            d.log("task", f"#{t['id']} {t['title']} started: {a['nick']}", task=t["id"], agent=a["id"])
            busy[t["agent"]] += 1

    def _watch_running(self, live: dict, now: float) -> None:
        d = self.d
        for t in d.tasks("running"):
            if why := self._over_budget(t, now):
                if t["session"] in live:
                    self._stop(t)
                d.set_task(t["id"], status="failed", finished=now,
                           result=f"Stopped {why} without finishing." + (" What it changed so far is on its branch."
                                                                         if t["kind"] == "code" else ""))
                d.log("task", f"#{t['id']} stopped {why}", task=t["id"], agent=t["agent"])
                continue
            if t["session"] in live:
                tab = live[t["session"]]
                if tab.get("claude_id") and tab["claude_id"] != t["conversation"]:
                    d.set_task(t["id"], conversation=tab["claude_id"])   # Codex's is only known once it runs
                status = self._adapter(t).status(tab)
                age = now - (t["started"] or now)
                renew = status == "idle" and t["login_until"] and now > t["login_until"] and t["conversation"]
                if age > 10 and not renew and (status != "busy" or self._adapter(t).exits_when_done) \
                        and (why := self._says(t, status)):
                    self._trouble(t, why, now, status == "exited")
                elif status in ("starting", "exited") and age > 20:
                    self._ended_or_stuck(t, tab, now)
                elif renew:
                    self._renew_login(t)
                elif status == "idle" and age > IDLE_NUDGE:
                    self._idle(t, now)
                continue
            if now - (t["started"] or now) < STARTUP_GRACE:
                continue
            d.set_task(t["id"], status="failed", finished=now,
                       result="The tab closed before the worker called finish().")
            d.log("task", f"#{t['id']} failed: its tab closed", task=t["id"], agent=t["agent"])

    def _says(self, t: dict, status: str) -> str | None:
        adapter = self._adapter(t)
        try:
            return adapter.trouble(adapter.output(self, t, 40), status)
        except tmux.TmuxError:
            return None

    def _over_budget(self, t: dict, now: float) -> str | None:
        limits = [x for x in (self.timeout(), (t["minutes"] or 0) * 60) if x]
        before = sum(x["ended"] - x["started"] for x in t["attempts"] if x.get("started"))   # the budget is for all of them
        if limits and before + now - (t["started"] or now) > min(limits):
            return f"after {min(limits) / 60:g} minutes"
        if t["token_budget"] and now - self._budget_seen.get(t["id"], 0) >= BUDGET_EVERY:
            self._budget_seen[t["id"]] = now
            used = ((self._used(t) or {}).get("tokens") or 0) + sum(x.get("tokens") or 0 for x in t["attempts"])
            if used > t["token_budget"]:
                return f"at {used:,} of {t['token_budget']:,} tokens"
        return None

    def used(self, t: dict) -> dict | None:
        return self._used(t)

    def _used(self, t: dict) -> dict | None:
        a = self.d.agent(t["agent"])
        if not a:
            return None
        home = str(worker_home(self.data_dir, a["id"])) if sandbox.enabled() else None
        return adapters.get(a["adapter"]).usage({**t, "nick": a["nick"], "home": home})

    def _idle(self, t: dict, now: float) -> None:
        """A Claude Code or Codex worker waiting for input without having called finish()."""
        if not t.get("nudged"):
            self._adapter(t).send(self, t, NUDGE)
            self.d.set_task(t["id"], nudged=now)
        elif now - t["nudged"] > IDLE_GIVE_UP:
            self.d.set_task(t["id"], status="needs_you",
                            result="The worker stopped without calling finish(). Open the tab to see where it got to.")
            self.d.log("task", f"#{t['id']} stopped without finishing", task=t["id"], agent=t["agent"])

    def _ended_or_stuck(self, t: dict, tab: dict, now: float) -> None:
        """No live agent in the tab: stuck on a question before it starts, or the agent exited."""
        adapter = self._adapter(t)
        try:
            screen = adapter.output(self, t, 40)
        except tmux.TmuxError:
            return
        question = adapter.question(screen, t)
        if not question:
            code = tab.get("exit")
            if code is None and now - (t["started"] or now) < STARTUP_GRACE:
                return  # still starting
            last = "\n".join(l.rstrip() for l in screen.strip().splitlines()[-15:])
            # The other CLIs only exit when something went wrong or someone closed them.
            ok = code == 0 and adapter.exits_when_done
            how = "ended" if ok else f"exited{f' with error code {code}' if code else ''}"
            self.d.set_task(t["id"], status="done" if ok else "failed", finished=now,
                            result=f"The worker {how} without calling finish(). Last lines of its tab:\n" + last)
            self.d.log("task", f"#{t['id']} {how} without finish()" + ("; check it" if ok else ""),
                       task=t["id"], agent=t["agent"])
            return
        self.d.set_task(t["id"], status="needs_you", result=question)
        self.d.log("task", f"#{t['id']} is waiting on a question in its tab", task=t["id"], agent=t["agent"])
        self.notify("A task is waiting on you", f"#{t['id']} {t['title']}: a question in its tab")

    def _record_usage(self, now: float) -> None:
        d = self.d
        for t in d.tasks(limit=1000):
            if t["tokens"] is not None or not t["started"] or not t["finished"] or t["id"] in self._no_usage \
                    or now - t["finished"] < USAGE_AFTER:
                continue
            if used := self._used(t):
                d.set_task(t["id"], **used)
            elif now - t["finished"] > USAGE_UNTIL:
                self._no_usage.add(t["id"])

    def _report(self, live: dict) -> bool:
        d = self.d
        pm = live.get(PM_SESSION)
        if not pm or (pm.get("claude") or {}).get("status") != "idle":
            return False  # results wait until the PM's chat is open and not mid-reply
        for t in sorted(d.tasks(), key=lambda t: t["id"]):
            if t["manager"] == "pm" and not t["reported"] and (
                    t["status"] == "needs_you" or t["status"] in ("done", "failed") and routing.settled(t) and not t["review_of"]):
                self.send_text(PM_SESSION, report_text(t, d.agent(t["agent"]), d))
                d.set_task(t["id"], reported=time.time())
                return True  # one per tick, so the PM reads them in order
        return False


ROUTING = """## Choosing who does the work

A handoff has a cost: the worker starts from nothing and you check its result. Size the request before delegating.

1. Do it yourself: questions, lookups, planning, and edits to a file or two you can finish in a few steps.
2. difficulty "easy": small and exactly specified, in one project. Local and free models can do it.
3. "normal": real work with a clear goal (features, bug fixes, scripts, homelab jobs), even when long or across many files.
4. "hard": only when the design itself is unclear, a mistake would be hard to undo (data loss, lockout, security), or a normal worker failed. Say which in risk. Only this gets Opus. Size alone is not a reason.

- Leave worker out and Sidus takes the cheapest one that fits, counting how full the Claude and ChatGPT limits are. Name a role for a specialist (reviewer, tester), or a worker when you have a reason. Always say why.
- Set private to false only if nothing in the goal or the project is private. Without it, free models are left out.
- Set homelab to true only for jobs that need `ssh cc`.
- Set review to true when a mistake would matter: security, data, money, or changes across several files. A reviewer and a tester check the branch first, and you get one report with their verdicts. It costs two more tasks, so leave it off for small changes.
- If a worker's platform is down or at its limit, Sidus gives the task to the next worker in line and the report says so. Don't hand the same task out again. If one is held, it starts when the limit resets.
- If a reviewer wants changes, hand out a fix with after set to the reviewed task.
- kind "code" is for changing files in a git repository: the worker gets its own branch. Everything else is "read", including homelab jobs, which only workers with homelab true can do.
- A worker sees only its own copy of the project, without anything git ignores and without other projects. Put what it needs from elsewhere in the goal.
- criteria say when it's done. Make each one something the worker can check.
- After checking a code task, call propose_merge. The owner merges; never merge a sidus/ branch yourself.
- If only part of a job is hard, give that part to the stronger worker and the rest to a cheaper one. Keep closely linked work in one task; every extra worker has to learn the project again.
- If a worker fails, fix the goal and retry once if the goal was the problem. Otherwise use the next difficulty.
- Never put credentials or personal data in a goal.
- Put what you already know in the goal: exact files, findings, commands, how to check. It saves the worker finding it again.
- Check results in proportion: read the summary and run the one check that matters. Don't redo the work.
- If the owner names a worker, use that one."""


def pm_session_kwargs(d: pmdb.DB, base: Path) -> dict:
    """Arguments for the PM's own tab: Claude Code with the PM tools and its soul file."""
    pm = d.pm()
    prompt = souls.read(base, pm)["text"]
    prompt += "\n\n" + ROUTING
    note = latest_note(base, pm)
    if note:
        text = note.read_text(encoding="utf-8", errors="replace")[:NOTE_MAX]
        prompt += (f"\n\n## Handoff from your previous chat\n\nYou wrote this note ({note}) when your last chat "
                   f"ended. It is where things stand; check task details with your tools before relying on them.\n\n"
                   f"{text}")
    prompt += (f"\n\nEarlier handoff notes are in {handoff_dir(base, pm)}. Sidus starts you a fresh chat each day; "
               "when asked for a handoff note, write it to the path given.")
    return {"label": f"{pm['nick']} ({pm['role']})", "name": PM_SESSION, "agent": "claude", "model": pm["model"],
            "extra_args": ["--mcp-config", json.dumps({"mcpServers": {"sidus": _mcp_server(
                "manager", SIDUS_MANAGER="pm", SIDUS_TOKEN_FILE=str(manager_token_file(Path(d.path).parent)))}}),
                           # Edit(//abs/**) also covers Write: the note gets written even with nobody around
                           "--allowedTools", f"mcp__sidus__* Edit(/{handoff_dir(base, pm)}/**)",
                           "--append-system-prompt", prompt]}
