"""Swaps the installed Sidus code, restarts the service and checks that it came back. If it didn't, the previous code
is put back.

policy.py runs a copy of this file in its own systemd unit, so neither the restart nor the new code can stop it:

    python3 deploy.py job.json

Each deploy also leaves a copy next to the install, with what it needs in a .json of the same name:

    python3 /opt/sidus.rollback.py           put the last deploy's backup back
    python3 /opt/sidus.rollback.py repair    clean up after a deploy that was cut off

Standard library only, and nothing from Sidus: the result goes straight into pm.db and notify.db, so it is recorded
whichever version ends up running. The virtual environment isn't touched."""
from __future__ import annotations

import ctypes
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HEALTH_SECONDS = 90
KEEP = 5   # backups, and job folders


def version_in(text: str) -> str:
    m = re.search(r'__version__\s*=\s*["\']([\w.+-]+)["\']', text)
    return m[1] if m else "unknown"


def version_of(root: Path) -> str:
    try:
        return version_in((root / "sidus" / "__init__.py").read_text())
    except OSError:
        return "unknown"


def exchange(a: Path, b: Path) -> None:
    """Swap two folders in one step, so there is never a moment without either."""
    libc = ctypes.CDLL(None, use_errno=True)
    at_cwd, rename_exchange = -100, 2
    if hasattr(libc, "renameat2") and not libc.renameat2(at_cwd, os.fsencode(a), at_cwd, os.fsencode(b), rename_exchange):
        return
    # The file system can't. repair() puts things right if this is cut off.
    old = b.with_name(f"{b.name}.old")
    shutil.rmtree(old, ignore_errors=True)
    b.rename(old)
    a.rename(b)
    old.rename(a)


def swap(source: Path, target: Path, job: dict) -> None:
    """Replace the installed package with the one in `source`."""
    new, live = target / "sidus.new", target / "sidus"
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(source / "sidus", new, ignore=shutil.ignore_patterns("__pycache__"))
    if live.exists():
        exchange(new, live)
        shutil.rmtree(new, ignore_errors=True)
    else:
        new.rename(live)
    Path(job["version_file"]).write_text(version_of(target) + "\n")


def _partial(target: Path) -> Path:
    return target.with_name(f"{target.name}.partial-backup")


def repair(target: Path) -> bool:
    """Clean up what a cut-off deploy left. True if the package was missing and is back."""
    live, old, new = target / "sidus", target / "sidus.old", target / "sidus.new"
    restored = False
    if not live.exists() and old.is_dir():
        old.rename(live)
        restored = True
    if live.exists():
        for p in (old, new):
            shutil.rmtree(p, ignore_errors=True)
    shutil.rmtree(_partial(target), ignore_errors=True)
    return restored


def busy(data_dir: Path) -> bool:
    """Whether a deployer is at work right now."""
    try:
        with open(data_dir / "deploy" / "lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def record_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.rollback.json")


def _record(job: dict, keep: Path, old: str) -> None:
    """What the command-line rollback needs, and a copy of this file, outside the code that gets replaced."""
    target = Path(job["target"])
    record = record_path(target)
    shutil.copyfile(__file__, record.with_suffix(".py"))
    keys = ("target", "data_dir", "service", "url", "link", "version_file", "telegram_token", "task")
    tmp = record.with_suffix(".tmp")
    tmp.write_text(json.dumps({**{k: job[k] for k in keys}, "backup": str(keep), "old_version": old}))
    tmp.replace(record)


def _unrecord(target: Path, previous: bytes | None, broken: bool) -> None:
    """After a failed deploy, go back to the last good deploy's record, so the command-line rollback restores what the
    web one does. With no earlier record, this backup is kept only if the install couldn't be restored."""
    record = record_path(target)
    try:
        if previous is not None:
            tmp = record.with_suffix(".tmp")
            tmp.write_bytes(previous)
            tmp.replace(record)
        elif not broken:
            record.unlink(missing_ok=True)
    except OSError as e:
        print(f"Couldn't put the rollback record back: {e}", file=sys.stderr)


def _backup(target: Path, keep: Path) -> None:
    """Copy the install, without its virtual environment. A copy that fails part way is removed."""
    part = _partial(target)
    shutil.rmtree(part, ignore_errors=True)
    try:
        shutil.copytree(target, part, symlinks=True,
                        ignore=shutil.ignore_patterns(".venv", "__pycache__", "sidus.new", "sidus.old"))
        os.utime(part)   # copytree gives it the install's time; pruning goes by when it was made
        part.rename(keep)
    except BaseException:
        shutil.rmtree(part, ignore_errors=True)
        raise


def prune(target: Path, data_dir: Path) -> None:
    """Keep the last few backups and job folders. The one the Roll back link restores always stays."""
    held = None
    try:
        con = sqlite3.connect(data_dir / "pm.db", timeout=10)
        row = con.execute("SELECT value FROM meta WHERE key='last_backup'").fetchone()
        con.close()
        held = json.loads(row[0])["backup"] if row else None
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        pass
    backups = sorted((p for p in target.parent.glob(f"{target.name}.bak-*") if p.is_dir()), key=lambda p: p.stat().st_mtime)
    jobs = sorted((p for p in (data_dir / "deploy").glob("[0-9]*") if p.is_dir()), key=lambda p: int(p.name))
    for p in [*backups[:-KEEP], *jobs[:-KEEP]]:
        if str(p) != held:
            shutil.rmtree(p, ignore_errors=True)


