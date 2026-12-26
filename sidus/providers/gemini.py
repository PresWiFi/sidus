"""Google's Antigravity CLI (`agy`), which runs Gemini workers on the owner's Google account.

The owner installs it and signs in themselves. Sidus only starts the unmodified program: the terms forbid using its
sign-in anywhere else, so nothing here or in the adapter opens the token file."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..config import settings
from .pty_run import clean_env

ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}   # an update would swap the program under running workers
INSTALL = "Gemini needs Google's Antigravity CLI (agy), and it isn't installed. Install it, or set SIDUS_AGY_CMD."
SIGN_IN = "Gemini isn't signed in. Run `agy login --no-browser` in a terminal, as the user Sidus runs as."


def binary() -> str | None:
    """SIDUS_AGY_CMD, else an agy on PATH or where its installer puts it."""
    return shutil.which(settings.agy_cmd) or (
        shutil.which(Path.home() / ".local/bin/agy") if settings.agy_cmd == "agy" else None)


def token_file() -> Path:
    """Where agy keeps its sign-in on a machine without a keyring."""
    return settings.gemini_home / "antigravity-cli" / "antigravity-oauth-token-unified"


def problem() -> str | None:
    """Why no Gemini worker can start, or None."""
    exe = binary()
    if not exe:
        return INSTALL
    try:
        code = subprocess.run([exe, "login", "--status"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                              env=clean_env(ENV), start_new_session=True).returncode
    except subprocess.TimeoutExpired:
        code = 0   # Google is slow to answer: the task itself will tell
    except OSError as e:
        return f"The Antigravity CLI (agy) doesn't start: {e.strerror or e}."
    if code:
        return SIGN_IN
    if not token_file().is_file() or not os.access(token_file(), os.R_OK):
        return (f"agy is signed in, but not with a file Sidus can give a worker ({token_file()}). A sign-in in the system "
                "keyring or an API key doesn't work for workers.")
    return None


def status() -> dict:
    exe = binary()
    why = problem() if exe else INSTALL
    return {"installed": bool(exe), "linked": not why, "error": why, "folder": str(settings.gemini_home)}
