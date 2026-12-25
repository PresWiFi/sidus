"""How the work went, computed on read from pm.db. For the owner to look at: nothing in routing, approvals or merges
reads it.

A piece of work is a first task, its retries, and the fix tasks that run `after` a task a reviewer wanted changed.
Reviews, answers, scripts and cancelled work are not pieces; reviews only add their tokens, time and verdict. It counts
once every task in it has ended and been checked. A try lost to the platform (PLATFORM, or moved to another worker) is
listed under the platform and left out of the worker's rates."""
from __future__ import annotations

import json
import time
from collections import Counter

from . import costs
from .db import OPEN

PLATFORM = ("platform", "no_start", "dependency")
NO_REPORT = ("no_report", "exited", "tab_closed")
MIN_FOR_PCT = 10


def _rate(n: int, total: int) -> dict:
    return {"n": n, "N": total, "pct": round(100 * n / total, 1) if total >= MIN_FOR_PCT else None}


def _pieces(tasks: dict[int, dict]) -> list[dict]:
    """The finished pieces: {tasks: the first try and what followed, reviews: {task id: its reviews}, all: ids}."""
    def reviewed(t):
        while t and not t["review_of"]:   # a retried review has no review_of of its own
            t = tasks.get(t["retry_of"])
        return t["review_of"] if t else None

    reviews, work = {}, {}
    for i, t in sorted(tasks.items()):
        if of := reviewed(t):
            reviews.setdefault(of, []).append(t)
        elif not t["thread"]:
            work[i] = t
    changes = {i for i, rs in reviews.items() if any(r["verdict"] == "changes" for r in rs)}
    root = {}
    for i, t in work.items():   # by id, so what a task follows is placed before it
        before = [t["retry_of"]] if t["retry_of"] in root else [a for a in t["after"] if a in changes and a in root]
        root[i] = root[before[0]] if before else i
    groups = {}
    for i, r in root.items():
        groups.setdefault(r, []).append(work[i])

    retried = {t["retry_of"] for t in work.values()}
    out = []
    for first, ts in groups.items():
        # The latest retry of any try in the line, passing over a cancelled one that has a sibling which wasn't.
        line, tail = {first}, first
        kept = {t["retry_of"] for t in ts if t["status"] != "cancelled"}
        for t in ts:
            if t["retry_of"] in line:
                line.add(t["id"])
                if t["status"] != "cancelled" or t["retry_of"] not in kept:
                    tail = t["id"]
        if work[tail]["status"] == "cancelled":
            continue
        ts = [t for t in ts if t["status"] != "cancelled" or t["id"] in retried]
        every = ts + [r for t in ts for r in reviews.get(t["id"], [])]
        if any(t["status"] in OPEN and not (t["status"] == "needs_you" and t["id"] in retried) for t in every):
            continue
        if any(t["status"] == "done" and (not t["collected"] or t["review"] and not t["reviewed"]
                                          or t["sidus_check"].get("state") == "pending" and not t["first_check"])
               for t in ts):
            continue
        out.append({"tasks": ts, "reviews": reviews, "all": [t["id"] for t in every]})
    return out


def _old(t: dict) -> bool:
    """Ended before history was recorded: since then every end of a done or failed task says why."""
    return t["status"] in ("done", "failed") and not t["end_why"]


def _check_failed(t: dict) -> bool:
    return (t["first_check"] or (_old(t) and t["sidus_check"].get("state"))) == "failed"


def _waits(d, now: float) -> dict[int, float]:
    """task -> seconds it waited on the owner: for an OK or an answer, or with a merge proposed."""
    since, total = {}, Counter()
    for e in d.q("SELECT ts, task, event, ref FROM events WHERE event IN ('task.status', 'task.merge') ORDER BY id"):
        ref, key = json.loads(e["ref"]), (e["task"], e["event"])
        asks = ("proposed",) if e["event"] == "task.merge" else ("needs_ok", "needs_you")
        if ref["to"] in asks:
            since.setdefault(key, e["ts"])
        elif key in since:
            total[e["task"]] += e["ts"] - since.pop(key)
    for (task, _), ts in since.items():
        total[task] += now - ts
    return total