def restart(job: dict) -> None:
    subprocess.run(["systemctl", "reset-failed", job["service"]], capture_output=True, timeout=30)
    subprocess.run(["systemctl", "restart", job["service"]], check=True, capture_output=True, timeout=120)


def check(job: dict) -> None:
    """One health check: the web server answers, pm.db reads, and the project manager's tick runs the expected version
    and has advanced since the restart."""
    with urllib.request.urlopen(job["url"] + "/api/auth/state", timeout=5) as r:  # noqa: S310 - our own server
        if "setup" not in json.loads(r.read()):
            raise ValueError("unexpected answer from /api/auth/state")
    con = sqlite3.connect(f"file:{Path(job['data_dir']) / 'pm.db'}?mode=ro", uri=True, timeout=5)
    try:
        row = con.execute("SELECT value FROM meta WHERE key='tick'").fetchone()
    finally:
        con.close()
    if not job["ticks"]:
        return   # restoring a version from before it was written
    tick = json.loads(row[0]) if row else None
    if not tick or tick["at"] <= job["restarted"]:
        raise ValueError("the project manager hasn't ticked since the restart")
    if tick["version"] != job["expect"]:
        raise ValueError(f"version {tick['version']} is running, not {job['expect']}")
    if tick["at"] <= job.setdefault("first_tick", tick["at"]):
        raise ValueError("the project manager's tick hasn't advanced")


def healthy(job: dict, probe=check, clock=time.monotonic, sleep=time.sleep) -> str:
    """"" once two checks in a row pass within the time, so a server that starts and dies doesn't count; else why."""
    end, good, why = clock() + HEALTH_SECONDS, 0, "no answer"
    while clock() < end:
        try:
            probe(job)
            good += 1
        except Exception as e:  # noqa: BLE001 - any failure is the answer
            good, why = 0, f"{type(e).__name__}: {e}"[:300]
        if good >= 2:
            return ""
        sleep(3)
    return why


def _has_tick(root: Path) -> bool:
    try:
        return 'set_meta("tick"' in (root / "sidus" / "pm" / "runner.py").read_text()
    except OSError:
        return False


def _start(job: dict, restart, healthy, ticks: bool) -> str:
    try:
        restart(job)
    except Exception as e:  # noqa: BLE001
        return f"restart failed: {e}"[:300]
    job.pop("first_tick", None)
    job.update(expect=version_of(Path(job["target"])), restarted=time.time(), ticks=ticks)
    return healthy(job)


def _put(con: sqlite3.Connection, key: str, value) -> None:
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def run(job: dict, restart=restart, healthy=healthy) -> dict:
    """Do the job ("deploy" or "rollback"). Returns the state that was saved."""
    target, work, data = Path(job["target"]), Path(job["work"]), Path(job["data_dir"])
    rollback = job["action"] == "rollback"
    repair(target)
    old = version_of(target)
    state = {k: job[k] for k in ("id", "action", "task", "started")} | {"old_version": old}
    try:
        source = Path(job["source"])
        state["version"] = version_of(source)
        if rollback:
            keep = work / "previous"
        else:
            keep = target.with_name(f"{target.name}.bak-{old}")
            n = 1
            while keep.exists():
                n += 1
                keep = target.with_name(f"{target.name}.bak-{old}-{n}")
        if not (source / "sidus" / "__init__.py").is_file():
            raise ValueError(f"No Sidus code in {source}")
        _backup(target, keep)
        if not rollback:
            record = record_path(target)
            previous = record.read_bytes() if record.is_file() else None
            _record(job, keep, old)
    except (OSError, ValueError, shutil.Error) as e:
        return finish(job, state | {"state": "failed", "detail": f"Nothing was changed: {e}"[:500]})
    state["backup"] = str(keep)
    try:
        swap(source, target, job)
        why = _start(job, restart, healthy, not rollback or _has_tick(target))
    except (OSError, shutil.Error) as e:
        why = f"copying failed: {e}"[:300]
    if not why:
        state |= {"state": "ok", "detail": ""}
    else:
        try:
            repair(target)
            swap(keep, target, job)
            again = _start(job, restart, healthy, _has_tick(target))
        except (OSError, shutil.Error) as e:
            again = f"restoring failed: {e}"[:300]
        if not rollback:
            _unrecord(target, previous, bool(again))
        if again:
            state |= {"state": "failed", "detail": f"{why}. Restoring {keep} didn't help: {again}"}
        else:
            state |= {"state": "rolled_back", "detail": why}
    state = finish(job, state)
    shutil.rmtree(work / "code", ignore_errors=True)
    prune(target, data)
    return state


def _turns_off(s: dict) -> bool:
    """After a rollback, or a failed deploy that had changed the code, deploying again is the owner's call."""
    return s["action"] == "rollback" or s["state"] == "rolled_back" or s["state"] == "failed" and "backup" in s


