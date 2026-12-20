"""Who does a task: plan limits, cost, what a worker may be given, and who takes over when it can't go on.

No model is involved. Standard library only, like db.py."""
from __future__ import annotations

import time

from . import adapters
from .adapters.base import folder_allowed

COST = {"local": 0, "free": 1, "plan": 2, "paid": 3}
DIFFICULTY = ("easy", "normal", "hard")
CAP = 95                 # percent of a plan window from which Sidus starts nothing new on it
WEEK_HIGH, SHORT_HIGH = 70, 80    # from here the other plan is preferred
WEEK_ASK = 90            # from here "starts on its own under a limit" asks, whatever the short window says
FRESH = 15 * 60          # a reading without a reset time counts for this long
COOL_DOWN = 10 * 60      # leave a platform alone for this long after it refused a worker
DAY = 24 * 60


# ---------- plan limits ----------
# plans: {"claude": [window], "codex": [window]}, window: {"name", "minutes", "pct", "resets", "as_of", "only"}.
# Usage can't fall before a window resets, so an old reading still counts until then.

def windows(a: dict, plans: dict | None, now: float | None = None) -> list[dict]:
    now = now or time.time()
    return [w for w in (plans or {}).get(a["adapter"], [])
            if (w["resets"] > now if w.get("resets") else now - w["as_of"] < FRESH)
            and (not w.get("only") or w["only"] in a["model"].lower())]


def _pct(a: dict, plans: dict | None, now: float | None, short: bool) -> float | None:
    return max((w["pct"] for w in windows(a, plans, now) if ((w.get("minutes") or 0) < DAY) == short), default=None)


def capped(a: dict, plans: dict | None, now: float | None = None) -> tuple[str, float] | None:
    """Why its plan has no room, and until when."""
    full = [w for w in windows(a, plans, now) if w["pct"] >= CAP]
    if not full:
        return None
    w = max(full, key=lambda w: w.get("resets") or 0)
    until = w.get("resets") or w["as_of"] + FRESH
    return (f"The {w['name']} limit is at {w['pct']:.0f}% and resets {time.strftime('%b %-d, %H:%M', time.localtime(until))}.",
            until)


def strained(a: dict, plans: dict | None, now: float | None = None) -> bool:
    return (_pct(a, plans, now, False) or 0) >= WEEK_HIGH or (_pct(a, plans, now, True) or 0) >= SHORT_HIGH


def _platform(a: dict) -> str:
    """What goes down together: everyone on a plan, but only one worker on OpenRouter or a model server."""
    return a["adapter"] if a["adapter"] in ("claude", "codex") else a["id"]


def mark_down(d, a: dict, why: str, now: float) -> None:
    down = {k: v for k, v in (d.get_meta("down") or {}).items() if v["until"] > now}
    down[_platform(a)] = {"why": why, "until": now + COOL_DOWN}
    d.set_meta("down", down)


def unavailable(d, a: dict | None, now: float | None = None) -> tuple[str, float | None] | None:
    """Why a worker can't start anything now, and until when (None: until someone changes it)."""
    now = now or time.time()
    if not a or not a["enabled"]:
        return "Its worker was removed or turned off.", None
    if c := capped(a, d.get_meta("plans"), now):
        return c
    down = (d.get_meta("down") or {}).get(_platform(a))
    if down and down["until"] > now:
        return down["why"], down["until"]
    return None


# ---------- what a worker may be given ----------

def premium(a: dict) -> bool:
    return any(m in a["model"].lower() for m in ("opus", "fable"))


def unfit(a: dict, t: dict, authors=()) -> str | None:
    """Why this worker shouldn't get this task, whoever is free. `t` is a task or the fields for one."""
    if a["is_pm"] or not a["enabled"]:
        return "is turned off"
    if not folder_allowed(a, t["cwd"]):
        return "isn't allowed in that folder"
    if t.get("homelab") and not a["homelab"]:
        return "has no homelab access"
    if a["tier"] == "free" and t.get("private") != 0:
        return "runs on a free model whose provider may keep what it reads, and the task isn't marked as not private"
    if premium(a) and t.get("difficulty") != "hard":
        return f"runs {a['model']}, which is only for hard or risky work"
    if a["id"] in authors:
        return "wrote it"
    return None


