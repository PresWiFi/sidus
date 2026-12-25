"""Claude Code hook that hands a question or a permission request to Sidus and waits for the answer.

Claude Code runs it as `python ask_hook.py <folder>` (see asks.hook_settings). It writes <folder>/<id>.json, waits
for <folder>/<id>.answer, prints that as the hook's output and exits. Printing nothing leaves the decision to
Claude Code's own prompt in the terminal. Files instead of HTTP, so a question survives a Sidus restart.

Standard library only, and no imports from Sidus: it starts for every question."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time
import uuid


GONE_AFTER = 0.6   # seconds without a prompt on screen before a permission request counts as settled


def status_file() -> str | None:
    """Claude Code's own status file (<config>/sessions/<pid>.json), found by walking up from this process."""
    root = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "sessions")
    pid = os.getppid()
    for _ in range(6):
        path = os.path.join(root, f"{pid}.json")
        if os.path.exists(path):
            return path
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                pid = int(fh.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if pid <= 1:
            return None
    return None


class Prompt:
    """Claude Code shows its own prompt next to a permission hook, and leaves the hook running when the person
    answers there. Its status goes from waiting to something else at that point."""

    def __init__(self, path: str | None) -> None:
        self.path, self.seen, self.left = path, False, None

    def settled(self) -> bool:
        if not self.path:
            return False
        try:
            with open(self.path, encoding="utf-8") as fh:
                waiting = json.load(fh).get("status") == "waiting"
        except (OSError, ValueError):
            return False      # being rewritten
        if waiting:
            self.seen, self.left = True, None
        elif self.seen:
            self.left = self.left or time.monotonic()
            return time.monotonic() - self.left >= GONE_AFTER
        return False


def main() -> None:
    folder = sys.argv[1]
    data = json.load(sys.stdin)
    permission = data.get("hook_event_name") == "PermissionRequest"
    if permission and data.get("tool_name") == "AskUserQuestion":
        return   # a question that was left to the terminal
    prompt = Prompt(status_file() if permission else None)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    base = os.path.join(folder, uuid.uuid4().hex)
    ask, answer, parent = base + ".json", base + ".answer", os.getppid()

    def clean(*_):
        for p in (ask, answer, base + ".tmp"):
            try:
                os.remove(p)
            except OSError:
                pass

    def stop(*_):
        clean()
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    out = ""
    held = open(base + ".tmp", "w", encoding="utf-8")   # locked until this process ends, which shows Sidus that it is
    try:                                                # still there. Its pid says nothing outside a sandbox.
        fcntl.flock(held, fcntl.LOCK_EX)
        json.dump({"id": os.path.basename(base), "pid": os.getpid(), "created": time.time(),
                   "session": data.get("session_id"), "event": data.get("hook_event_name"),
                   "tool": data.get("tool_name"), "input": data.get("tool_input") or {},
                   "suggestions": data.get("permission_suggestions") or [], "cwd": data.get("cwd")}, held)
        held.flush()
        os.chmod(base + ".tmp", 0o600)
        os.rename(base + ".tmp", ask)
        while os.getppid() == parent:      # stop when Claude Code goes away
            if os.path.exists(answer):     # renamed into place, so it's complete
                with open(answer, encoding="utf-8") as fh:
                    out = fh.read()
                break
            if prompt.settled():
                break
            time.sleep(0.15)
    finally:
        clean()
    if out.strip():
        print(out)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - never block Claude Code; its own prompt takes over
        print(f"sidus ask hook: {e}", file=sys.stderr)
