"""Questions and permission requests from Claude Code, as data the chat page can show and answer.

Every Claude session Sidus starts gets two hooks (hook_settings): PreToolUse on AskUserQuestion and
PermissionRequest on everything. ask_hook.py leaves each request in <data>/asks and waits; the functions here
list them and write the answer. Leaving a request to the terminal is also an answer (an empty one).

The project manager's sandbox has <data>/asks/pm instead and can write anything in there: links, other chats' ids,
broken files. So those requests are read and answered with care, and only ever shown in its own chat."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import stat
import sys
import uuid
from pathlib import Path

from .config import settings

HOOK = Path(__file__).with_name("ask_hook.py")
TIMEOUT = 7 * 86400   # seconds Claude Code lets the hook wait; after that its own prompt shows
MANAGER_STATES = "manager-box"   # the state folders of the project manager's sandbox are in <data>/pm/<this>
BOXED_MAX, BOXED_BYTES = 50, 1_000_000   # requests looked at, and the size of one
BOXED_DEPTH, BOXED_VALUES = 32, 10_000   # and how deeply one is nested, and how many values it holds
TERMINAL = "\n"       # an empty answer: use Claude Code's own prompt


def folder() -> Path:
    return settings.data_dir / "asks"


def boxed_folder() -> Path:
    return folder() / "pm"


def hook_settings(where: Path | None = None) -> dict:
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(HOOK))} {shlex.quote(str(where or folder()))}"
    hook = {"type": "command", "command": cmd, "timeout": TIMEOUT, "statusMessage": "Waiting for your answer in Sidus"}
    return {"hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [hook]}],
                      "PermissionRequest": [{"matcher": "*", "hooks": [hook]}]}}


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + v
        else:
            out[k] = v
    return out


def with_hooks(args: list[str], where: Path | None = None) -> list[str]:
    """Claude arguments with Sidus's hooks added. Claude Code only uses one --settings, so any already there
    (files or inline JSON) are merged into it. One that can't be read is left alone, without the hooks."""
    rest, merged, i = [], {}, 0
    end = args.index("--") if "--" in args else len(args)
    while i < end:
        a = args[i]
        if a == "--settings" and i + 1 < end:
            value, i = args[i + 1], i + 2
        elif a.startswith("--settings="):
            value, i = a.split("=", 1)[1], i + 1
        else:
            rest.append(a)
            i += 1
            continue
        try:
            text = value if value.lstrip().startswith("{") else Path(value).expanduser().read_text(encoding="utf-8")
            part = json.loads(text)
        except (OSError, ValueError):
            return args
        if not isinstance(part, dict):
            return args
        merged = _merge(merged, part)
    return [*rest, "--settings", json.dumps(_merge(merged, hook_settings(where))), *args[end:]]


def _alive(pid) -> bool:
    try:
        return b"ask_hook.py" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return False


def is_manager_box(state: str | None) -> bool:
    return bool(state) and Path(state).parent.name == MANAGER_STATES


def _small(value) -> bool:
    """Whether it can be handled without running out of stack or time further on."""
    todo, seen = [(value, 1)], 0
    while todo:
        v, depth = todo.pop()
        seen += 1
        if depth > BOXED_DEPTH or seen > BOXED_VALUES:
            return False
        if isinstance(v, (dict, list)):
            todo += [(x, depth + 1) for x in (v.values() if isinstance(v, dict) else v)]
    return True