def group(pieces: list[dict], failures: Counter) -> dict:
    n = len(pieces)

    def per_piece(key: str) -> dict:
        got = [p[key] for p in pieces if p[key] is not None]
        return {"n": len(got), "N": n, "per_piece": round(sum(got) / len(got), 1) if got else None}

    return {"first_pass": _rate(sum(p["first_pass"] for p in pieces), n),
            "rework": _rate(sum(p["rework"] for p in pieces), n),
            "estimated": sum(p["estimated"] for p in pieces), "failures": dict(failures),
            "tokens": per_piece("tokens"), "minutes": per_piece("minutes"),
            "waiting_on_owner": {"n": sum(p["waited"] > 0 for p in pieces), "N": n,
                                 "minutes": round(sum(p["waited"] for p in pieces) / 60, 1)}}


def collect(d, now: float | None = None) -> tuple:
    """(finished pieces, {table: {key: failed tries}}, {platform: tries lost to it}, agents by id)."""
    tasks = {t["id"]: t for t in d.tasks(limit=1_000_000)}
    agents = {a["id"]: a for a in d.agents()}
    runs = {}
    for r in costs.runs(d):
        runs.setdefault(r["own"], []).append(r)
    waits = _waits(d, now or time.time())

    def ran(agent: str, ran_as: dict | None) -> dict:
        return ran_as or agents.get(agent) or {"adapter": "", "model": ""}

    def keys(t: dict) -> dict:
        x = ran(t["agent"], t["ran_as"])
        return {"workers": t["agent"], "models": (x["adapter"], x["model"]), "difficulties": t["difficulty"]}

    pieces, lost = [], {}
    failed = {k: {} for k in ("overall", "workers", "models", "difficulties")}
    for p in _pieces(tasks):
        tries = []   # the worker's: what the platform lost is not among them
        for t in p["tasks"]:
            moved = [(a["agent"], a.get("ran_as"), "platform" if a.get("started") else "no_start") for a in t["attempts"]]
            if t["end_why"] in PLATFORM:
                moved.append((t["agent"], t["ran_as"], t["end_why"]))
            else:
                tries.append(t)
                if t["status"] == "failed" or t["unreported"]:
                    why = t["end_why"] or "unrecorded"
                    for name, key in {"overall": None, **keys(t)}.items():
                        failed[name].setdefault(key, Counter())[why] += 1
            for agent, ran_as, why in moved:
                lost.setdefault(ran(agent, ran_as)["adapter"], Counter())[why] += 1
        if not tries:
            continue
        first = tries[0]
        verdicts = {t["id"]: [r["verdict"] for r in p["reviews"].get(t["id"], [])] for t in tries}
        used = [r for i in p["all"] for r in runs.get(i, [])]
        pieces.append({
            **keys(first),
            "done": max((tasks[i]["finished"] or 0 for i in p["all"]), default=0),
            "first_pass": (first["status"] == "done" and not first["unreported"] and "changes" not in verdicts[first["id"]]
                           and not _check_failed(first) and first["merge"] != "discarded"),
            "rework": any(t["retry_of"] in tasks and tasks[t["retry_of"]]["end_why"] not in PLATFORM
                          or "changes" in verdicts[t["id"]] or _check_failed(t)
                          or t["unreported"] or t["end_why"] in NO_REPORT for t in tries),
            "estimated": any(_old(t) for t in p["tasks"]),
            # a run without a reading would make the piece look cheaper than it was
            "tokens": sum(r["tokens"] for r in used) if used and all(r["tokens"] is not None for r in used) else None,
            "minutes": sum(r["ended"] - r["started"] for r in used) / 60 if used and all(r["ended"] for r in used) else None,
            "waited": sum(waits.get(i, 0) for i in p["all"])})

    return pieces, failed, lost, agents


def summary(d, now: float | None = None) -> dict:
    pieces, failed, lost, agents = collect(d, now)

    def by(name: str) -> list:
        found = dict.fromkeys([p[name] for p in pieces] + list(failed[name]))
        return [(k, group([p for p in pieces if p[name] == k], failed[name].get(k, Counter()))) for k in found]

    return {"overall": group(pieces, failed["overall"].get(None, Counter())),
            "workers": [{"id": k, "nick": agents.get(k, {}).get("nick", k), **g} for k, g in by("workers")],
            "models": [{"adapter": k[0], "model": k[1], **g} for k, g in by("models")],
            "difficulties": [{"difficulty": k, **g} for k, g in by("difficulties")],
            "platform_failures": [{"platform": k, "failures": dict(v)} for k, v in lost.items()]}
