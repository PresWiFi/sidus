"""Report what a job did to Sidus's Agents page, and read what you typed back. Copy this file into your project;
it needs only Python 3.8+.

    from report import report, replies
    report("Created 3 draft listings", link="https://www.etsy.com/your/shops/me/tools/listings")
    report("Order 3715: couldn't read the personalization", level="attention")
    report("Draft ready. Approve, or tell me what to change.", reply=True, link="/path/to/draft.md")
    for r in replies():          # what you typed in Sidus since the last call, oldest first
        handle(r["text"])        # also r["question"]: the event it answers (None for a message)

Levels: info (default), done, attention, error. "attention" and "error" show under "Needs you" on the Agents page
until you dismiss them. reply=True asks a question: Sidus shows a reply box under it and, when you answer, starts
the agent (Run now) unless it is already running. The agent reads answers with replies().

Outside a `sidus-run` job (no SIDUS_AGENTS_DB), report() does nothing and returns False and replies() returns [],
so the same code runs fine by hand. Neither raises: a reporting problem must not break the job.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

LEVELS = ("info", "done", "attention", "error")


def _env():
    return os.environ.get("SIDUS_AGENTS_DB"), os.environ.get("SIDUS_AGENT"), os.environ.get("SIDUS_RUN_ID")


def report(text: str, level: str = "info", link: str | None = None, reply: bool = False) -> bool:
    path, agent, run_id = _env()
    if not (path and agent):
        return False
    text = " ".join(str(text).split())[:500]
    if not text:
        return False
    level = level if level in LEVELS else "info"
    if reply and level not in ("attention", "error"):
        level = "attention"
    try:
        con = sqlite3.connect(path, timeout=10)
        try:
            with con:
                row = (time.time(), agent, int(run_id) if run_id else None, level, text, link or None)
                if reply:
                    con.execute("INSERT INTO events (ts, agent, run_id, level, text, link, reply) "
                                "VALUES (?, ?, ?, ?, ?, ?, 1)", row)
                else:
                    con.execute("INSERT INTO events (ts, agent, run_id, level, text, link) VALUES (?, ?, ?, ?, ?, ?)", row)
                if run_id:
                    con.execute("UPDATE runs SET events = events + 1 WHERE id = ?", (int(run_id),))
        finally:
            con.close()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"report: {e}", file=sys.stderr)
        return False


def replies() -> list:
    """Unread replies and messages for this agent, oldest first, each {id, ts, event_id, text, question}.
    Marks them read."""
    path, agent, _ = _env()
    if not (path and agent):
        return []
    try:
        con = sqlite3.connect(path, timeout=10, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute("""SELECT r.id, r.ts, r.event_id, r.text, e.text FROM replies r
                                  LEFT JOIN events e ON e.id = r.event_id
                                  WHERE r.agent = ? AND r.taken IS NULL ORDER BY r.ts""", (agent,)).fetchall()
            if rows:
                con.execute(f"UPDATE replies SET taken = ? WHERE id IN ({','.join('?' * len(rows))})",
                            (time.time(), *[r[0] for r in rows]))
            con.execute("COMMIT")
        finally:
            con.close()
        return [dict(zip(("id", "ts", "event_id", "text", "question"), r)) for r in rows]
    except Exception as e:  # noqa: BLE001 - e.g. a Sidus older than 0.11 (no replies table)
        print(f"replies: {e}", file=sys.stderr)
        return []
