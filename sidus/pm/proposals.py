"""Improvement proposals: fixed rules over pm.db, run once a day, no model. The project manager can add one as text.

Only the owner decides. Accepting makes a backlog item and nothing else; nothing in routing, approvals or merges reads
this table."""
from __future__ import annotations

import json
import time

from . import metrics

DAY = 86400
RULES = {
    # A worker's finished pieces: at least `pieces` of them, and this share needed rework.
    "high_rework": {"days": 30, "pieces": 5, "share": 0.4},
    # A worker's tasks that ran out of time or tokens.
    "budget_stops": {"days": 14, "count": 3},
    # Tasks moved away from a platform to another worker.
    "platform_moves": {"days": 14, "count": 5},
    # An enabled worker given no task for this long.
    "unused_worker": {"days": 30},
    # Tasks that each waited this long on the owner.
    "owner_waits": {"days": 14, "count": 3, "hours": 8},
}
QUIET_DAYS = 30      # after a dismissal
AFTER_PIECES = 10    # finished after accepting, before the two are compared
ACCEPTED_QUIET_DAYS = 60   # the longest an accepted one stays quiet while waiting for those pieces
BY_WORKER = ("high_rework", "budget_stops")   # compared on that worker's pieces; the rest on everyone's


def _found(d, now: float) -> list[tuple[str, str, dict, str]]:
    """(kind, subject, evidence, text) for every rule that holds now."""
    out = []
    pieces, _, _, agents = metrics.collect(d, now)
    tasks = d.tasks(limit=1_000_000)

    def nick(i: str) -> str:
        return agents.get(i, {}).get("nick", i)

    r = RULES["high_rework"]
    by_worker = {}
    for p in pieces:
        if p["done"] >= now - r["days"] * DAY:
            by_worker.setdefault(p["workers"], []).append(p)
    for who, ps in by_worker.items():
        n = sum(p["rework"] for p in ps)
        if who in agents and len(ps) >= r["pieces"] and n / len(ps) >= r["share"]:
            out.append(("high_rework", who, {"rework": n, "pieces": len(ps), "days": r["days"]},
                        f"{nick(who)}: {n} of {len(ps)} pieces needed rework in the last {r['days']} days. "
                        "Check its briefs, model and the kind of work it gets."))

    r = RULES["budget_stops"]
    stops = {}
    for t in tasks:
        if t["end_why"] in ("time", "tokens") and (t["finished"] or 0) >= now - r["days"] * DAY:
            stops.setdefault(t["agent"], []).append(t["id"])
    for who, ids in stops.items():
        if who in agents and len(ids) >= r["count"]:
            out.append(("budget_stops", who, {"tasks": sorted(ids), "days": r["days"]},
                        f"{nick(who)}: {len(ids)} tasks ran out of time or tokens in the last {r['days']} days. "
                        "Split its tasks or raise the budget."))

    r = RULES["platform_moves"]
    moves = {}
    for t in tasks:
        for a in t["attempts"]:
            if (a.get("ended") or t["created"]) >= now - r["days"] * DAY:
                ran = a.get("ran_as") or agents.get(a["agent"]) or {}
                if ran.get("adapter"):
                    moves.setdefault(ran["adapter"], []).append(t["id"])
    for platform, ids in moves.items():
        if len(ids) >= r["count"]:
            out.append(("platform_moves", platform, {"moves": len(ids), "tasks": sorted(set(ids)), "days": r["days"]},
                        f"Work was moved off the {platform} platform {len(ids)} times in the last {r['days']} days. "
                        "Check its sign-in, limits and setup."))

    r = RULES["unused_worker"]
    last = {}
    for t in tasks:
        for who in (t["agent"], *(a["agent"] for a in t["attempts"])):
            last[who] = max(last.get(who, 0), t["created"])
    seen = d.get_meta("proposals_seen") or {}   # agents have no creation time: a new one counts from when first seen
    seen = {i: seen.get(i, now) for i in agents}
    d.set_meta("proposals_seen", seen)
    for i, a in agents.items():
        since = last.get(i) or seen[i]
        if a["enabled"] and not (a["is_pm"] or a["release"] or a["operator"]) and since <= now - r["days"] * DAY:
            out.append(("unused_worker", i, {"since": since, "days": r["days"]},
                        f"{a['nick']} has had no task for {int((now - since) // DAY)} days. "
                        "Give it work, change its role or turn it off."))

    r = RULES["owner_waits"]
    waits = metrics._waits(d, now)
    long = sorted(t["id"] for t in tasks if waits.get(t["id"], 0) >= r["hours"] * 3600
                  and (t["finished"] or now) >= now - r["days"] * DAY)
    if len(long) >= r["count"]:
        out.append(("owner_waits", "owner", {"tasks": long, "hours": r["hours"], "days": r["days"]},
                    f"{len(long)} tasks each waited {r['hours']} hours or more on you in the last {r['days']} days. "
                    "Consider auto-approval or a set time to clear the queue."))
    return out


