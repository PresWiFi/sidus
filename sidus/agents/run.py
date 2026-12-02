"""sidus-run: record a job's runs and events for the Agents page. Standard library only (cron starts it).

    sidus-run NAME [--] COMMAND [ARGS...]
        Runs COMMAND and records the run: start, end, exit code, and its output (also passed through to this
        command's stdout, so an existing `>> job.log 2>&1` keeps working). Exits with COMMAND's exit code.
        While the agent is paused in Sidus, scheduled runs are skipped (exit 0). Runs started from Sidus's
        "Run now" (SIDUS_TRIGGER=manual) always run.

    sidus-run event [--agent NAME] [--level info|done|attention|error] [--link URL] [--reply] TEXT
        Reports what the job did, e.g. "Created 3 draft listings". Inside a run, the agent and run come from
        SIDUS_AGENT and SIDUS_RUN_ID. "attention" and "error" events show under "Needs you" until dismissed.
        --reply asks a question: Sidus shows a reply box, and answering starts the agent if it isn't running.

    sidus-run replies [--agent NAME]
        Prints what was typed back in Sidus since the last call, one JSON object per line
        ({"id", "ts", "event_id", "text", "question"}), and marks it read.

The command it runs gets SIDUS_AGENT, SIDUS_RUN_ID and SIDUS_AGENTS_DB, which report.py uses.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):  # run as a file: python /opt/sidus/sidus/agents/run.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sidus.agents import db as adb  # noqa: E402

USAGE = ("usage: sidus-run NAME [--] COMMAND [ARGS...]\n"
         "       sidus-run event [--agent NAME] [--level LEVEL] [--link URL] [--reply] TEXT\n"
         "       sidus-run replies [--agent NAME]")


def data_dir() -> Path:
    for key in ("SIDUS_DATA_DIR", "HANGAR_DATA_DIR"):
        if os.environ.get(key):
            return Path(os.environ[key]).expanduser()
    share = Path.home() / ".local" / "share"
    return share / "hangar" if (share / "hangar").is_dir() and not (share / "sidus").exists() else share / "sidus"


def db_file() -> Path:
    return Path(os.environ["SIDUS_AGENTS_DB"]) if os.environ.get("SIDUS_AGENTS_DB") else adb.db_path(data_dir())


def event_main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="sidus-run event")
    p.add_argument("--agent", default=os.environ.get("SIDUS_AGENT"))
    p.add_argument("--level", default="info", choices=adb.LEVELS)
    p.add_argument("--link")
    p.add_argument("--reply", action="store_true", help="ask a question that can be answered in Sidus")
    p.add_argument("text", nargs="+")
    a = p.parse_args(argv)
    if not a.agent:
        p.error("no agent: pass --agent, or run this inside a sidus-run job")
    run_id = os.environ.get("SIDUS_RUN_ID") if a.agent == os.environ.get("SIDUS_AGENT") else None
    try:
        con = adb.connect(db_file())
        adb.add_event(con, adb.check_name(a.agent), " ".join(a.text), a.level, a.link, int(run_id) if run_id else None,
                      reply=a.reply)
    except Exception as e:  # noqa: BLE001 - reporting must never break the job
        print(f"sidus-run event: {e}", file=sys.stderr)
        return 1
    return 0


def replies_main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="sidus-run replies")
    p.add_argument("--agent", default=os.environ.get("SIDUS_AGENT"))
    a = p.parse_args(argv)
    if not a.agent:
        p.error("no agent: pass --agent, or run this inside a sidus-run job")
    try:
        for r in adb.take_replies(adb.connect(db_file()), adb.check_name(a.agent)):
            print(json.dumps(r))
    except Exception as e:  # noqa: BLE001
        print(f"sidus-run replies: {e}", file=sys.stderr)
        return 1
    return 0


class _Output:
    """Saves a run's output: everything up to OUTPUT_CAP; past that, the first OUTPUT_HEAD bytes and the last
    part, joined when the run ends. Memory stays bounded however much the job prints."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "wb")
        self.total = 0
        self.tail: bytearray | None = None

    def write(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self.tail is None:
            if self.total <= adb.OUTPUT_CAP:
                self.f.write(chunk)
                self.f.flush()
                return
            self.f.flush()
            self.tail = bytearray()
            self.tail += self.path.read_bytes()[adb.OUTPUT_HEAD:]  # what's past the head so far
        self.tail += chunk
        keep = adb.OUTPUT_CAP - adb.OUTPUT_HEAD
        if len(self.tail) > keep * 2:
            del self.tail[:-keep]

    def close(self) -> None:
        if self.tail is not None:
            keep = adb.OUTPUT_CAP - adb.OUTPUT_HEAD
            tail = bytes(self.tail[-keep:])
            cut = self.total - adb.OUTPUT_HEAD - len(tail)
            self.f.seek(adb.OUTPUT_HEAD)
            self.f.truncate()
            self.f.write(f"\n\n[… {cut:,} bytes not kept …]\n\n".encode())
            self.f.write(tail)
        self.f.close()


def run_main(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if len(argv) < 2:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        name = adb.check_name(argv[0])
    except ValueError as e:
        print(f"sidus-run: {e}", file=sys.stderr)
        return 2
    cmd = argv[2:] if argv[1] == "--" else argv[1:]
    if not cmd:
        print(USAGE, file=sys.stderr)
        return 2
    manual = os.environ.get("SIDUS_TRIGGER") == "manual"
    cwd, command, now = os.getcwd(), shlex.join(cmd), time.time()
    path, ddir = db_file(), data_dir()

    try:
        con = adb.connect(path)
        con.execute("BEGIN IMMEDIATE")
        con.execute("""INSERT INTO agents (name, cwd, command, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(name) DO UPDATE SET cwd = excluded.cwd, command = excluded.command,
                       last_seen = excluded.last_seen""", (name, cwd, command, now, now))
        paused = con.execute("SELECT paused FROM agents WHERE name = ?", (name,)).fetchone()[0]
        if paused and not manual:
            con.execute("UPDATE agents SET skipped = skipped + 1, last_skipped = ? WHERE name = ?", (now, name))
            con.execute("COMMIT")
            return 0
        run_id = con.execute("""INSERT INTO runs (agent, started, status, pid, cwd, command, trigger)
                                VALUES (?, ?, 'running', ?, ?, ?, ?)""",
                             (name, now, os.getpid(), cwd, command, "manual" if manual else "schedule")).lastrowid
        con.execute("COMMIT")
    except Exception as e:  # noqa: BLE001 - if Sidus's database is broken, still run the job
        print(f"sidus-run: not recording this run ({e})", file=sys.stderr)
        return subprocess.call(cmd)

    out = _Output(adb.output_dir(ddir) / f"{run_id}.log")
    env = {**os.environ, "SIDUS_AGENT": name, "SIDUS_RUN_ID": str(run_id), "SIDUS_AGENTS_DB": str(path)}
    env.pop("SIDUS_TRIGGER", None)
    code = 0
    try:
        child = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
    except OSError as e:
        out.write(f"sidus-run: couldn't start {cmd[0]!r}: {e}\n".encode())
        print(f"sidus-run: couldn't start {cmd[0]!r}: {e}", file=sys.stderr)
        child, code = None, 127

    if child:
        def forward(sig, _frame):
            try:
                child.send_signal(sig)
            except ProcessLookupError:
                pass
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, forward)
        fd, stdout = child.stdout.fileno(), sys.stdout.buffer
        while True:
            try:
                chunk = os.read(fd, 65536)
            except InterruptedError:
                continue
            if not chunk:
                break
            out.write(chunk)
            try:
                stdout.write(chunk)
                stdout.flush()
            except (BrokenPipeError, OSError):
                pass
        code = child.wait()
        if code < 0:
            code = 128 - code  # killed by a signal, the way a shell reports it
    out.close()

    try:
        con.execute("UPDATE runs SET ended = ?, status = ?, exit_code = ?, output_bytes = ? WHERE id = ?",
                    (time.time(), "ok" if code == 0 else "failed", code, out.total, run_id))
        if run_id % 100 == 0:
            adb.prune(con, ddir)
    except Exception as e:  # noqa: BLE001
        print(f"sidus-run: couldn't record the end of run {run_id} ({e})", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "event":
        return event_main(argv[1:])
    if argv and argv[0] == "replies":
        return replies_main(argv[1:])
    return run_main(argv)


if __name__ == "__main__":
    sys.exit(main())
