"""Questions and permission requests from Claude Code, as data the chat page can show and answer.

Every Claude session Sidus starts gets two hooks (hook_settings): PreToolUse on AskUserQuestion and
PermissionRequest on everything. ask_hook.py leaves each request in <data>/asks and waits; the functions here
list them and write the answer. Leaving a request to the terminal is also an answer (an empty one)."""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

from .config import settings

HOOK = Path(__file__).with_name("ask_hook.py")
TIMEOUT = 7 * 86400   # seconds Claude Code lets the hook wait; after that its own prompt shows
TERMINAL = "\n"       # an empty answer: use Claude Code's own prompt


def folder() -> Path:
    return settings.data_dir / "asks"


def hook_settings() -> dict:
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(HOOK))} {shlex.quote(str(folder()))}"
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


def with_hooks(args: list[str]) -> list[str]:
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
    return [*rest, "--settings", json.dumps(_merge(merged, hook_settings())), *args[end:]]


def _alive(pid) -> bool:
    try:
        return b"ask_hook.py" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return False


def pending() -> dict[str, list[dict]]:
    """Open requests by conversation ID, oldest first. Ones whose hook is gone are deleted."""
    out: dict[str, list[dict]] = {}
    try:
        files = list(folder().glob("*.json"))
    except OSError:
        return out
    for p in files:
        try:
            a = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(a, dict) or not _alive(a.get("pid")):
            for dead in (p, p.with_suffix(".answer")):
                dead.unlink(missing_ok=True)
            continue
        if p.with_suffix(".answer").exists():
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


def _write(a: dict, text: str) -> None:
    p = folder() / f"{a['id']}.answer"
    tmp = p.with_suffix(".answer-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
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
