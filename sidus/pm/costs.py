"""What the work used: tokens, and money where there is any, by task, worker and platform.

Work on a plan (Claude, ChatGPT) costs tokens out of its limits, not money, so the two are kept apart."""
from __future__ import annotations

from . import adapters
from .db import reviewed_task


def runs(d, since: float = 0, so_far=lambda t: None) -> list[dict]:
    """One row for every time a worker ran on a task: a task that moved has several. `so_far` gives the usage of a task
    that is still running."""
    agents = {a["id"]: a for a in d.agents()}
    out = []
    for t in d.tasks(limit=1_000_000, scripts="all"):
        now = {"agent": t["agent"], "ran_as": t["ran_as"], "started": t["started"], "ended": t["finished"],
               "tokens": t["tokens"], "cost_usd": t["cost_usd"]}
        if t["tokens"] is None and t["started"] and not t["finished"]:
            now.update(so_far(t) or {})
        for r in [*t["attempts"], now]:
            if not r.get("started") or r["started"] < since:
                continue
            a = agents.get(r["agent"])
            # Tasks from before 0.21 didn't note it; the worker's settings now are the best guess.
            ran = r.get("ran_as") or ({k: a[k] for k in ("adapter", "model", "tier")} if a else {"adapter": "", "model": "", "tier": "plan"})
            out.append({"task": reviewed_task(t, d.task) or t["id"], "own": t["id"], "conversation": bool(t["thread"]), "agent": r["agent"], **ran, "started": r["started"],
                        "ended": r.get("ended"), "tokens": r.get("tokens"), "cost_usd": r.get("cost_usd")})
    return out


def _sum(rows: list[dict]) -> dict:
    return {"tasks": len({r["own"] for r in rows if r["own"]}), "tokens": sum(r["tokens"] or 0 for r in rows),
            "cost_usd": sum(r["cost_usd"] or 0 for r in rows),
            "seconds": sum(r["ended"] - r["started"] for r in rows if r["ended"]),
            # ended without a reading: the totals are too low by these
            "unknown": len([r for r in rows if r["ended"] and r["tokens"] is None])}


def _by(rows: list[dict], key) -> dict:
    out: dict = {}
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return out


def _label(adapter: str) -> str:
    if adapter == "script":
        return "Script (no model)"
    try:
        return adapters.get(adapter).label
    except ValueError:
        return adapter or "Unknown"


def summary(d, since: float = 0, chat_tokens=lambda conversation: None, so_far=lambda t: None,
            chat_cost=lambda conversation: None) -> dict:
    """`chat_tokens` and `chat_cost` are of one of the project manager's chats; those count as its own work."""
    rows, pm = runs(d, since, so_far), d.pm()
    chats = []
    for c in d.chats(100_000):
        if c["started"] >= since and (n := chat_tokens(c["conversation_id"])):
            now = c["platform"] == pm["adapter"]   # what it ran on before isn't recorded in full
            chats.append({"task": None, "own": None, "agent": pm["id"], "adapter": c["platform"], "model": pm["model"] if now else "",
                          "tier": adapters.get(c["platform"]).tier,
                          "started": c["started"], "ended": None, "tokens": n, "cost_usd": chat_cost(c["conversation_id"])})
    both = rows + chats
    workers = [{"id": i, **_sum(rs), "chats": sum(r["own"] is None for r in rs),
                "ran_as": sorted({f"{_label(r['adapter'])}{' · ' + r['model'] if r['model'] else ''}" for r in rs})}
               for i, rs in _by(both, lambda r: r["agent"]).items()]
    platforms = [{"platform": _label(p), "tier": tier, **_sum(rs)}
                 for (p, tier), rs in _by(both, lambda r: (r["adapter"], r["tier"])).items()]
    tasks = []
    talk = [r for r in rows if r["conversation"]]
    for i, rs in _by([r for r in rows if not r["conversation"]], lambda r: r["task"]).items():
        t = d.task(i)
        if t:
            tasks.append({"id": i, "title": t["title"], "status": t["status"], "started": min(r["started"] for r in rs),
                          "agents": list(dict.fromkeys(r["agent"] for r in sorted(rs, key=lambda r: r["started"]))),
                          "reviews": len({r["own"] for r in rs} - {i}), **_sum(rs)})
    size = lambda x: (-x["cost_usd"], -x["tokens"])  # noqa: E731
    return {"total": _sum(both), "conversations": _sum(talk), "tiers": {tier: _sum(rs) for tier, rs in _by(both, lambda r: r["tier"]).items()},
            "workers": sorted(workers, key=size), "platforms": sorted(platforms, key=size), "tasks": sorted(tasks, key=size)}
