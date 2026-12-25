"""host_status for the project manager: how the Sidus service is doing. Read-only, and it takes no arguments.

Log lines can hold anything, so on top of the usual patterns the value of every environment variable, Sidus's own token
files, the setup code and query strings (sign-in codes) are taken out."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .. import __version__
from ..config import env
from ..notify.telegram import scrub, token_path
from . import deploy, deploy_request, policy

LINES = 60
LINE_MAX = 400
HIDDEN = "[hidden]"
STATE = ("ActiveState", "SubState", "ActiveEnterTimestamp", "NRestarts")
# Values that say nothing and are part of ordinary words and paths.
PLAIN = {"HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "LANG", "LC_ALL", "TERM", "TZ"}
ASSIGNED = re.compile(r"""\b([A-Z][A-Z0-9_]{2,})=("[^"]*"|'[^']*'|\S+)""")
SETUP_CODE = re.compile(r"\b[A-Z0-9]{4}(-[A-Z0-9]{4}){2}\b")
QUERY = re.compile(r"\?[^\s\"']+=[^\s\"']*")


def _secrets(data_dir: Path) -> list[str]:
    out = {v for k, v in os.environ.items() if k not in PLAIN}
    for p in (data_dir / "manager-token", data_dir / "pm-token", token_path(data_dir)):
        try:
            out.add(p.read_text().strip())
        except OSError:
            pass
    return sorted((v for v in out if len(v) >= 4), key=len, reverse=True)   # the longest first: one can hold another


def clean(text: str, data_dir: Path) -> str:
    for v in _secrets(data_dir):
        text = text.replace(v, HIDDEN)
    text = ASSIGNED.sub(rf"\1={HIDDEN}", text)
    text = SETUP_CODE.sub(HIDDEN, text)
    return scrub(QUERY.sub(f"?{HIDDEN}", text))


def _run(*cmd: str) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"{cmd[0]} isn't available ({type(e).__name__})")
    if r.returncode:
        raise ValueError(f"{cmd[0]} failed with code {r.returncode}")
    return r.stdout


def status(d, run=_run) -> dict:
    data = Path(d.path).resolve().parent
    unit = env("DEPLOY_SERVICE") or "sidus"
    try:
        shown = dict(x.split("=", 1) for x in run("systemctl", "show", unit, f"--property={','.join(STATE)}").splitlines()
                     if "=" in x)
        service: dict | str = {k: shown[k] for k in STATE if k in shown}
    except ValueError as e:
        service = f"unknown: {e}"
    try:
        text = clean(run("journalctl", "-u", unit, "-n", str(LINES), "--no-pager", "-o", "short-iso"), data)
        log = [x[:LINE_MAX] for x in text.splitlines()]
    except ValueError as e:
        log = [f"unknown: {e}"]
    last, waits = policy.view(d)["last_deploy"], d.get_meta(deploy_request.KEY)
    if last and last["detail"]:
        last["detail"] = clean(last["detail"], data)
    return {"service": service, "live_version": __version__, "installed_version": deploy.version_of(Path(policy.install_dir())),
            "last_deploy": last, "paused": d.limits()["paused"],
            "deploy_request": {"version": waits["version"], "commit": waits["commit"][:7], "state": "waits for the owner"}
            if waits else None, "log": log}