def _add(d, kind: str, subject: str, evidence: dict, text: str, by: str, now: float) -> int | None:
    """None if one is open for this kind and subject, one was dismissed lately, or an accepted one is still waiting
    for its pieces."""
    pieces = metrics.collect(d, now)[0]
    with d.tx() as con:
        if d.q("SELECT 1 FROM proposals WHERE kind=? AND subject=? AND (status='open' OR status='dismissed' AND decided>?)",
               (kind, subject, now - QUIET_DAYS * DAY)):
            return None
        for row in d.q("SELECT * FROM proposals WHERE kind=? AND subject=? AND status='accepted' AND decided>?",
                       (kind, subject, now - ACCEPTED_QUIET_DAYS * DAY)):
            if len(_since(pieces, row)) < AFTER_PIECES:
                return None
        return con.execute("INSERT INTO proposals (kind, subject, evidence, text, by, created) VALUES (?, ?, ?, ?, ?, ?)",
                           (kind, subject, json.dumps(evidence), text, by, now)).lastrowid


def add_manual(d, text: str, by: str = "project manager", now: float | None = None) -> int | None:
    text = (text or "").strip()
    if not text or len(text) > 2000:
        raise ValueError("A proposal is 1 to 2,000 characters.")
    return _add(d, "manual", " ".join(text.lower().split()), {}, text, by, now or time.time())


def run(d, now: float) -> None:
    for found in _found(d, now):
        _add(d, *found, "sidus", now)


def tick(r, now: float) -> None:
    """From the runner: once a day."""
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if r.d.get_meta("proposals_last") != day:
        r.d.set_meta("proposals_last", day)
        run(r.d, now)


def _scope(pieces: list[dict], row: dict) -> list[dict]:
    ps = [p for p in pieces if row["kind"] not in BY_WORKER or p["workers"] == row["subject"]]
    return sorted(ps, key=lambda p: p["done"])


def _since(pieces: list[dict], row: dict) -> list[dict]:
    """The pieces that count as 'after' for an accepted proposal."""
    return [p for p in _scope(pieces, row) if p["done"] > row["decided"]]


def _measure(pieces: list[dict]) -> dict:
    g = metrics.group(pieces, {})
    del g["failures"]   # counted per try, not per piece
    return g


def _get(d, proposal_id: int) -> dict:
    rows = d.q("SELECT * FROM proposals WHERE id=?", (proposal_id,))
    if not rows:
        raise KeyError(proposal_id)
    if rows[0]["status"] != "open":
        raise ValueError(f"This proposal is already {rows[0]['status']}.")
    return rows[0]


def accept(d, proposal_id: int, now: float | None = None) -> None:
    now = now or time.time()
    pieces = metrics.collect(d, now)[0]
    with d.tx() as con:
        row = _get(d, proposal_id)
        baseline = _measure(_scope(pieces, row)[-AFTER_PIECES:])
        item = con.execute("INSERT INTO backlog (text, added, by) VALUES (?, ?, 'owner')", (row["text"], now)).lastrowid
        con.execute("UPDATE proposals SET status='accepted', decided=?, backlog=?, baseline=? WHERE id=?",
                    (now, item, json.dumps(baseline), proposal_id))


def dismiss(d, proposal_id: int, now: float | None = None) -> None:
    with d.tx() as con:
        _get(d, proposal_id)
        con.execute("UPDATE proposals SET status='dismissed', decided=? WHERE id=?", (now or time.time(), proposal_id))


def listing(d, now: float | None = None) -> list[dict]:
    """Open and accepted ones, newest first. An accepted one gets `after` once enough pieces have finished since."""
    rows = d.q("SELECT * FROM proposals WHERE status!='dismissed' ORDER BY id DESC")
    pieces = metrics.collect(d, now)[0] if any(r["status"] == "accepted" for r in rows) else []
    for row in rows:
        row["evidence"] = json.loads(row["evidence"])
        row["baseline"] = json.loads(row["baseline"]) if row["baseline"] else None
        if row["status"] == "accepted":
            since = _since(pieces, row)
            row["since"], row["needed"] = min(len(since), AFTER_PIECES), AFTER_PIECES
            row["after"] = _measure(since[:AFTER_PIECES]) if len(since) >= AFTER_PIECES else None
    return rows
