"""The project manager's chat on a CLI whose own screen and logs Sidus doesn't read. A script runs in the tab in its place:
opencode_run.py keeps one OpenCode server running, turn_run.py starts a CLI once for each message. This is Sidus's side of
it: the folder both share, <data>/pm/chats/<conversation>."""
from __future__ import annotations

import json
import re
import shutil
import sys
import uuid
from pathlib import Path

from .. import safe_open
from . import turn_run
from .adapters.base import Adapter, Launch, PMChat, Started, processes

LOG_MAX = 32_000_000   # bytes read of a conversation; the chat's sandbox can write to it
ROLES = {"user", "assistant", "tool", "note"}


def folder(conversation: str) -> Path | None:
    from ..config import settings
    if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", conversation or ""):
        return None
    return settings.data_dir / "pm" / "chats" / conversation


def prepare(chat: PMChat, run: dict) -> Path:
    """The conversation's folder, with what turn_run.py reads in conf/. The chat's sandbox can write in the folder, but
    not in conf/."""
    chat.conversation = chat.resume or str(uuid.uuid4())
    where = folder(chat.conversation)
    if not where:
        raise ValueError("That chat can't be continued on this platform.")
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    conf = where / "conf"
    if conf.is_symlink():
        conf.unlink()
    shutil.rmtree(conf, ignore_errors=True)
    conf.mkdir(mode=0o700)
    (where / "status.json").unlink(missing_ok=True)   # of the tab before
    _write(conf / "run.json", json.dumps({**run, "cwd": chat.cwd}))
    if chat.box:
        chat.box.rw(where)
        chat.box.ro(conf)
    return where


def _write(path: Path, text: str) -> None:
    path.touch(mode=0o600)
    path.write_text(text, encoding="utf-8")


def log(conversation: str) -> Path | None:
    """The conversation's log, if anything was said in it."""
    where = folder(conversation)
    path = where / "history.jsonl" if where else None
    try:
        return path if path and not path.is_symlink() and path.is_file() and path.stat().st_size else None
    except OSError:
        return None


def _rows(conversation: str) -> list[dict]:
    if not (path := log(conversation)):
        return []
    try:
        lines = safe_open.read_in(path.parent, path, LOG_MAX).decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for raw in lines:
        try:
            x = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(x, dict):
            out.append(x)
    return out


def _text(value) -> str | None:
    return value if isinstance(value, str) and safe_open.utf8(value) else None


def items(conversation: str, limit: int) -> list[dict]:
    """Display items like sessions.transcript()."""
    out = []
    for x in _rows(conversation):
        role = x.get("role")
        if role not in ROLES:
            continue
        item = {"role": role, "ts": _text(x.get("ts"))}
        if role == "tool":
            item.update({k: _text(x.get(k)) or "" for k in ("name", "summary", "input", "result")}, error=bool(x.get("error")))
            if isinstance(x.get("answers"), list):   # to a question
                item["answers"] = [{k: _text(a.get(k)) or "" for k in ("q", "a")} for a in x["answers"][:50] if isinstance(a, dict)]
        else:
            item["text"] = _text(x.get("text")) or ""
        if role == "assistant":
            item["model"] = _text(x.get("model"))
        out.append(item)
    return out[-limit:]


def usage(conversation: str) -> dict | None:
    tokens, cost = 0, None
    for x in _rows(conversation):
        if x.get("role") != "usage":
            continue
        t, c = x.get("tokens"), x.get("cost_usd")
        tokens += t if type(t) is int and 0 < t < 1 << 40 else 0
        if type(c) in (int, float) and 0 <= c < 1e6:
            cost = (cost or 0) + c
    return {"tokens": tokens, "cost_usd": cost} if tokens or cost else None


class TurnAdapter(Adapter):
    """An adapter whose project manager's chat goes through a script in the tab."""
    pm_script = turn_run.__file__

    def pm_command(self, launch: Launch) -> Started:
        from .. import tmux
        if launch.fork:
            raise tmux.TmuxError(f"A chat on {self.label} can't be forked.")
        conf = folder(launch.pm.conversation) / "conf"
        run = json.loads((conf / "run.json").read_text(encoding="utf-8"))
        _write(conf / "system.md", launch.pm.system)
        if launch.prompt:
            _write(conf / "first.txt", launch.prompt)
            run["first"] = uuid.uuid4().hex   # sent once, also when the tab's command runs again
        _write(conf / "run.json", json.dumps(run))
        command = tmux.cli_command(sys.executable, ["-I", self.pm_script, str(conf.parent)], self.label, launch.box,
                                   launch.extra_env)
        return Started(command, conversation=launch.pm.conversation, remember={"limited": launch.pm.limited})

    def live(self, session: dict, pane_pid: int, scan: dict) -> None:
        import psutil
        where = folder(session["claude_id"] or "")
        if not where:
            return
        for p in processes(pane_pid, scan):
            try:
                if self.pm_script not in p.cmdline()[:4]:   # not the shell or bwrap, which have it further on
                    continue
            except psutil.Error:
                continue
            try:
                said = json.loads(safe_open.read_in(where, where / "status.json", 1000))["status"]
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                said = ""
            session["claude"] = {"status": said if said in ("busy", "idle", "waiting") else "starting", "name": None, "pid": p.pid}
            if said == "waiting":
                session["asking"], session["screen_status"] = True, "waiting"   # a question or a permission request
            return

    def pm_can_resume(self, conversation: str, boxed: bool) -> bool:
        return folder(conversation) is not None

    def chat_file(self, conversation: str) -> Path | None:
        return log(conversation)

    def chat_items(self, conversation: str, limit: int) -> list[dict]:
        return items(conversation, limit)

    def chat_usage(self, conversation: str) -> dict | None:
        return usage(conversation)
