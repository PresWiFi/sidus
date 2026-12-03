"""Changes the crontab of the user Sidus runs as: add a job, edit or remove a tracked job's line, or track an
existing line. System files (/etc/crontab, /etc/cron.d) are only read. Before each write the current crontab is
saved in <data>/agents/crontab-backups (the last 20 are kept)."""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from .. import schedules
from ..config import settings
from . import cron
from . import db as adb

BACKUPS = settings.data_dir / "agents" / "crontab-backups"
LOCKS = settings.data_dir / "agents" / "locks"
KEEP_BACKUPS = 20
MAX_LINE = 2000


def read() -> str:
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("cron isn't installed here, so Sidus can't schedule jobs.") from None
    if r.returncode == 0:
        return r.stdout
    if "no crontab" in (r.stderr or "").lower():
        return ""
    raise ValueError(f"Couldn't read the crontab: {(r.stderr or '').strip()[:200]}")


def write(text: str) -> None:
    old = read()
    BACKUPS.mkdir(parents=True, exist_ok=True)
    (BACKUPS / f"crontab-{time.time_ns():020d}").write_text(old)  # names sort by time
    for stale in sorted(BACKUPS.iterdir())[:-KEEP_BACKUPS]:
        stale.unlink(missing_ok=True)
    if text and not text.endswith("\n"):
        text += "\n"  # cron ignores a last line without a newline
    r = subprocess.run(["crontab", "-"], input=text, capture_output=True, text=True, timeout=5)
    cron.clear_cache()
    if r.returncode != 0:
        raise ValueError(f"cron refused the change: {(r.stderr or '').strip()[:300]}")


def _replace(old_line: str, new_line: str | None) -> None:
    """Swaps one line (matched as written) for another, or removes it. Fails if the line isn't there exactly once,
    which means the crontab changed since the page was loaded."""
    lines = read().splitlines()
    hits = [i for i, ln in enumerate(lines) if ln.strip() == old_line.strip()]
    if len(hits) != 1:
        raise ValueError("The crontab changed since this page loaded. Reload and try again.")
    if new_line is None:
        del lines[hits[0]]
    else:
        lines[hits[0]] = new_line
    write("\n".join(lines))


# ---------- building lines ----------

def schedule_expr(s: dict) -> str:
    """A schedule from the browser (as the Scheduled tasks form sends it, plus "minutes") as a cron expression."""
    kind = (s or {}).get("type")
    if kind == "minutes":
        n = s.get("every")
        if not isinstance(n, int) or n not in (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30):
            raise ValueError("Pick how many minutes between runs (1, 2, 3, 4, 5, 6, 10, 12, 15, 20 or 30).")
        return "* * * * *" if n == 1 else f"*/{n} * * * *"
    if kind == "reboot":
        return "@reboot"
    if kind == "once":
        raise ValueError("Cron jobs repeat. For a one-time run, use Run now.")
    return schedules.to_cron(schedules.clean_schedule(s))


def _check_command(command: str) -> str:
    command = (command or "").strip()
    if not command:
        raise ValueError("Enter the command to run.")
    if "\n" in command or "\r" in command:
        raise ValueError("The command must be one line.")
    if len(command) > MAX_LINE:
        raise ValueError("The command is too long.")
    return command


def _wrapper(name: str, cmd_path: str) -> str:
    lock = shutil.which("flock")
    prefix = ""
    if lock:  # skip a run while the previous one is still going, without recording it as a failure
        LOCKS.mkdir(parents=True, exist_ok=True)
        prefix = f"flock -n {shlex.quote(str(LOCKS / (name + '.lock')))} "
    return f"{prefix}{shlex.quote(cmd_path)} {name} --"


def new_line(name: str, expr: str, cwd: str, command: str, cmd_path: str) -> str:
    """cd into the folder, run under flock and sidus-run. Output goes to the Agents page, so cron gets none
    (cron would otherwise try to mail it)."""
    return f"{expr} cd {shlex.quote(cwd)} && {_wrapper(name, cmd_path)} {command} >/dev/null 2>&1"


def _split(line: str) -> tuple[str, str]:
    """(schedule, rest) of a crontab line."""
    if line.startswith("@"):
        sched, _, rest = line.partition(" ")
        return sched, rest.strip()
    f = line.split(None, 5)
    return " ".join(f[:5]), f[5] if len(f) > 5 else ""


# ---------- changes ----------

def _taken(name: str) -> bool:
    return any(j.agent == name for j in cron.jobs(0))


def add(name: str, schedule: dict, cwd: str, command: str, cmd_path: str) -> str:
    name = adb.check_name(name)
    if _taken(name):
        raise ValueError(f"A crontab line already runs {name}. Pick another name.")
    if not Path(cwd).is_dir():
        raise ValueError(f"Folder not found: {cwd}")
    line = new_line(name, schedule_expr(schedule), cwd, _check_command(command), cmd_path)
    text = read()
    write(text + ("" if not text or text.endswith("\n") else "\n") + line)
    return line


def _own_line(name: str, line: str) -> cron.Job:
    job = next((j for j in cron.jobs(0) if j.agent == name and j.line == line.strip()), None)
    if not job:
        raise ValueError("The crontab changed since this page loaded. Reload and try again.")
    if job.source != "crontab":
        raise ValueError(f"{name} runs from {job.source}, which Sidus only reads. Edit that file as root.")
    return job


def edit(name: str, line: str, schedule: dict | None, command: str | None) -> str:
    """New schedule and/or new command part (everything after the schedule) for an agent's line."""
    job = _own_line(name, line)
    sched, rest = _split(job.line)
    if schedule is not None:
        sched = schedule_expr(schedule)
    if command is not None:
        rest = _check_command(command)
        w = cron._WRAP.search(rest)
        if not w or w.group(1) != name:
            raise ValueError(f"The command must still run through sidus-run {name}, or the page loses track of it.")
    updated = f"{sched} {rest}"
    if updated != job.line:
        _replace(job.line, updated)
    return updated


def remove(name: str, line: str) -> None:
    _replace(_own_line(name, line).line, None)


def track(line: str, name: str, suggest) -> str:
    """Puts an untracked line of the user's crontab under sidus-run with the given name."""
    name = adb.check_name(name)
    job = next((j for j in cron.jobs(0) if j.line == line.strip() and not j.agent), None)
    if not job:
        raise ValueError("The crontab changed since this page loaded. Reload and try again.")
    if job.source != "crontab":
        raise ValueError(f"That job is in {job.source}, which Sidus only reads. Edit that file as root.")
    if _taken(name):
        raise ValueError(f"A crontab line already runs {name}. Pick another name.")
    updated = suggest(job, name)
    _replace(job.line, updated)
    return updated
