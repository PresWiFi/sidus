"""Moves PM tasks along. Called every few seconds from app.py; no model is involved here.

waiting -> needs_ok (Blake approves) or queued -> running (a tab opens) -> done / failed / needs_you (the worker
called finish(), its CLI ended, its tab closed or it ran out of time) -> reported (the result was typed into the PM's chat while it was idle).
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

from .. import tmux
from ..config import env, settings
from . import adapters
from . import db as pmdb
from . import souls

PM_SESSION = "pm"
STARTUP_GRACE = 90       # a new tab may not show a live agent yet
IDLE_NUDGE = 60          # a Claude/Codex worker idle this long without finish() gets one reminder
IDLE_GIVE_UP = 300       # ...and is marked blocked this long after the reminder
NUDGE = ("If the task is complete, call the sidus finish tool now with your summary. "
         "If you can't go on, call it with status blocked and say what you need.")
RESUMED = ("[Sidus] The computer restarted while you were on this task. Check what is already done, then carry on. "
           "Call the sidus finish tool when the task is complete.")
SIDUS_ROOT = str(Path(__file__).resolve().parents[2])
QUIET_BEFORE_ROTATE = 30 * 60   # the daily new chat waits until the PM's chat has been quiet this long
USAGE_AFTER, USAGE_UNTIL = 20, 600   # look up what a finished task used in this window, once its log has settled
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


def _mcp_server(role: str, d: pmdb.DB, task_id: int | None = None) -> dict:
    env = {"SIDUS_PM_DB": d.path, "PYTHONPATH": SIDUS_ROOT,
           "SIDUS_PM_WORKSPACES": os.pathsep.join(settings.workspaces)}
    if task_id:
        env["SIDUS_TASK_ID"] = str(task_id)
    return {"command": sys.executable, "args": ["-m", "sidus.pm.mcp", role], "env": env}


def worker_prompt(t: dict, a: dict) -> str:
    return (f"You are {a['nick']} ({a['role'] or 'worker'}), working for Sidus on task #{t['id']}: {t['title']}\n\n"
            f"{t['brief']}\n\n"
            f"Work in {t['cwd']}. When the task is complete, or you can't go on, call the sidus `finish` tool "
            f"exactly once with a short summary of what you changed and how you checked it.")


def job(t: dict, a: dict, d: pmdb.DB, base: Path, data_dir: Path) -> adapters.Job:
    """Everything an adapter needs to start a task."""
    soul = souls.read(base, a)
    if not soul["custom"]:
        souls.write(base, a, soul["text"])  # some CLIs read it from disk
    return adapters.Job(task=t, agent=a, prompt=worker_prompt(t, a), soul=soul["text"], soul_path=soul["path"],
                        mcp=_mcp_server("worker", d, t["id"]), data_dir=data_dir)


def report_text(t: dict, a: dict | None) -> str:
    who = f"{a['nick']} ({a['role']})" if a else t["agent"]
    state = {"done": "is done", "failed": "failed", "needs_you": "is blocked and needs an answer"}[t["status"]]
    summary = (t.get("result") or "No summary.").strip().replace("\n", " ")
    return (f"[Sidus] Task #{t['id']} \"{t['title']}\" {state} ({who}). Summary: {summary} "
            f"Check the result before you tell the owner.")


class Runner:
    def __init__(self, d: pmdb.DB, base: Path, data_dir: Path, *, claude_pct=lambda: None, usage=dict, notify=None,
                 new_session=tmux.new_session, list_sessions=tmux.list_sessions, send_text=tmux.send_message,
                 capture=tmux.capture, kill=tmux.stop, pm_cwd: str | None = None,
                 activity=lambda claude_id: None, title=lambda claude_id: None, rotate_at=rotate_hour,
                 timeout=task_timeout):
        self.d, self.base, self.data_dir = d, base, data_dir
        self.kill, self.pm_cwd, self.activity, self.title, self.rotate_at = kill, pm_cwd, activity, title, rotate_at
        self.usage, self.timeout = usage, timeout
        self.claude_pct, self.notify = claude_pct, notify or (lambda title, body: None)
        self.new_session, self.list_sessions, self.send_text, self.capture = new_session, list_sessions, send_text, capture

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        d = self.d
        pct = self.claude_pct()
        d.set_meta("claude_pct", pct)
        d.set_meta("usage", self.usage())
        live = {s["name"]: s for s in self.list_sessions()}
        self._close_cancelled(live)
        self._settle_waiting(pct)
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
        if any(t["status"] in ("done", "failed", "needs_you") and not t["reported"] for t in d.tasks()):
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

    def _settle_waiting(self, pct) -> None:
        d = self.d
        for t in d.tasks("waiting"):
            deps = [d.task(i) for i in t["after"]]
            broken = [x for x in deps if not x or x["status"] in ("failed", "cancelled")]
            if broken:
                d.set_task(t["id"], status="failed", finished=time.time(),
                           result=f"Not started: task #{broken[0]['id'] if broken[0] else '?'} it depends on didn't finish.")
                continue
            if any(x["status"] != "done" for x in deps):
                continue
            a = d.agent(t["agent"])
            if a and pmdb.needs_approval(a, pct) and not t["approved"]:
                d.set_task(t["id"], status="needs_ok")
                d.log("approval", f"#{t['id']} {t['title']} needs your OK for {a['nick']}", task=t["id"], agent=a["id"])
                self.notify(f"{a['nick']} needs your OK", f"#{t['id']} {t['title']}")
            else:
                d.set_task(t["id"], status="queued")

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
            kw = adapters.get(a["adapter"]).resume(job(t, a, d, self.base, self.data_dir), cid,
                                                   RESUMED if t["status"] == "running" else "")
        except ValueError:
            return False
        d.set_task(t["id"], nudged=None)
        return kw

    def _start_queued(self, live: dict, now: float) -> None:
        d = self.d
        # A blocked worker that got its answer is working again.
        busy = Counter(t["agent"] for t in d.tasks("running") + [
            t for t in d.tasks("needs_you") if self._adapter(t).status(live.get(t["session"])) == "busy"])
        for t in sorted(d.tasks("queued"), key=lambda t: t["id"]):
            a = d.agent(t["agent"])
            if a and busy[a["id"]] >= a["max_tasks"]:
                continue
            try:
                if not a or not a["enabled"]:
                    raise ValueError("Its worker was removed or turned off.")
                pmdb.check_folder(a, t["cwd"])   # it may have changed since the task was made
                started = adapters.get(a["adapter"]).start(self, job(t, a, d, self.base, self.data_dir))
            except (ValueError, tmux.TmuxError) as e:
                d.set_task(t["id"], status="failed", finished=now, result=f"Couldn't start: {e}")
                d.log("task", f"#{t['id']} couldn't start: {e}", task=t["id"], agent=t["agent"])
                continue
            d.set_task(t["id"], started=now, session=started["name"], conversation=started.get("claude_id"))
            if not d.move_task(t["id"], "queued", "running"):
                continue   # cancelled while its tab was opening; the next tick closes the tab
            d.log("task", f"#{t['id']} {t['title']} started: {a['nick']}", task=t["id"], agent=a["id"])
            busy[t["agent"]] += 1

    def _watch_running(self, live: dict, now: float) -> None:
        d = self.d
        limit = self.timeout()
        for t in d.tasks("running"):
            if limit and now - (t["started"] or now) > limit:
                if t["session"] in live:
                    self._stop(t)
                d.set_task(t["id"], status="failed", finished=now,
                           result=f"Stopped after {limit / 60:.0f} minutes without finishing. Its changes so far are "
                                  "still in the folder.")
                d.log("task", f"#{t['id']} stopped: out of time", task=t["id"], agent=t["agent"])
                continue
            if t["session"] in live:
                tab = live[t["session"]]
                if tab.get("claude_id") and tab["claude_id"] != t["conversation"]:
                    d.set_task(t["id"], conversation=tab["claude_id"])   # Codex's is only known once it runs
                status = self._adapter(t).status(tab)
                age = now - (t["started"] or now)
                if status in ("starting", "exited") and age > 20:
                    self._ended_or_stuck(t, tab, now)
                elif status == "idle" and age > IDLE_NUDGE:
                    self._idle(t, now)
                continue
            if now - (t["started"] or now) < STARTUP_GRACE:
                continue
            d.set_task(t["id"], status="failed", finished=now,
                       result="The tab closed before the worker called finish().")
            d.log("task", f"#{t['id']} failed: its tab closed", task=t["id"], agent=t["agent"])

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
        for t in d.tasks(limit=50):
            if t["tokens"] is not None or not t["started"] or not t["finished"] \
                    or not USAGE_AFTER <= now - t["finished"] <= USAGE_UNTIL:
                continue
            a = d.agent(t["agent"])
            used = adapters.get(a["adapter"]).usage({**t, "nick": a["nick"]}) if a else None
            if used:
                d.set_task(t["id"], **used)

    def _report(self, live: dict) -> bool:
        d = self.d
        pm = live.get(PM_SESSION)
        if not pm or (pm.get("claude") or {}).get("status") != "idle":
            return False  # results wait until the PM's chat is open and not mid-reply
        for t in sorted(d.tasks(), key=lambda t: t["id"]):
            if t["status"] in ("done", "failed", "needs_you") and not t["reported"]:
                self.send_text(PM_SESSION, report_text(t, d.agent(t["agent"])))
                d.set_task(t["id"], reported=time.time())
                return True  # one per tick, so the PM reads them in order
        return False


ROUTING = """## Choosing who does the work

