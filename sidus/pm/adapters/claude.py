"""Claude Code on the Claude plan."""
from __future__ import annotations

import json
import uuid

from .base import Adapter, Job, Launch, Started, log_usage, processes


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
        return Started(tmux.claude_command(args, launch.prompt), env, conversation)

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        from ... import asks, tmux
        from ...sessions import live_claude_processes
        if "claude" not in scan:
            scan["claude"], scan["asks"] = live_claude_processes(), asks.pending()
        info = next((scan["claude"][p.pid] for p in processes(pane_pid) if p.pid in scan["claude"]), None) \
            if scan["claude"] else None
        if not info:
            return
        # The running process is the source of truth: /clear or /resume inside Claude changes the ID.
        session["claude"] = {"status": info.get("status"), "name": info.get("name"), "pid": info.get("pid")}
        if info.get("sessionId") and info["sessionId"] != session["claude_id"]:
            tmux.link(session, info["sessionId"])
        session["screen_status"] = info.get("status")
        if any(a["kind"] == "question" for a in scan["asks"].get(session["claude_id"], [])):
            session["asking"] = True
            session["claude"]["status"] = "waiting"   # Claude Code says busy while the question's hook waits

    def session(self, job: Job) -> dict:
        return {"permission_mode": "bypassPermissions", "model": job.agent["model"],
                "extra_args": ["--mcp-config", json.dumps({"mcpServers": {"sidus": job.mcp}}),
                               "--append-system-prompt", job.soul]}

    def question(self, screen: str, task: dict) -> str | None:
        if "trust this folder" in screen or "Is this a project you created" in screen:
            return (f"Claude Code is asking whether to trust {task['cwd']}. Open the tab and choose Yes; "
                    "the worker then carries on.")
        return None

    def usage(self, task: dict) -> dict | None:
        from ...sessions import index
        return log_usage(index.get(task["conversation"])) if task.get("conversation") else None


ADAPTER = Claude()
