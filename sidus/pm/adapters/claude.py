"""Claude Code on the Claude plan."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from ... import safe_open
from .. import routing
from .base import Adapter, Job, Launch, Started, box_dir, log_usage, processes

CONFIG_MAX = 32_000_000   # bytes of a file Claude Code keeps in a sandbox
# A worker has no agents of its own and no questions (nobody is watching the tab), and nothing that schedules work,
# messages other sessions or people, or publishes on the owner's account.
NOT_FOR_WORKERS = ("Task Agent AskUserQuestion Workflow CronCreate CronDelete CronList ScheduleWakeup RemoteTrigger "
                   "SendMessage ListAgents SendToProject SendToProjectContext SendUserFile PushNotification SavePlugin "
                   "Artifact DesignSync mcp__claude-artifacts")


class Claude(Adapter):
    id = cli = "claude"
    label = "Claude Code"
    provider = "anthropic"
    sort = 10
    model_hint = "default, or opus, sonnet, haiku"
    note = "Uses your Claude plan."

    def command(self, launch: Launch) -> Started:
        from ... import tmux
        env: dict = {}
        o = launch.ollama
        if o:
            kind = o.get("kind") or "ollama"
            env.update({"ANTHROPIC_BASE_URL": o["url"].rstrip("/"),
                        "ANTHROPIC_AUTH_TOKEN": o.get("api_key") or kind, "ANTHROPIC_API_KEY": ""})
            if kind == "llamacpp":
                # Claude Code sends background requests to a Haiku model by name; send them to this one instead.
                env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = o["model"]
                # It doesn't know local models' context size and assumes 200k; give it the real one so it
                # compacts in time.
                from ...providers import ollama as servers
                n_ctx = servers.context_tokens(o, o["model"])
                if n_ctx:
                    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(n_ctx)
        if launch.resume:
            conversation = launch.resume
            args = ["--resume", launch.resume] + (["--fork-session"] if launch.fork else [])
        else:
            conversation = str(uuid.uuid4())
            args = ["--session-id", conversation]
            if launch.label:
                args += ["--name", launch.label]
        if launch.model:
            args += ["--model", launch.model]
        if launch.permission_mode:
            args += ["--permission-mode", launch.permission_mode]
        args += launch.extra_args
        if launch.unattended and launch.permission_mode == "bypassPermissions":
            # Otherwise Claude Code stops at a confirmation screen nobody is there to answer.
            args += ["--settings", '{"skipDangerousModePermissionPrompt":true}']
        return Started(tmux.claude_command(args, launch.prompt, launch.box, [*env, *launch.extra_env]), env, conversation)

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        from ... import asks, tmux
        from ...sessions import live_claude_processes
        if box_dir(session):
            self._live_in_box(session, pane_pid, Path(box_dir(session)), scan)
            if session["claude"] and asks.is_manager_box(box_dir(session)):
                if "asks" not in scan:
                    scan["asks"] = asks.pending()
                self._asking(session, scan["asks"])
            return
        if "claude" not in scan:
            scan["claude"] = live_claude_processes()
            scan.setdefault("asks", asks.pending())
        info = next((scan["claude"][p.pid] for p in processes(pane_pid, scan) if p.pid in scan["claude"]), None) \
            if scan["claude"] else None
        if not info:
            return
        # The running process is the source of truth: /clear or /resume inside Claude changes the ID.
        session["claude"] = {"status": info.get("status"), "name": info.get("name"), "pid": info.get("pid")}
        if info.get("sessionId") and info["sessionId"] != session["claude_id"]:
            tmux.link(session, info["sessionId"])
        session["screen_status"] = info.get("status")
        self._asking(session, scan["asks"])

    @staticmethod
    def _asking(session: dict, asks: dict) -> None:
        if any(a["kind"] == "question" for a in asks.get(session["claude_id"], [])):
            session["asking"] = True
            session["claude"]["status"] = "waiting"   # Claude Code says busy while the question's hook waits

    @staticmethod
    def _live_in_box(session: dict, pane_pid: int, state: Path, scan: dict) -> None:
        """Inside the sandbox Claude Code has other process ids, so its status file can't be matched by pid. Each task
        has its own folder of them; the newest is the one that runs, as long as a claude process is there at all."""
        import psutil

        from ... import tmux
        pid = None
        for p in processes(pane_pid, scan):
            try:
                if "claude" in p.name() or os.path.basename(os.path.dirname(os.path.dirname(p.exe()))) == "claude":
                    pid = p.pid
                    break
            except psutil.Error:
                continue
        if not pid:
            return
        folder = state / "claude-sessions"   # writable in the box
        try:
            files = sorted(folder.glob("*.json"), key=lambda f: f.lstat().st_mtime)
            info = json.loads(safe_open.read_in(folder, files[-1], CONFIG_MAX)) if files else {}
        except (OSError, ValueError, RecursionError):
            info = {}
        status, name = (info.get("status"), info.get("name")) if isinstance(info, dict) else (None, None)
        if not isinstance(status, str) or not status or not safe_open.utf8(status):
            return   # still starting
        name = name if isinstance(name, str) and safe_open.utf8(name) else None
        session["claude"] = {"status": status, "name": name, "pid": pid}
        session["screen_status"] = status
        sid = str(info.get("sessionId") or "")
        if re.fullmatch(r"[0-9a-f-]{36}", sid) and sid != session["claude_id"]:
            tmux.link(session, sid)

    @staticmethod
    def sign_in() -> dict:
        """What Claude Code saved when the owner signed in; {} if nobody is."""
        from ...config import settings
        try:
            return json.loads((settings.claude_dir / ".credentials.json").read_text()).get("claudeAiOauth") or {}
        except (OSError, ValueError, AttributeError):
            return {}

    def _login(self) -> dict:
        o = self.sign_in()
        if not o.get("accessToken"):
            raise ValueError("Claude isn't signed in. Link it in Settings.")
        if (o.get("expiresAt") or 0) / 1000 < time.time() + 60:
            raise ValueError("The Claude sign-in has to be renewed. Sidus tries by itself; if it can't, link Claude "
                             "again in Settings.")
        return o

    trouble_signs = (r"You.ve (hit|reached) your .*limit", r"out of (extra )?usage", r"Please run /login", r"529 Overloaded")

    def check(self, agent: dict) -> None:
        from .. import sandbox
        if sandbox.enabled() or agent.get("operator"):
            self._login()

    def login_until(self) -> float | None:
        return self._login()["expiresAt"] / 1000

    def login_hash(self) -> str | None:
        token = self.sign_in().get("accessToken")   # an expiring one is renewal's job, not a reason to hold
        if not token:
            return None
        return hashlib.sha256(token.encode()).hexdigest()

    def furnish(self, job: Job) -> dict:
        """The worker gets the current access token and not the sign-in itself, which could be used to renew it for
        good. The token lasts a few hours; the runner starts the CLI again when it runs out."""
        from ...config import settings
        box = job.box
        home = f"{box.inner_home}/.claude"
        conf = box.home / ".claude.json"
        try:   # the worker can write in its home: a link or pipe it left there isn't read
            cfg = json.loads(safe_open.read_in(box.home, conf, CONFIG_MAX))
        except (OSError, ValueError, RecursionError):
            cfg = {}
        cfg = cfg if isinstance(cfg, dict) else {}
        projects = cfg["projects"] if isinstance(cfg.get("projects"), dict) else {}
        projects[job.cwd] = {"hasTrustDialogAccepted": True}
        cfg.update(hasCompletedOnboarding=True, projects=projects)
        cfg.setdefault("theme", "dark")
        _write(conf, json.dumps(cfg))
        slug = re.sub(r"[^A-Za-z0-9]", "-", job.cwd)
        logs = settings.claude_dir / "projects" / slug
        if routing.full_homelab(job.agent["id"]):
            # Its own memory and transcripts: the folder above is writable by any worker with the same cwd, and whatever
            # is in it would be loaded next to the full key. A slug of an absolute path never starts like this.
            logs = settings.claude_dir / "projects" / f"sidus-full-{job.agent['id']}{slug}"
        status = box.state / "claude-sessions"
        for d in (logs, status):
            d.mkdir(parents=True, exist_ok=True)
        box.rw(logs, f"{home}/projects/{slug}")
        box.rw(status, f"{home}/sessions")
        if (settings.claude_dir / "CLAUDE.md").is_file():
            box.ro(settings.claude_dir / "CLAUDE.md", f"{home}/CLAUDE.md")
        return {"CLAUDE_CODE_OAUTH_TOKEN": self._login()["accessToken"]}

    def session(self, job: Job) -> dict:
        return {"permission_mode": "bypassPermissions", "model": job.agent["model"],
                # No claude.ai connectors and no artifacts: the sign-in would bring both.
                "extra_env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_ARTIFACT": "1"},
                "extra_args": ["--mcp-config", json.dumps({"mcpServers": {"sidus": job.mcp}}), "--strict-mcp-config",
                               "--disallowedTools", NOT_FOR_WORKERS,
                               "--append-system-prompt", job.soul]}

    def question(self, screen: str, task: dict) -> str | None:
        if "trust this folder" in screen or "Is this a project you created" in screen:
            return (f"Claude Code is asking whether to trust {task['cwd']}. Open the tab and choose Yes; "
                    "the worker then carries on.")
        return None

    def usage(self, task: dict) -> dict | None:
        from ...sessions import index
        return log_usage(index.get(task["conversation"])) if task.get("conversation") else None


def _write(path: Path, text: str) -> None:
    """Replace a file the worker could have turned into a link to somewhere else."""
    tmp = path.with_name(f".{uuid.uuid4().hex}")
    with open(tmp, "x", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


ADAPTER = Claude()
