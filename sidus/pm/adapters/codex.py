"""Codex on the ChatGPT plan."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .base import Adapter, Job, Launch, PMChat, Started, box_dir, in_manager_box, log_usage, processes

MODES = {
    # Codex's sandbox can't run in Docker (no user namespaces). "ask": commands fail in the sandbox and
    # Codex then asks to run them outside it. "full": no sandbox, commands run without asking.
    "ask": ["-s", "workspace-write", "-a", "on-request"],
    "full": ["-s", "danger-full-access", "-a", "on-request"],
    # The project manager without its sandbox: anything but reading is asked for, in the terminal.
    "read": ["-s", "read-only", "-a", "on-request"],
}
PM_LOGS = "project-manager"   # a task's folder is named task-<number>
STARTS = 4                    # seconds until a new chat takes messages
ASKING = re.compile(r"press enter to confirm|yes, proceed|would you like to (run|make)|do you trust", re.I)


class Codex(Adapter):
    id = cli = "codex"
    label = "Codex"
    provider = "openai"
    sort = 20
    note = "Uses your ChatGPT plan."
    pm = True
    pm_note = ("Runs on your ChatGPT sign-in. Not tested with the real service as project manager. Questions to you arrive in the "
               "Inbox. Without the project manager's sandbox it can only read files; anything else asks in its terminal.")
    pm_homes = (".codex",)

    def command(self, launch: Launch) -> Started:
        from ... import tmux
        if launch.codex_mode not in MODES:
            raise tmux.TmuxError(f"Unknown Codex mode: {launch.codex_mode}")
        env: dict = {}
        remember = {"codex_mode": launch.codex_mode}
        if launch.label and not launch.resume:
            remember["label"] = launch.label
        flags = ["--no-daemon", *MODES[launch.codex_mode]]
        o = launch.ollama
        if o and o.get("kind") == "llamacpp":
            # A custom provider on llama-server's Responses API.
            flags += ["-c", 'model_provider="llamacpp"', "-c", 'model_providers.llamacpp.name="llama.cpp"',
                      "-c", f"model_providers.llamacpp.base_url={json.dumps(o['url'].rstrip('/') + '/v1')}"]
            if o.get("api_key"):
                env["LLAMACPP_API_KEY"] = o["api_key"]
                flags += ["-c", 'model_providers.llamacpp.env_key="LLAMACPP_API_KEY"']
        elif o:
            env["CODEX_OSS_BASE_URL"] = o["url"].rstrip("/") + "/v1"
            flags += ["-c", 'model_provider="ollama"']
        if launch.model:
            flags += ["-m", launch.model]
        flags += launch.extra_args
        if launch.pm:
            flags += ["-c", f"developer_instructions={_toml(launch.pm.system)}"]
            remember["since"] = round(time.time(), 3)   # tmux's own time is in whole seconds
        conversation = ""   # a new one is learned from the log Codex opens
        if launch.resume:
            args = ["fork" if launch.fork else "resume", *flags, "--", launch.resume]
            args += [launch.prompt] if launch.prompt else []
            conversation = "" if launch.fork else launch.resume
        else:
            args = flags + (["--", launch.prompt] if launch.prompt else [])
        from ...providers import codex
        exe = codex.binary()
        if not exe:
            raise tmux.TmuxError("Codex isn't installed. Link ChatGPT in Settings first.")
        if launch.box:
            launch.box.ro(Path(exe).resolve().parents[1])   # it needs the other files of its package
            exe = str(Path(exe).resolve())
        return Started(tmux.cli_command(exe, args, self.label, launch.box, [*env, *launch.extra_env]), env, conversation, remember)

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        """Finds the Codex process under the pane and the rollout log it has open, which names the session."""
        import psutil

        from ... import tmux
        from ...codex_sessions import codex_index
        from ...config import settings
        from ...store import all_meta, set_meta
        root = str(settings.codex_home / "sessions")
        for p in processes(pane_pid, scan):
            try:
                if "codex" not in p.name():
                    continue
                if box_dir(session) and in_manager_box(Path(box_dir(session))):
                    files = self._pm_log(session)
                elif box_dir(session):   # paths in there aren't ours, but each task has its own folder of logs
                    files = sorted((str(f) for f in self._logs(Path(box_dir(session))).rglob("rollout-*.jsonl")))[-1:]
                else:
                    files = [f.path for f in p.open_files() if f.path.startswith(root) and "/rollout-" in f.path]
            except psutil.Error:
                continue
            sid = codex_index.session_for_file(files[0]) if files else None
            log = codex_index.get(sid) if sid else None
            session["claude"] = {"status": "busy" if log and log.task_open else "idle", "name": None, "pid": p.pid}
            if manager := bool(session["launch"].get("pm")):
                screen = tmux.capture(session["name"], 0)
                if ASKING.search("\n".join(screen.strip().splitlines()[-15:])):
                    session["claude"]["status"] = session["screen_status"] = "waiting"
                elif not log and time.time() - session["created"] < STARTS:
                    session["claude"]["status"] = "starting"
            if sid and sid != session["claude_id"]:
                tmux.link(session, sid)
                if manager:
                    return   # reopened elsewhere it is a plain chat, without what this one was allowed
                tmux.remember_launch(sid, {"agent": self.id, **{k: v for k, v in session["launch"].items() if k not in ("label", "box")}})
                # Codex has no --name, so the name typed in Sidus becomes the session's display name.
                if session["launch"].get("label") and not (all_meta().get(sid) or {}).get("name"):
                    set_meta(sid, name=session["launch"]["label"])
            return

    trouble_signs = (r"You.ve hit your usage limit", r"Selected model is at capacity", r"exceeded retry limit",
                     r"log out and sign in again")

    def check(self, agent: dict) -> None:
        from ...config import settings
        from ...providers import codex
        if not codex.binary() or not (settings.codex_home / "auth.json").is_file():
            raise ValueError("Codex isn't signed in. Link ChatGPT in Settings.")

    @staticmethod
    def _logs(state: Path) -> Path:
        """Where a sandboxed task's logs go: in Codex's own folder, so its conversation shows up like any other. The
        project manager's chats share one, so that a new tab can go on with an earlier chat."""
        from ...config import settings
        if in_manager_box(state):
            return settings.codex_home / "sessions" / "sidus" / PM_LOGS
        return settings.codex_home / "sessions" / "sidus" / state.name

    def _pm_log(self, session: dict) -> list[str]:
        """The log of the conversation in a sandboxed chat: the one it was opened with, else the newest begun since."""
        if session["claude_id"]:
            return [str(p)] if (p := self.chat_file(session["claude_id"])) else []
        found = []
        for f in self._logs(Path(box_dir(session))).rglob("rollout-*.jsonl"):
            if not f.is_symlink() and f.is_file() and _begun(f) >= session["launch"].get("since", session["created"]):
                found.append(f)
        return [str(max(found, key=_begun))] if found else []

    def furnish(self, job: Job) -> dict:
        """Codex renews its sign-in itself, writing to auth.json in place, so the worker gets that one file."""
        from ...config import settings
        auth = settings.codex_home / "auth.json"
        if not auth.is_file():
            raise ValueError("Codex isn't signed in. Link ChatGPT in Settings.")
        home = f"{job.box.inner_home}/.codex"
        logs = self._logs(job.box.state)
        logs.mkdir(parents=True, exist_ok=True)
        job.box.rw(logs, f"{home}/sessions")
        job.box.rw(auth, f"{home}/auth.json")
        return {"CODEX_HOME": home}

    def session(self, job: Job) -> dict:
        return {"codex_mode": "full", "model": job.agent["model"], "prompt": f"{job.soul}\n\n---\n\n{job.prompt}",
                "extra_args": self._config(job.mcp)}

    @staticmethod
    def _config(mcp: dict) -> list[str]:
        return ["-c", 'cli_auth_credentials_store="file"',
                "-c", f"mcp_servers.sidus.command={json.dumps(mcp['command'])}",
                # Codex asks before every MCP tool call, and nobody is there to allow finish().
                "-c", 'mcp_servers.sidus.default_tools_approval_mode="approve"',
                "-c", f"mcp_servers.sidus.args={json.dumps(mcp['args'])}",
                *[x for k, v in mcp["env"].items() for x in ("-c", f"mcp_servers.sidus.env.{k}={json.dumps(v)}")]]

    # ---------- the project manager's chat ----------
    def pm_session(self, chat: PMChat) -> dict:
        return {"codex_mode": "full" if chat.box else "read",   # the box is its sandbox
                "extra_args": [*self._config(chat.mcp), "-c", 'project_doc_fallback_filenames=["CLAUDE.md"]']}

    def pm_can_resume(self, conversation: str, boxed: bool) -> bool:
        """The box only has the logs of chats that ran in it."""
        from ...config import settings
        path = self.chat_file(conversation)
        inside = bool(path) and path.is_relative_to(settings.codex_home / "sessions" / "sidus" / PM_LOGS)
        return bool(path) and inside == boxed

    def chat_file(self, conversation: str) -> Path | None:
        from ...config import settings
        root = settings.codex_home / "sessions"
        if not re.fullmatch(r"[\w-]{8,}", conversation or ""):
            return None
        inside = os.path.join(os.path.realpath(root), "")
        return next((p for p in root.rglob(f"rollout-*{conversation}.jsonl*")
                     if p.is_file() and os.path.realpath(p).startswith(inside)), None)

    def chat_items(self, conversation: str, limit: int) -> list[dict]:
        from types import SimpleNamespace

        from ...codex_sessions import codex_index, transcript
        path = self.chat_file(conversation)
        known = codex_index.get(conversation)
        return transcript(SimpleNamespace(path=path, model=known.model if known else ""), limit) if path else []

    def chat_usage(self, conversation: str) -> dict | None:
        from ...codex_sessions import codex_index
        return log_usage(codex_index.get(conversation))

    def usage(self, task: dict) -> dict | None:
        from ...codex_sessions import codex_index
        return log_usage(codex_index.get(task["conversation"])) if task.get("conversation") else None


def _toml(text: str) -> str:
    """A TOML string. JSON's is one too, but for the \\u pairs it writes for emoji and for DEL."""
    return json.dumps(text.replace("\x7f", ""), ensure_ascii=False)


def _begun(path: Path) -> float:
    """When a conversation began. Its id is a UUIDv7, which starts with the time; the file's own date is a fallback."""
    m = re.search(r"([0-9a-f]{8})-([0-9a-f]{4})-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$", path.name)
    try:
        return int(m[1] + m[2], 16) / 1000 if m else path.stat().st_mtime
    except OSError:
        return 0


ADAPTER = Codex()
