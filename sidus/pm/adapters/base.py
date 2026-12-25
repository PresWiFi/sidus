"""The adapter interface. Workers run as a CLI in a tmux tab, so the base class does everything through the tab;
a platform fills in how its CLI starts, how to tell what it is doing, and what a task used.

`tabs` in the methods below is anything with new_session, send_text, capture and kill (the runner, or a test)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Job:
    """One task for one worker, with what the adapter needs to start it."""
    task: dict
    agent: dict
    prompt: str
    soul: str           # the soul file's text
    soul_path: str
    mcp: dict           # the sidus MCP server: command, args, env
    data_dir: Path
    cwd: str = ""       # where the worker works: the task's folder, or the one in its worktree
    box: object = None  # sandbox.Box, or None without the sandbox


@dataclass
class Launch:
    """A CLI to start in a tab: tmux.new_session's arguments, for any session and not only tasks."""
    cwd: str
    prompt: str = ""
    label: str = ""
    model: str = ""
    resume: str | None = None
    fork: bool = False
    permission_mode: str = ""
    codex_mode: str = "ask"
    ollama: dict | None = None
    unattended: bool = False
    extra_args: list[str] = field(default_factory=list)
    extra_env: dict = field(default_factory=dict)   # set by the caller; new_session adds it to the tab
    box: object = None                              # sandbox.Box to run it in


@dataclass
class Started:
    command: str                                  # for the shell
    env: dict = field(default_factory=dict)
    conversation: str = ""                        # the conversation id, when it is known up front
    remember: dict = field(default_factory=dict)  # how it was started, for resuming it the same way


class Adapter:
    id = ""
    label = ""
    cli = ""                  # the CLI it runs, by the id of the adapter that defines command() and live()
    provider = ""             # who serves the model
    tier = "plan"             # what its workers usually cost
    sort = 50
    stub = False              # listed, but its workers can't be turned on
    needs_server = False      # takes a model server from Settings
    needs_model = False
    model_hint = "default"
    exits_when_done = False   # the CLI ends by itself when the model stops
    trouble_signs: tuple = () # regular expressions for trouble()
    note = ""                 # shown on the Team page

    def info(self) -> dict:
        return {k: getattr(self, k) for k in ("id", "label", "stub", "needs_server", "needs_model", "model_hint", "note")}

    # ---------- the CLI ----------
    def command(self, launch: Launch) -> Started:
        """The shell command for a tab. Only needed when cli == id."""
        raise NotImplementedError

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        """Set session["claude"] = {"status": busy | idle | waiting, "pid", "name"} if the CLI runs in this tab.
        `scan` is shared between the tabs of one listing, to look things up once."""
        raise NotImplementedError

    # ---------- a task ----------
    def check(self, agent: dict) -> None:
        """Raise ValueError if the platform can't take a task now. Called right before start(); another worker may then
        get the task."""

    def session(self, job: Job) -> dict:
        """tmux.new_session arguments that are specific to this platform."""
        raise NotImplementedError

    def furnish(self, job: Job) -> dict:
        """Put what the CLI needs into job.box: its login, and where it keeps its logs. Returns environment variables
        to add. Called only for sandboxed tasks, before every start."""
        return {}

    def servers(self, agent: dict) -> list[str]:
        """URLs of the owner's own servers this worker needs, which network limits then let through."""
        return []

    def login_until(self) -> float | None:
        """When the sign-in a sandboxed CLI gets runs out, if it can't renew it itself."""
        return None

    def login_hash(self) -> str | None:
        """One-way identifier for the sign-in a sandboxed CLI receives, if supported."""
        return None

    def start(self, tabs, job: Job) -> dict:
        return tabs.new_session(job.cwd or job.task["cwd"], **self.kwargs(job))

    def kwargs(self, job: Job) -> dict:
        t, a = job.task, job.agent
        kw = {"label": label(t, a), "name": f"task-{t['id']}", "prompt": job.prompt, "agent": self.cli,
              "unattended": True}
        kw.update(self.session(job))
        if job.box:
            kw["extra_env"] = {**kw.get("extra_env", {}), **self.furnish(job)}
            kw["box"] = job.box
        return kw

    def resume(self, job: Job, conversation: str, prompt: str) -> dict:
        """tmux.new_session arguments that reopen a task's conversation with its tools."""
        return {**self.kwargs(job), "prompt": prompt, "resume": conversation}

    def send(self, tabs, task: dict, text: str) -> None:
        tabs.send_text(task["session"], text)

    def output(self, tabs, task: dict, lines: int = 60) -> str:
        return tabs.capture(task["session"], lines)

    def status(self, session: dict | None) -> str:
        """closed | exited | starting | busy | idle | waiting"""
        if not session:
            return "closed"
        if session.get("claude"):
            return session["claude"].get("status") or "busy"
        return "starting" if session.get("exit") is None else "exited"

    def trouble(self, screen: str, status: str) -> str | None:
        """What the platform says when it stopped serving this worker: a limit, no credit, signed out, or not
        answering. `status` is from status()."""
        if status == "busy":
            return None
        for pattern in self.trouble_signs:
            for line in reversed(screen.strip().splitlines()[-25:]):
                if re.search(pattern, line):
                    return f"{self.label}: {line.strip(' ⎿│●■⚠·>')[:200]}"
        return None

    def question(self, screen: str, task: dict) -> str | None:
        """What the CLI is stuck on before it starts working, if the owner has to answer it in the tab."""
        return None

    def stop(self, tabs, task: dict) -> None:
        tabs.kill(task["session"])

    def usage(self, task: dict) -> dict | None:
        """{"tokens": new tokens used, "cost_usd": money spent or None for plans and local}, or None if unknown."""
        return None


def box_dir(session: dict) -> str | None:
    """The state folder of the sandbox a tab runs in."""
    return (session.get("launch") or {}).get("box")


def label(task: dict, agent: dict) -> str:
    from ...notify.telegram import scrub   # not at the top: it reads the settings

    return scrub(f"#{task['id']} {agent['nick']}: {task['title']}")[:80]


def folder_allowed(agent: dict, cwd: str) -> bool:
    """Whether a worker may be given work in a folder. No list means any folder in a workspace."""
    real = os.path.realpath(cwd)
    roots = [os.path.realpath(f) for f in agent.get("folders") or []]
    return not roots or any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots)


def processes(pane_pid: int, scan: dict) -> list:
    """The tab's shell and everything under it. `scan` is shared by one listing, so /proc is read once for all tabs."""
    import psutil
    if "children" not in scan:
        scan["procs"], scan["children"] = {}, {}
        for p in psutil.process_iter(["ppid"]):
            scan["procs"][p.pid] = p
            scan["children"].setdefault(p.info["ppid"], []).append(p)
    found = [scan["procs"][pane_pid]] if pane_pid in scan["procs"] else []
    seen = {pane_pid}
    for p in found:   # grows as it goes: children, then theirs
        for c in scan["children"].get(p.pid, []):
            if c.pid not in seen:
                seen.add(c.pid)
                found.append(c)
    return found


def log_usage(session) -> dict | None:
    """Tokens from a Claude Code or Codex log, counted like the dashboard: what wasn't read from cache."""
    if not session:
        return None
    t = session.tokens
    return {"tokens": t["input"] + t["output"] + t["cache_write"], "cost_usd": None}