A handoff has a cost: the worker starts from nothing and you check its result. Size the request before calling workers().

1. Do it yourself: questions, lookups, planning, and edits to a file or two you can finish in a few steps.
2. Small and exactly specified, in one project: a local worker, or a free one if nothing in it is private.
3. Real work with a clear goal (features, bug fixes, scripts, homelab jobs), even when long or across many files: the engineer.
4. Well-specified coding when claude_7d_pct is 70 or more: the worker on the ChatGPT plan, even if that needs the owner's approval.
5. The principal engineer, only when the design itself is unclear, a mistake would be hard to undo (data loss, lockout, security), or the engineer failed. Size alone is not a reason.

- If only part of a job is hard, give that part to the stronger worker and the rest to a cheaper one. Keep closely linked work in one task; every extra worker has to learn the project again.
- If a worker fails, fix the brief and retry once if the brief was the problem. Otherwise move up one level.
- Never give local or free workers homelab access, credentials or personal data.
- Put what you already know in the brief: exact files, findings, commands, how to check. It saves the worker finding it again.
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
            "extra_args": ["--mcp-config", json.dumps({"mcpServers": {"sidus": _mcp_server("pm", d)}}),
                           # Edit(//abs/**) also covers Write: the note gets written even with nobody around
                           "--allowedTools", f"mcp__sidus__* Edit(/{handoff_dir(base, pm)}/**)",
                           "--append-system-prompt", prompt]}
