"""Reads the crontab of the user Sidus runs as (and /etc/cron.d, /etc/crontab) to find jobs and their schedules."""
from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..schedules import DAYS, next_cron
from .db import NAME_RE, RESERVED

MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
          "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
SYSTEM_FILES = [Path("/etc/crontab")]
SYSTEM_DIR = Path("/etc/cron.d")
CACHE_SECONDS = 30
_WRAP = re.compile(r"(?:^|[\s;&|/])sidus-run\s+(?:--\s+)?(\S+)")


@dataclass
class Job:
    schedule: str          # 5-field cron expression, or "@reboot"
    command: str           # the command part of the line, as cron runs it with /bin/sh
    source: str            # "crontab" or the file it came from
    user: str | None = None
    agent: str | None = None   # set when the line runs `sidus-run <agent>`
    env: dict = field(default_factory=dict)  # VAR=value lines above it
    line: str = ""         # the whole line as written (stripped), to find it again when editing the crontab

    def describe(self) -> str:
        return describe(self.schedule)

    def next_run(self, now: float | None = None) -> float | None:
        if self.schedule.startswith("@"):
            return None
        try:
            return next_cron(self.schedule, dt.datetime.fromtimestamp(now or time.time())).timestamp()
        except ValueError:
            return None

    def view(self) -> dict:
        return {"schedule": self.schedule, "summary": self.describe(), "command": self.command, "source": self.source,
                "user": self.user, "agent": self.agent, "next_run": self.next_run(), "line": self.line,
                "editable": self.source == "crontab"}


def parse(text: str, source: str, system: bool = False) -> list[Job]:
    """Jobs in one crontab file. System files (/etc/crontab, /etc/cron.d) have a user field after the schedule."""
    jobs: list[Job] = []
    env: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if m and not line.startswith("@"):
            env[m.group(1)] = m.group(2).strip().strip("'\"")
            continue
        parts = line.split(None, 1)
        if parts[0].startswith("@"):
            schedule = MACROS.get(parts[0], parts[0] if parts[0] == "@reboot" else None)
            rest = parts[1] if len(parts) > 1 else ""
        else:
            fields = line.split(None, 5)
            if len(fields) < 6:
                continue
            schedule, rest = " ".join(fields[:5]), fields[5]
        if schedule is None or not rest:
            continue
        user = None
        if system:
            bits = rest.split(None, 1)
            if len(bits) < 2:
                continue
            user, rest = bits
        job = Job(schedule=schedule, command=rest, source=source, user=user, env=dict(env), line=line)
        w = _WRAP.search(rest)
        if w and w.group(1) not in RESERVED and NAME_RE.fullmatch(w.group(1)):
            job.agent = w.group(1)
        jobs.append(job)
    return jobs


_cache: tuple[float, list[Job]] = (0.0, [])
_lock = threading.Lock()


def jobs(max_age: float = CACHE_SECONDS) -> list[Job]:
    global _cache
    with _lock:
        if time.time() - _cache[0] < max_age:
            return _cache[1]
        found: list[Job] = []
        try:
            r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                found += parse(r.stdout, "crontab")
        except (OSError, subprocess.SubprocessError):
            pass  # no cron installed (e.g. a slim container)
        files = list(SYSTEM_FILES)
        if SYSTEM_DIR.is_dir():
            files += sorted(p for p in SYSTEM_DIR.iterdir() if p.is_file() and not p.name.startswith("."))
        for p in files:
            try:
                found += parse(p.read_text(errors="replace"), str(p), system=True)
            except OSError:
                pass
        _cache = (time.time(), found)
        return found


def clear_cache() -> None:
    global _cache
    _cache = (0.0, [])


def for_agent(name: str) -> Job | None:
    return next((j for j in jobs() if j.agent == name), None)


# ---------- describing schedules ----------

def _num(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def describe(expr: str) -> str:
    """Plain words for the common cron shapes; the expression itself otherwise."""
    if expr == "@reboot":
        return "At startup"
    parts = expr.split()
    if len(parts) != 5:
        return expr
    mi, h, dom, mon, dow = parts
    if mon != "*" or dom != "*":
        return f"Cron: {expr}"
    days = ""
    if dow != "*":
        if re.fullmatch(r"[0-7](,[0-7])*", dow):
            ds = sorted({int(d) % 7 for d in dow.split(",")})
            days = "weekdays" if ds == [1, 2, 3, 4, 5] else "weekends" if ds == [0, 6] else ", ".join(DAYS[d] for d in ds)
        elif dow == "1-5":
            days = "weekdays"
        else:
            return f"Cron: {expr}"
    m = re.fullmatch(r"\*/(\d+)", mi)
    if m and h == "*" and not days:
        n = int(m.group(1))
        return "Every minute" if n == 1 else f"Every {n} min"
    if mi == "*" and h == "*" and not days:
        return "Every minute"
    if _num(mi) is not None and h == "*" and not days:
        return f"Every hour at :{int(mi):02d}"
    m = re.fullmatch(r"\*/(\d+)", h)
    if _num(mi) is not None and m and not days:
        return f"Every {m.group(1)} hours at :{int(mi):02d}"
    if _num(mi) is not None and re.fullmatch(r"\d+(,\d+)*", h):
        times = ", ".join(f"{int(x):02d}:{int(mi):02d}" for x in h.split(","))
        return f"{'Every ' + days if days else 'Every day'} at {times}"
    return f"Cron: {expr}"


# ---------- running a job now ----------

def _clean_env(job_env: dict) -> dict:
    """The environment cron would give the job, not Sidus's own (which holds its settings and secrets)."""
    keep = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ") if k in os.environ}
    # Cron's own default PATH, so a line that works from Run now also works on schedule.
    return {"PATH": "/usr/bin:/bin", "SHELL": "/bin/sh",
            **keep, **job_env}


def start(command: str, job_env: dict | None = None, cwd: str | None = None) -> int:
    """Starts a job's command the way cron would (/bin/sh -c, in the home folder), detached from Sidus.
    sidus-run sees SIDUS_TRIGGER=manual, so it runs even when the agent is paused. Returns the pid."""
    env = _clean_env(job_env or {})
    env["SIDUS_TRIGGER"] = "manual"
    proc = subprocess.Popen(["/bin/sh", "-c", command], cwd=cwd or env.get("HOME") or "/", env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it so it doesn't linger as a zombie
    return proc.pid


def wrapped_command(name: str, cwd: str, command: str, shim: str) -> str:
    """For an agent that isn't in any crontab (it ran by hand): run its last command again under sidus-run.
    `command` is stored already shell-quoted (shlex.join), so it goes in as written."""
    return f"cd {shlex.quote(cwd)} && {shlex.quote(shim)} {shlex.quote(name)} -- {command}"