def _read_boxed(p: Path) -> dict | None:
    """A request from the sandbox, or None if its hook is gone or it isn't one."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > BOXED_BYTES:   # checked first: fdopen raises on a folder
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None   # the hook holds a lock on it for as long as it runs
        except OSError:
            pass
        try:
            a = json.loads(f.read(BOXED_BYTES))
            if not _small(a):
                return None
            json.dumps(a, ensure_ascii=False, allow_nan=False).encode()   # the chat page is sent this
        except (OSError, ValueError, RecursionError):
            return None
    if not isinstance(a, dict) or a.get("id") != p.stem or not re.fullmatch(r"[0-9a-f]{32}", p.stem):
        return None
    kinds = {"input": dict, "suggestions": list, "created": (int, float), "event": str, "tool": str}
    if not all(isinstance(a.get(k), v) for k, v in kinds.items()):
        return None
    questions = a["input"].get("questions") or []
    if not isinstance(questions, list) or not all(isinstance(q, dict) and isinstance(q.get("question"), str) for q in questions):
        return None
    return a


def _boxed() -> list[dict]:
    from . import tmux
    try:
        files = sorted(boxed_folder().glob("*.json"))[:BOXED_MAX]
    except OSError:
        return []
    if not files:
        return []
    try:
        tabs = {s["name"]: s["claude_id"] for s in tmux.list_sessions(with_live=False)
                if is_manager_box(s["launch"].get("box")) and s["claude_id"]}
    except tmux.TmuxError:
        return []
    out = []
    for p in files:
        if a := _read_boxed(p):
            if a.get("session") not in tabs.values():
                a["session"] = tabs.get("pm")
            if a["session"]:
                out.append(a | {"boxed": True})
            continue
        for dead in (p, p.with_suffix(".answer")):
            try:
                dead.unlink(missing_ok=True)
            except OSError:
                pass
    return out


def pending() -> dict[str, list[dict]]:
    """Open requests by conversation ID, oldest first. Ones whose hook is gone are deleted."""
    out: dict[str, list[dict]] = {}
    try:
        files = list(folder().glob("*.json"))
    except OSError:
        return out
    found = _boxed()
    for p in files:
        try:
            a = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(a, dict) or not _alive(a.get("pid")):
            for dead in (p, p.with_suffix(".answer")):
                dead.unlink(missing_ok=True)
            continue
        found.append(a | {"boxed": False})
    for a in found:
        if os.path.lexists(_answer(a)):
            continue   # answered; the hook is about to pick it up
        a["kind"] = "question" if a.get("event") == "PreToolUse" else "permission"
        out.setdefault(a.get("session") or "", []).append(a)
    for items in out.values():
        items.sort(key=lambda a: a.get("created") or 0)
    return out


def get(ask_id: str) -> dict:
    if re.fullmatch(r"[0-9a-f]{32}", ask_id or ""):
        for items in pending().values():
            for a in items:
                if a["id"] == ask_id:
                    return a
    raise KeyError(ask_id)


def _answer(a: dict) -> Path:
    return (boxed_folder() if a["boxed"] else folder()) / f"{a['id']}.answer"


def _write(a: dict, text: str) -> None:
    p = _answer(a)
    tmp = p.with_name(uuid.uuid4().hex)   # a new file, never one or a link that is there already
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.rename(tmp, p)


def _pre_tool(**fields) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **fields}})


def answer_question(a: dict, answers: dict[str, str]) -> None:
    """`answers` maps each question's text to the chosen label(s), or to the person's own words."""
    if a["kind"] != "question":
        raise ValueError("That isn't a question")
    asked = [q.get("question") for q in a["input"].get("questions") or []]
    clean = {q: str(answers[q]).strip()[:20_000] for q in asked if str(answers.get(q) or "").strip()}
    if len(clean) != len(asked):
        raise ValueError("Answer every question first")
    _write(a, _pre_tool(permissionDecision="allow", updatedInput={**a["input"], "answers": clean}))


def reply(a: dict, text: str) -> None:
    """Answer a whole question card with a message instead of its options."""
    questions = a["input"].get("questions") or []
    if len(questions) == 1:
        return answer_question(a, {questions[0].get("question"): text})
    _write(a, _pre_tool(permissionDecision="deny",
                        permissionDecisionReason=f"The user answered with a message instead of the options: {text}"))


def decide(a: dict, allow: bool, suggestion: int | None = None, message: str = "") -> None:
    """Allow or deny a permission request. `suggestion` also applies one of Claude Code's "always" options."""
    if a["kind"] != "permission":
        raise ValueError("That isn't a permission request")
    if allow:
        d: dict = {"behavior": "allow"}
        if suggestion is not None:
            if not 0 <= suggestion < len(a["suggestions"]):
                raise ValueError("No such option")
            d["updatedPermissions"] = [a["suggestions"][suggestion]]
    else:
        why = message.strip()
        d = {"behavior": "deny", "message": f"The user declined this in Sidus and typed this message to you: {why}" if why
             else "The user declined this. Ask what to do instead."}
    _write(a, json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": d}}))


def to_terminal(a: dict) -> None:
    _write(a, TERMINAL)
