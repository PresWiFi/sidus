"""Keeps the Claude sign-in alive. Boxed workers and the boxed project manager get only the short-lived access token, and only Claude Code can renew
it: it does so when it runs with one that is about to run out. So Sidus runs it then, outside the sandbox, with the
smallest prompt there is and no tools. Nothing here reads or passes on the refresh token."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass

from ..config import settings
from ..notify.telegram import scrub
from ..providers.pty_run import clean_env
from . import adapters, manager_box, sandbox

RENEW_BEFORE = 5 * 60    # Claude Code itself renews a token with less than this left, and not earlier
RETRY, RETRY_MAX = 60, 60 * 60
TIMEOUT = 120
COMMAND = ["-p", "Reply with OK.", "--model", "haiku", "--tools", "", "--safe-mode", "--strict-mcp-config",
           "--no-session-persistence"]
# Any of these would be used instead of the sign-in, and then nothing is renewed.
OTHER_LOGINS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


@dataclass
class State:
    busy: bool = False       # a renewal is running
    fails: int = 0
    next: float = 0          # no new try before this
    told: bool = False


def run_claude() -> str:
    """"" if the CLI ran, else why not. Whether it renewed the token shows in the credentials file."""
    env = clean_env({"CLAUDE_CONFIG_DIR": str(settings.claude_dir)})
    for name in OTHER_LOGINS:
        env.pop(name, None)
    try:
        r = subprocess.run([settings.claude_cmd, *COMMAND], capture_output=True, text=True, errors="replace",
                           stdin=subprocess.DEVNULL, timeout=TIMEOUT, env=env, cwd=settings.data_dir)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Claude Code didn't run ({type(e).__name__})"
    return "" if not r.returncode else scrub((r.stderr or r.stdout).strip())[-200:] or f"it ended with code {r.returncode}"


def tick(r, now: float) -> None:
    """Start a renewal when the token is about to run out. Not on the runner's thread: it takes seconds."""
    s, claude = r.sign_in, adapters.get("claude")
    until = claude.sign_in().get("expiresAt")
    if not (sandbox.enabled() or manager_box.wanted(r.d)) or s.busy or not until:
        return
    until /= 1000
    if until - now > RENEW_BEFORE:
        s.fails, s.next, s.told = 0, 0, False
        return
    if now < s.next:
        return
    s.busy, s.next, s.fails = True, now + min(RETRY_MAX, RETRY * 2 ** s.fails), s.fails + 1

    def job() -> None:
        try:
            why = r.renew()
            if (claude.sign_in().get("expiresAt") or 0) / 1000 > until:
                r.d.log("agent", "Sidus renewed the Claude sign-in")
                return
            if until <= now and not s.told:
                s.told = True
                text = f"Claude workers can't start until it is. {why or 'Claude Code ran, but the token stayed the same.'}"
                r.d.log("agent", f"Sidus couldn't renew the Claude sign-in. {text}")
                r.notify("Warning: the Claude sign-in wasn't renewed", f"{text}\nLink Claude again in Settings.")
        finally:
            s.busy = False
    r.spawn(job)
