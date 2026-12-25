"""OpenCode with whatever providers are set up in it. The local and OpenRouter adapters build on this one."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

from .base import Adapter, Job, Launch, Started, label, processes


RETRIES = 4   # about 15 seconds of retrying


class OpenCode(Adapter):
    id = cli = "opencode"
    label = "OpenCode"
    tier = "paid"
    sort = 50
    model_hint = "provider/model"
    exits_when_done = True
    note = "Uses the providers you signed in to with `opencode auth login`."

    def command(self, launch: Launch) -> Started:
        from ... import tmux
        from ...config import settings
        if launch.resume:
            raise tmux.TmuxError("OpenCode sessions can't be resumed from Sidus.")
        model = ["-m", launch.model] if launch.model else []
        if launch.unattended:
            # `opencode run` exits when the model stops, so Sidus can tell the task ended; the tab keeps its output.
            # Its error log goes there too: it retries forever without saying so otherwise.
            args = ["run", "--print-logs", "--log-level", "ERROR", "--dir", launch.cwd, *model, *launch.extra_args,
                    *(["--title", launch.label] if launch.label else []), *([launch.prompt] if launch.prompt else [])]
        else:
            args = [launch.cwd, *model, *launch.extra_args, *(["--prompt", launch.prompt] if launch.prompt else [])]
        exe = shutil.which(settings.opencode_cmd) or settings.opencode_cmd
        if not shutil.which(exe):
            raise tmux.TmuxError("OpenCode isn't installed (npm install -g opencode-ai, or set SIDUS_OPENCODE_CMD).")
        if launch.box:
            exe = launch.box.tool(exe)
        return Started(tmux.cli_command(exe, args, "OpenCode", launch.box, launch.extra_env))

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        """OpenCode doesn't say whether it's working, so a running OpenCode process counts as working."""
        import psutil
        for p in processes(pane_pid, scan):
            try:
                if "opencode" in p.name() or any("opencode" in a for a in p.cmdline()[:2]):
                    session["claude"] = {"status": "busy", "name": None, "pid": p.pid}
                    return
            except psutil.Error:
                continue

    def trouble(self, screen: str, status: str) -> str | None:
        """OpenCode retries a limit or a dead server forever, so several errors in a row at the end count. Other errors
        make it exit."""
        log = screen.strip().split("timestamp=")
        errors = [x for x in log if "stream error" in x and "small=true" not in x]
        last = re.search(r'error\.error="?(?:AI_\w+: )?([^"]+)', " ".join(errors[-1].split())) if errors else None
        if status == "busy":
            stuck = len(errors) >= RETRIES and log[-1] is errors[-1] and log[-1].rstrip().endswith('"')
        else:
            stuck = errors and re.search(r"Error: ", log[-1])
        return f"{self.label}: {last.group(1)[:200] if last else 'it keeps failing'}" if stuck else None

    # ---------- what the local and OpenRouter adapters change ----------
    def model(self, agent: dict) -> str:
        return agent["model"]

    def providers(self, agent: dict) -> dict:
        """The "provider" part of OpenCode's config."""
        return {}

    def secrets(self, agent: dict) -> dict:
        """Environment variables that must not be written to the config file."""
        return {}

    def session(self, job: Job) -> dict:
        path = job.data_dir / "pm" / "opencode" / f"task-{job.task['id']}.json"
        cfg: dict = {"$schema": "https://opencode.ai/config.json", "instructions": [job.soul_path],
                     "mcp": {"sidus": {"type": "local", "command": [job.mcp["command"], *job.mcp["args"]],
                                       "environment": job.mcp["env"], "enabled": True}}}
        if providers := self.providers(job.agent):
            cfg["provider"] = providers
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, indent=1))
        return {"model": self.model(job.agent), "extra_args": ["--auto"],
                "extra_env": {"OPENCODE_CONFIG": str(path), **self.secrets(job.agent)}}

    def furnish(self, job: Job) -> dict:
        job.box.ro(job.data_dir / "pm" / "opencode" / f"task-{job.task['id']}.json")
        job.box.ro(job.soul_path)
        login = Path.home() / ".local/share/opencode/auth.json"
        if self.id == "opencode" and login.is_file():   # the others bring their own key
            job.box.ro(login)
        return {}

    def usage(self, task: dict) -> dict | None:
        """From OpenCode's own database: the session with this task's title, plus its subagents'."""
        data = Path(task["home"]) / ".local/share" if task.get("home") else \
            Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        path = data / "opencode" / "opencode.db"
        if not path.is_file() or not task.get("started"):
            return None
        try:
            con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)
            try:
                tokens, cost = con.execute(
                    "SELECT SUM(tokens_input + tokens_output + tokens_reasoning + tokens_cache_write), SUM(cost) "
                    "FROM session WHERE id IN (SELECT id FROM session WHERE title=:t AND time_created>=:s) OR parent_id "
                    "IN (SELECT id FROM session WHERE title=:t AND time_created>=:s)",
                    {"t": label(task, {"nick": task["nick"]}), "s": int((task["started"] - 60) * 1000)}).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return None   # another OpenCode version may store it differently
        return None if tokens is None else {"tokens": tokens, "cost_usd": cost}


ADAPTER = OpenCode()
