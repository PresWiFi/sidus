"""Report what a job did to Sidus's Agents page. Copy this file into your project; it needs only Python 3.8+.

    from report import report
    report("Created 3 draft listings", link="https://www.etsy.com/your/shops/me/tools/listings")
    report("Order 3715: couldn't read the personalization", level="attention")

Levels: info (default), done, attention, error. "attention" and "error" show under "Needs you" on the Agents page
until you dismiss them. Outside a `sidus-run` job (no SIDUS_AGENTS_DB), report() does nothing and returns False,
so the same code runs fine by hand. It never raises: a reporting problem must not break the job.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

LEVELS = ("info", "done", "attention", "error")


def report(text: str, level: str = "info", link: str | None = None) -> bool:
    path, agent, run_id = (os.environ.get(k) for k in ("SIDUS_AGENTS_DB", "SIDUS_AGENT", "SIDUS_RUN_ID"))
    if not (path and agent):
        return False
    text = " ".join(str(text).split())[:500]
    if not text:
        return False
    try:
        con = sqlite3.connect(path, timeout=10)
        try:
            with con:
                con.execute("INSERT INTO events (ts, agent, run_id, level, text, link) VALUES (?, ?, ?, ?, ?, ?)",
                            (time.time(), agent, int(run_id) if run_id else None,
                             level if level in LEVELS else "info", text, link or None))
                if run_id:
                    con.execute("UPDATE runs SET events = events + 1 WHERE id = ?", (int(run_id),))
        finally:
            con.close()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"report: {e}", file=sys.stderr)
        return False
