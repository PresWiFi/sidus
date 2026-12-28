"""Gemini on the owner's Google plan, through Google's Antigravity CLI (`agy`). Only in a sandbox.

`agy` runs headless and exits when the model stops. gemini_run.py starts it in the box and shows what it does."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from ... import safe_open
from .. import gemini_run, turns
from .base import Job, Launch, PMChat, Started, processes

USAGE_MAX = 8_000_000   # bytes; the worker can write to the file
SETTINGS = {"useG1Credits": False}   # stop at the plan's limit instead of spending the owner's AI credits


class Gemini(turns.TurnAdapter):
    id = cli = "gemini"
    label = "Gemini"
    provider = "google"
    sort = 25
    model_hint = "default, or a name from `agy models`"
    exits_when_done = True
    note = "Uses your Google plan through the Antigravity CLI (agy)."
    pm = pm_needs_box = True
    pm_note = ("Not tested with the real service as project manager. agy runs once for each message and Sidus gives it the "
               "conversation again, so long chats use more of your plan. Needs the project manager's sandbox. Questions to you "
               "arrive in the Inbox.")
    pm_homes = (".gemini",)
    trouble_signs = (rf"^{gemini_run.STOPPED}",)

    def command(self, launch: Launch) -> Started:
        from ... import tmux
        from ...providers import gemini
        if launch.pm:
            return self.pm_command(launch)
        if launch.resume:
            raise tmux.TmuxError("Gemini sessions can't be resumed from Sidus.")
        if not launch.box:
            raise tmux.TmuxError("Gemini only runs as a worker, in the sandbox.")
        exe = gemini.binary()
        if not exe:
            raise tmux.TmuxError(gemini.INSTALL)
        (self._folder(launch.box.state) / gemini_run.PROMPT).write_text(launch.prompt, encoding="utf-8")
        # The box is the sandbox; agy's own can't work inside it.
        args = ["-I", gemini_run.__file__, *self._agy(launch.box, exe, launch.model), *launch.extra_args]
        return Started(tmux.cli_command(sys.executable, args, self.label, launch.box, launch.extra_env))

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        """agy exits when it is done, so as long as it runs it is working."""
        import psutil
        if session["launch"].get("pm"):
            return super().live(session, pane_pid, scan)
        for p in processes(pane_pid, scan):
            try:
                if gemini_run.__file__ in p.cmdline()[:4]:   # not the shell or bwrap, which have it further on
                    session["claude"] = {"status": "busy", "name": None, "pid": p.pid}
                    return
            except psutil.Error:
                continue

    def check(self, agent: dict) -> None:
        from ...providers import gemini
        from .. import sandbox
        if not sandbox.enabled():
            raise ValueError("Gemini workers need the worker sandbox, and it's off (SIDUS_SANDBOX).")
        if why := gemini.problem():
            raise ValueError(why)

    def session(self, job: Job) -> dict:
        return {"model": job.agent["model"], "prompt": f"{job.soul}\n\n---\n\n{job.prompt}"}

    @staticmethod
    def _agy(box, exe: str, model: str) -> list[str]:
        return [box.tool(exe), "--no-server", "--dangerously-skip-permissions", "--settings", json.dumps(SETTINGS),
                *(["--model", model] if model else [])]

    # ---------- the project manager's chat ----------
    def pm_check(self, agent: dict, boxed: bool) -> None:
        from ...providers import gemini
        if not boxed:
            raise ValueError("Gemini can only be the project manager in its sandbox: turn on Settings > Automation > Sandbox the "
                             "project manager.")
        if why := gemini.problem():
            raise ValueError(why)

    def pm_session(self, chat: PMChat) -> dict:
        from ...providers import gemini
        self.pm_check(chat.agent, bool(chat.box))
        turns.prepare(chat, {
            "cli": "gemini", "label": self.label, "title": f"{chat.agent['nick']} on {self.label}", "model": chat.agent["model"],
            "argv": self._agy(chat.box, gemini.binary(), chat.agent["model"])})
        return {}

    @staticmethod
    def _folder(state: Path) -> Path:
        return state / "gemini"

    def furnish(self, job: Job) -> dict:
        """The task gets a ~/.gemini of its own, so an earlier one can't leave hooks or settings in it. Of the owner's it
        gets the sign-in file and nothing else. agy renews the sign-in itself, so it can write there."""
        from ...providers import gemini
        token = gemini.token_file()
        if not token.is_file():
            raise ValueError(gemini.SIGN_IN)
        folder, home = self._folder(job.box.state), f"{job.box.inner_home}/.gemini"
        if folder.exists():
            shutil.rmtree(folder)
        for p in (folder, folder / "config", folder / token.parent.name):
            p.mkdir(mode=0o700, parents=True)
        inside = job.box.home / ".gemini"
        if inside.is_symlink():   # left by an earlier task: the mount would follow it
            inside.unlink()
        config = job.box.state / "gemini-mcp.json"   # holds the task's token
        config.unlink(missing_ok=True)
        config.touch(mode=0o600)
        config.write_text(json.dumps({"mcpServers": {"sidus": {**job.mcp, "tools": {"finish": {"eager": True}}}}}))
        job.box.rw(folder, home)
        job.box.ro(config, f"{home}/config/mcp_config.json")
        # agy also needs the empty marker beside the token, or it asks to sign in again.
        for f in (token, token.with_name(token.name + "-session")):
            if f.is_file():
                job.box.rw(f, f"{home}/{token.parent.name}/{f.name}")
        return dict(gemini.ENV)

    def usage(self, task: dict) -> dict | None:
        """What gemini_run.py counted."""
        if not task.get("home"):
            return None
        folder = self._folder(Path(task["home"]).parents[1] / "pm" / "tasks" / f"task-{task['id']}")
        try:
            lines = safe_open.read_in(folder, folder / gemini_run.USAGE, USAGE_MAX).splitlines()
            tokens = sum(max(0, int(json.loads(x)["tokens"])) for x in lines)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
            return None
        return {"tokens": tokens, "cost_usd": None} if tokens else None


ADAPTER = Gemini()