def pick(d, t: dict, role: str = "", platform: str = "", now: float | None = None) -> tuple[dict, str]:
    """The cheapest worker for a task, and why that one. Of equals, the one with the least to do."""
    plans, fits = d.get_meta("plans"), []
    for a in d.agents():
        p = adapters.get(a["adapter"])
        if (unfit(a, t) or unavailable(d, a, now)
                or role and role.lower() not in (a["id"], a["nick"].lower()) and role.lower() not in a["role"].lower()
                or platform and platform.lower() not in (p.id, p.label.lower())):
            continue
        fits.append(a)
    # Small models only get easy work, and hard work goes to the strongest, unless the role or platform leaves no choice.
    level = t.get("difficulty") or "normal"
    strong = [a for a in fits if premium(a)] if level == "hard" else \
        [a for a in fits if level == "easy" or a["tier"] in ("plan", "paid")]
    if not role and level != "easy":   # a reviewer or writer isn't who builds things
        strong = [a for a in strong if not any(w in a["role"].lower() for w in ("review", "test", "writ"))] or strong
    choice = strong or ([a for a in fits if a["tier"] in ("plan", "paid")] if level == "hard" else []) or fits
    if not choice:
        raise ValueError("No worker that is free to start fits this task. See workers() for limits and who is unavailable.")
    if not role and not platform and level != "easy" and not strong and all(COST[a["tier"]] < 2 for a in choice):
        raise ValueError("Only small models are available for this now. Name one if it is simple enough, or wait.")
    open_ = d.tasks("open")
    key = lambda a: (COST[a["tier"]] + (0.5 if strained(a, plans, now) else 0),  # noqa: E731
                     sum(t["agent"] == a["id"] for t in open_), a["sort"])
    best = min(choice, key=key)
    why = f"cheapest fit for {level} work: {best['tier']}"
    if busy := sorted({adapters.get(a["adapter"]).label for a in choice if a is not best and strained(a, plans, now)
                       and not strained(best, plans, now)}):
        why += f", and the {' and '.join(busy)} plan is running low"
    return best, why


def successor(d, t: dict, now: float, authors=()) -> dict | None:
    """Who takes over a task: the next one in its first worker's fallback list that may have it and can start."""
    tried = [x["agent"] for x in t["attempts"]] or [t["agent"]]
    first = d.agent(tried[0])
    for i in (first or {}).get("fallback") or []:
        a = d.agent(i)
        if a and i not in tried and i != t["agent"] and not unfit(a, t, authors) and not unavailable(d, a, now):
            return a
    return None


# ---------- reviews ----------

def settled(t: dict) -> bool:
    """Ended, its changes collected, and reviewed if that was asked for."""
    return bool(t["collected"] and (not t["review"] or t["reviewed"]))


def authors(d, t: dict) -> set[str]:
    """Who worked on the task that this one reviews."""
    p = d.task(t["review_of"]) if t.get("review_of") else None
    return {p["agent"], *(x["agent"] for x in p["attempts"])} if p else set()


def reviewers(d, t: dict, now: float) -> list[tuple[str, dict]]:
    """("review" | "test", worker) for a finished task. A role whose worker is turned off is skipped."""
    out, wrote = [], {t["agent"], *(x["agent"] for x in t["attempts"])}
    for kind, word in (("review", "reviewer"), ("test", "tester")):
        main = d.agent(word) or next((a for a in d.agents() if word in a["role"].lower()), None)
        if not main or not main["enabled"]:
            continue
        line = [a for a in (main, *(d.agent(i) for i in main["fallback"])) if a and not unfit(a, t, wrote)]
        ready = [a for a in line if not unavailable(d, a, now)]
        if line:
            out.append((kind, (ready or line)[0]))
    return out


def review_brief(kind: str, t: dict) -> str:
    """The goal of a review task. Its folder is a copy with the changes of task `t` committed in it."""
    files = "\n".join(f"- {f['path']} ({f['status']})" for f in t["files"][:60])
    if len(t["files"]) > 60:
        files += f"\n- and {len(t['files']) - 60} more"
    checks = "\n".join(f"- {'passed' if x['passed'] else 'FAILED'}: {x['command']} {x['details']}"[:400] for x in t["tests"]) or "- none"
    head = (f"Task #{t['id']} changed this project. The changes are committed here: `git diff {t['base']} HEAD` shows them.\n\n"
            f"### What was asked\n{t['brief'][:18_000]}\n\n### Done when\n" + ("\n".join(f"- {c}" for c in t["criteria"]) or "- not given")
            + f"\n\n### What its worker said\n{(t['result'] or 'Nothing.')[:4000]}\n\n### Checks its worker reported\n{checks}\n\n### Files\n{files}\n\n### Your part\n")
    if kind == "review":
        return head + ("Review the diff. Look for bugs, security problems, missed requirements and unrelated changes. Read the code "
                       "around it where you need to. Report only what matters, each with file, line and what goes wrong. Don't fix "
                       "anything.")
    return head + ("Check that it works. Run the project's tests and try each \"done when\" point for real, including a case "
                   "that should fail. Don't trust the reported checks. Don't fix anything.")
