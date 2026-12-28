"""OpenCode with whatever providers are set up in it. The local and OpenRouter adapters build on this one."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

from .. import opencode_run, turns
from .base import Job, Launch, PMChat, Started, label, processes


RETRIES = 4   # about 15 seconds of retrying
SECRETS = ("*.env", "*.env.*", "*.pem", "*.key", "*.jks", "*id_rsa*", "*id_ed25519*", "*credentials*")


def rules(boxed: bool, limited: bool) -> dict:
    """What the project manager's chat may do without asking; OpenCode enforces it. In its sandbox, anything. Without it,
    it reads its workspace and uses Sidus's tools; the rest is refused, or with Claude's authority asked in the chat.
    Commands and subagents are refused either way. OpenCode asks nothing for a shell line it finds no command in, such as
    `export A=1 > file` (1.19.6), and a subagent inherits what is refused, but not what has to be asked."""
    if boxed:
        return {"*": "allow"}
    rest = "deny" if limited else "ask"
    return {"*": rest, **dict.fromkeys(("sidus_*", "question", "glob", "grep", "list", "todowrite"), "allow"),
            "read": {"*": "allow", **dict.fromkeys(SECRETS, rest)}, "bash": "deny", "task": "deny"}


# Without this OpenCode installs a package for plugins at the first message in a new home folder, and its server doesn't
# answer while it does (1.19.6). It goes on without that package.
OFFLINE = {"npm_config_offline": "true"}

# OpenCode gives its commands its whole environment. This plugin takes the password of its server out.
PASSWORD = "OPENCODE_SERVER_PASSWORD"
NO_PASSWORD = f"""export const NoPassword = async () => ({{
  "shell.env": async (_, output) => {{ output.env.{PASSWORD} = "" }},
}})
"""


class OpenCode(turns.TurnAdapter):
    id = cli = "opencode"
    label = "OpenCode"
    tier = "paid"
    sort = 50
    model_hint = "provider/model"
    exits_when_done = True
    note = "Uses the providers you signed in to with `opencode auth login`."
    pm = pm_proposes = True
    pm_script = opencode_run.__file__
    pm_question = "the question tool; the owner sees it as a card in this chat"
    pm_note = ("Runs in OpenCode as one live chat. It only proposes, so you start every task and merge, unless you give it the "
               "same authority as Claude. Without the project manager's sandbox it can't run shell commands. It can read files "
               "in your workspace; the rest is refused, or with the same authority it asks you first.")
    pm_homes = (".local/share/opencode",)

    def command(self, launch: Launch) -> Started:
        from ... import tmux
        if launch.pm:
            return self.pm_command(launch)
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
        try:
            exe = self.binary()
        except ValueError as e:
            raise tmux.TmuxError(str(e))
        if launch.box:
            exe = launch.box.tool(exe)
        return Started(tmux.cli_command(exe, args, "OpenCode", launch.box, launch.extra_env))

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        """OpenCode doesn't say whether it's working, so a running OpenCode process counts as working."""
        import psutil
        if session["launch"].get("pm"):
            return super().live(session, pane_pid, scan)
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

    @staticmethod
    def binary() -> str:
        from ...config import settings
        if exe := shutil.which(settings.opencode_cmd):
            return exe
        raise ValueError("OpenCode isn't installed (npm install -g opencode-ai, or set SIDUS_OPENCODE_CMD).")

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
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._config(job.agent, job.soul_path, job.mcp), indent=1))
        return {"model": self.model(job.agent), "extra_args": ["--auto"],
                "extra_env": {"OPENCODE_CONFIG": str(path), **self.secrets(job.agent)}}

    def _config(self, agent: dict, instructions: str, mcp: dict) -> dict:
        cfg: dict = {"$schema": "https://opencode.ai/config.json", "instructions": [instructions],
                     "mcp": {"sidus": {"type": "local", "command": [mcp["command"], *mcp["args"]],
                                       "environment": mcp["env"], "enabled": True}}}
        if providers := self.providers(agent):
            cfg["provider"] = providers
        return cfg

    # ---------- the project manager's chat ----------
    def pm_check(self, agent: dict, boxed: bool) -> None:
        self.binary()
        self.check(agent)

    def pm_box(self, job) -> dict:
        self._auth(job.box)
        return {}

    def pm_session(self, chat: PMChat) -> dict:
        from ... import asks
        from ...config import settings
        may = rules(bool(chat.box), chat.limited)
        exe = chat.box.tool(self.binary()) if chat.box else self.binary()
        # The server is only looked for from outside a box with network limits: in there a direct connection never works.
        servers = [] if chat.box and chat.box.net else self.servers(chat.agent)
        where = turns.prepare(chat, {
            "cli": "opencode", "label": self.label, "title": f"{chat.agent['nick']} on {self.label}",
            "model": chat.agent["model"], "server": servers[0] if servers else "",
            "use": self.model(chat.agent), "argv": [exe], "asks": str(chat.box.asks if chat.box else asks.folder()),
            "rules": [{"permission": k, "pattern": p, "action": a} for k, v in may.items()
                      for p, a in (v if isinstance(v, dict) else {"*": v}).items()],
            "uploads": str(Path(settings.workspaces[0]) / ".sidus" / "uploads")})
        cfg = self._config(chat.agent, str(where / "conf" / "system.md"), chat.mcp)
        cfg["mcp"]["sidus"]["environment"] = {**chat.mcp["env"], PASSWORD: ""}
        env = {} if self.id == "opencode" and not chat.box else dict(OFFLINE)   # the owner's may need a provider's package
        if chat.box:
            plugin = where / "conf" / "no-password.js"
            plugin.write_text(NO_PASSWORD)
            cfg["plugin"] = [plugin.as_uri()]
        else:   # an opencode.json in the workspace could bring plugins, which no rule holds
            env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
            cfg["instructions"] += [str(p) for n in ("AGENTS.md", "CLAUDE.md") if (p := Path(chat.cwd) / n).is_file()][:1]
        path = where / "conf" / "opencode.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(cfg, indent=1))
        # The rules are also set on the conversation itself (opencode_run.py): "bash": "allow" in another config file would
        # count for more than "*": "deny" here.
        return {"extra_env": {"OPENCODE_CONFIG": str(path), "OPENCODE_CONFIG_CONTENT": json.dumps({"permission": may}), **env,
                              **self.secrets(chat.agent)}}

    def _auth(self, box) -> None:
        login = Path.home() / ".local/share/opencode/auth.json"
        if self.id == "opencode" and login.is_file():   # the others bring their own key
            box.ro(login)

    def furnish(self, job: Job) -> dict:
        job.box.ro(job.data_dir / "pm" / "opencode" / f"task-{job.task['id']}.json")
        job.box.ro(job.soul_path)
        self._auth(job.box)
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