def _message(job: dict, s: dict) -> tuple[str, str, str]:
    """Title, text and level for the Activity log and the owner's phone."""
    v, old, task = s.get("version", "?"), s["old_version"], f" (task #{s['task']})" if s["task"] else ""
    links = f"\nTasks: {job['link']}/#/tasks\nRoll back: {job['link']}/#/rollback"
    if _turns_off(s):
        links = "\nAuto-deploy is now off, and so are deploys without a click. Turn them on again in Settings > Automation." + links
    if s["action"] == "rollback":
        if s["state"] == "ok":
            return f"Sidus rolled back to {v}", f"Rolled back from {old} to {v}{task}.{links}", "info"
        return "Sidus rollback failed", f"Rolling back from {old} to {v}{task} failed: {s['detail']}{links}", "error"
    if s["state"] == "ok":
        return f"Sidus {v} deployed", f"Deployed {v}{task}, replacing {old}.{links}", "info"
    if s["state"] == "rolled_back":
        return ("Warning: Sidus deploy failed, rolled back",
                f"Version {v}{task} failed its health check, and {old} was restored. {s['detail']}{links}", "warn")
    return "Warning: Sidus deploy failed", f"Deploying {v}{task} failed. {s['detail']}{links}", "error"


def finish(job: dict, state: dict) -> dict:
    title, body, level = _message(job, state)
    data, now = Path(job["data_dir"]), time.time()
    try:
        con = sqlite3.connect(data / "pm.db", timeout=30)
        with con:
            _put(con, "deploy_state", state)
            if state["state"] == "ok" and state["action"] == "deploy":
                _put(con, "last_backup", {k: state[k] for k in ("backup", "old_version", "task")})
            if _turns_off(state):
                row = con.execute("SELECT value FROM meta WHERE key='policy'").fetchone()
                _put(con, "policy", (json.loads(row[0]) if row else {}) | {"auto_deploy": False, "deploy_direct": False})
                _put(con, "deploy_pending", None)
            con.execute("INSERT INTO events (ts, kind, task, text) VALUES (?, 'deploy', ?, ?)",
                        (now, state["task"], f"{title}. {' '.join(body.split())}"))
        con.close()
    except sqlite3.Error as e:
        print(f"Couldn't record the result: {e}", file=sys.stderr)
    try:
        con = sqlite3.connect(data / "notify.db", timeout=30)
        with con:
            con.execute("INSERT INTO notes (ts, source, level, title, body, state, updated) "
                        "VALUES (?, 'sidus', ?, ?, ?, 'info', ?)", (now, level, title, body, now))
        con.close()
    except sqlite3.Error as e:
        print(f"Couldn't notify: {e}", file=sys.stderr)
    if state["state"] == "failed":   # Sidus may be down, and then nothing sends the note
        send_telegram(job, f"{title}\n\n{body}")
    print(title, body, sep="\n", flush=True)
    return state


def send_telegram(job: dict, text: str) -> None:
    try:
        token = Path(job["telegram_token"]).read_text().strip()
        con = sqlite3.connect(Path(job["data_dir"]) / "notify.db", timeout=10)
        chat = con.execute("SELECT v FROM kv WHERE k='tg.chat'").fetchone()
        only_asks = con.execute("SELECT v FROM kv WHERE k='set.telegram_approvals_waiting'").fetchone()
        con.close()
        if token and chat and only_asks == ("0",):
            urllib.request.urlopen(urllib.request.Request(  # noqa: S310 - fixed https address
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps({"chat_id": int(chat[0]), "text": text[:4000]}).encode(),
                headers={"Content-Type": "application/json"}), timeout=15).close()
    except Exception as e:  # noqa: BLE001 - the text can hold the token
        print(f"Couldn't send to Telegram ({type(e).__name__})", file=sys.stderr)


def rollback_job(record: dict) -> dict:
    """A rollback started on the command line."""
    now = time.time()
    ident = str(int(now * 1000))
    work = Path(record["data_dir"]) / "deploy" / ident
    work.mkdir(mode=0o700, parents=True)
    return {**record, "id": ident, "action": "rollback", "started": now, "work": str(work), "source": record["backup"]}


def main() -> None:
    args = sys.argv[1:]
    if args and args[0].endswith(".json"):
        job = json.loads(Path(args[0]).read_text())
        data = Path(job["data_dir"])
    else:
        record = Path(__file__).with_suffix(".json")
        if args not in ([], ["repair"]) or not record.is_file():
            sys.exit(f"Usage: {Path(__file__).name} [repair]. It needs {record}, which a deploy writes.")
        job = json.loads(record.read_text())
        data = Path(job["data_dir"])
        if args == ["repair"]:
            if not busy(data) and repair(Path(job["target"])):
                print("Restored the package a cut-off deploy left missing.")
            return
    (data / "deploy").mkdir(parents=True, exist_ok=True)
    with open(data / "deploy" / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # one at a time
        if "action" not in job:
            job = rollback_job(job)
        state = run(job)
    if state["state"] != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main()
