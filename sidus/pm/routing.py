"""Who does a task: plan limits, cost, what a worker may be given, and who takes over when it can't go on.

No model is involved. Standard library only, like db.py."""
from __future__ import annotations

import json
import time

from . import adapters, access, connections
from .db import reviewed_task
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
    return a["adapter"] if a["adapter"] in ("claude", "codex", "gemini") else a["id"]


def mark_down(d, a: dict, why: str, now: float) -> None:
    down = {k: v for k, v in (d.get_meta("down") or {}).items() if v["until"] > now}
    down[_platform(a)] = {"why": why, "until": now + COOL_DOWN}
    d.set_meta("down", down)


def month_used(d, agent_id: str, since: float, until: float = float("inf")) -> int:
    """Tokens a worker used in runs started between `since` and `until`, including on tasks that moved on and ones still running."""
    running, used = d.get_meta("running_tokens") or {}, 0
    for t in d.q("SELECT id, agent, started, tokens, attempts FROM tasks WHERE started>? OR attempts!='[]'", (since,)):
        used += sum(x.get("tokens") or 0 for x in json.loads(t["attempts"] or "[]")
                    if x["agent"] == agent_id and since < (x.get("started") or 0) < until)
        if t["agent"] == agent_id and since < (t["started"] or 0) < until:
            seen = running.get(str(t["id"]))   # [started, tokens]: a reading from an earlier run of the task doesn't count
            used += t["tokens"] if t["tokens"] is not None else seen[1] if seen and seen[0] == t["started"] else 0
    return used


def unavailable(d, a: dict | None, now: float | None = None) -> tuple[str, float | None] | None:
    """Why a worker can't start anything now, and until when (None: until someone changes it)."""
    now = now or time.time()
    if not a or not a["enabled"]:
        return "Its worker was removed or turned off.", None
    if a.get("month_tokens"):
        if month_used(d, a["id"], now - 30 * 86400) >= a["month_tokens"]:
            return f"{a['nick']} has used its budget of {a['month_tokens']:,} tokens for 30 days.", now + 3600
    if c := capped(a, d.get_meta("plans"), now):
        return c
    down = (d.get_meta("down") or {}).get(_platform(a))
    if down and down["until"] > now:
        return down["why"], down["until"]
    return None


# ---------- what a worker may be given ----------

def premium(a: dict) -> bool:
    return any(m in a["model"].lower() for m in ("opus", "fable"))


def full_homelab(agent_id: str) -> bool:
    """The one worker with the full homelab key. It gets only homelab tasks that name it, and keeps them: they never move
    to another worker, and no other worker's task moves to it."""
    from ..config import settings   # not at the top: agents' MCP servers load this
    return bool(agent_id) and agent_id == settings.homelab_worker


def unfit(a: dict, t: dict, authors=()) -> str | None:
    """Why this worker shouldn't get this task, whoever is free. `t` is a task or the fields for one."""
    if a["is_pm"] or not a["enabled"]:
        return "is turned off"
    if bool(t.get("operator")) != bool(a.get("operator")):
        return "only takes operator tasks" if a.get("operator") else "isn't an operator"
    if no := access.release_refuses(a, t):
        return no
    if not a.get("operator") and t.get("kind") == "code" and not access.grants(a, t)["code"]:
        return "isn't allowed to change project code"
    if not folder_allowed(a, t["cwd"]):
        return "isn't allowed in that folder"
    if t.get("homelab") and not access.grants(a, t)["homelab"]:
        return "has no homelab access"
    if full_homelab(a["id"]) and not t.get("homelab"):
        return "only takes homelab tasks"
    if a["tier"] == "free" and t.get("private") != 0:
        return "runs on a free model whose provider may keep what it reads, and the task isn't marked as not private"
    if premium(a) and t.get("difficulty") != "hard":
        return f"runs {a['model']}, which is only for hard or risky work"
    if a["id"] in authors:
        return "wrote it"
    return None


def pick(d, t: dict, role: str = "", platform: str = "", now: float | None = None) -> tuple[dict, str]:
    """The cheapest worker for a task, and why that one. Of equals, the one with the least to do. One that would bring its
    own connections is never picked: delegate() has to name its id as `worker`."""
    plans, fits = d.get_meta("plans"), []
    for a in d.agents():
        p = adapters.get(a["adapter"])
        if (full_homelab(a["id"]) or a["release"] and not role or connections.needs(d, a, t) or unfit(a, t) or unavailable(d, a, now)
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
    if not role and not platform and level != "easy" and not strong and all(COST[a["tier"]] < 2 for a in choice) \
            and any(COST[a["tier"]] >= 2 for a in d.agents() if a["enabled"] and not a["is_pm"]):   # a team without any uses what it has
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
    if t.get("thread") or t.get("operator"):
        return None   # the question was for that member; and nobody else runs as root
    tried = [x["agent"] for x in t["attempts"]] or [t["agent"]]
    if any(full_homelab(i) or (d.agent(i) or {}).get("release") for i in (t["agent"], *tried)):
        return None   # it waits for its own worker
    if any(connections.needs(d, d.agent(i), t) for i in (t["agent"], *tried)):
        return None   # nobody else has that worker's connections
    first = d.agent(tried[0])
    for i in (first or {}).get("fallback") or []:
        a = d.agent(i)
        if a and not full_homelab(i) and not a["release"] and i not in tried and i != t["agent"] and not connections.needs(d, a, t) \
                and not unfit(a, t, authors) and not unavailable(d, a, now):
            return a
    return None


# ---------- reviews ----------

def settled(t: dict) -> bool:
    """Ended, its changes collected, and reviewed if that was asked for."""
    return bool(t["collected"] and (not t["review"] or t["reviewed"]))


def wrote(d, t: dict) -> set[str]:
    """Who worked on a task. If its branch holds a conflict resolution, also everyone whose work that is about: the
    tasks it retries, was built on or comes after, and theirs."""
    try:
        deep = bool(t["conflict_of"] or resolutions(d, t))
    except (ValueError, OSError):
        deep = True   # git can't tell
    out, seen, todo = set(), set(), [t]
    while todo:
        x = todo.pop()
        if not x or x["id"] in seen:
            continue
        seen.add(x["id"])
        out |= {x["agent"], *(y["agent"] for y in x["attempts"])}
        if deep:
            todo += [d.task(i) for i in (x["retry_of"], *(i for i, _ in x["built_from"])) if i]
            # What was merged or discarded before this one started isn't in its branch; what it was built on is above.
            todo += [y for y in map(d.task, x["after"]) if y and y["kind"] == "code" and y["merge"] not in ("merged", "discarded")]
    return out


def resolutions(d, t: dict) -> dict[int, str]:
    """The other conflict tasks whose resolution the task's branch holds and the branch it goes into doesn't:
    {task id: its newest commit in there}. Raises ValueError if git can't read the branches."""
    from . import worktrees   # db.py loads this module, and stays light
    if not t["branch"] or not t["repo"] or t["merge"] in ("merged", "discarded"):
        return {}
    tasks = {x["id"]: x for x in d.conflict_tasks() if x["id"] != t["id"] and x["repo"] == t["repo"]}
    # Where it was built on them, where discarded ones ended, and where the others are now.
    at = [(i, sha) for i, sha in (*t["built_from"], *(d.get_meta("discarded_heads") or [])) if i in tasks]
    at += [(i, f"refs/heads/{x['branch']}") for i, x in tasks.items() if x["branch"] and x["merge"] not in ("merged", "discarded")]
    if not at:
        return {}
    (head, live), out = worktrees.heads(t), {}
    for i, ref in at:
        sha = worktrees.git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", cwd=t["repo"], ok=(0, 1)).strip()
        began = tasks[i]["built_from"][-1][1] if tasks[i]["built_from"] else None
        if sha and sha != began and worktrees.holds(t["repo"], head, sha) and not worktrees.holds(t["repo"], live, sha) \
                and not (i in out and worktrees.holds(t["repo"], out[i], sha)):
            out[i] = sha
    return out


def authors(d, t: dict) -> set[str]:
    """Who worked on the task that this one reviews."""
    of = reviewed_task(t, d.task)
    return wrote(d, d.task(of)) if of else set()


def serving(d, word: str) -> dict | None:
    """The worker who is the reviewer or tester ("reviewer", "tester"), turned off or not."""
    return d.agent(word) or next((a for a in d.agents() if a["enabled"] and word in a["role"].lower()), None)


def reviewers(d, t: dict, now: float) -> list[tuple[str, dict]]:
    """("review" | "test", worker) for a finished task; a test only with a stated risk or when asked for. A role whose
    worker is turned off is skipped."""
    out, by = [], wrote(d, t)
    kinds = [("review", "reviewer")] + ([("test", "tester")] if t["risk"] or t["tester"] else [])
    for kind, word in kinds:
        main = serving(d, word)
        if not main or not main["enabled"]:
            continue
        spec = {**t, "kind": "read", "review_of": t["id"]}   # a review reads a code task; it does not change the project
        line = [a for a in (main, *(d.agent(i) for i in main["fallback"])) if a and not full_homelab(a["id"]) and not unfit(a, spec, by)]
        ready = [a for a in line if not unavailable(d, a, now)]
        if line:
            out.append((kind, (ready or line)[0]))
    return out


def review_brief(kind: str, t: dict, held: list[dict] = ()) -> str:
    """The goal of a review task. Its folder is a copy with the changes of task `t` committed in it. `held`: the conflict
    tasks whose resolution it was built on (resolutions()), which the diff from its base doesn't show."""
    files = "\n".join(f"- {f['path']} ({f['status']})" for f in t["files"][:60])
    if len(t["files"]) > 60:
        files += f"\n- and {len(t['files']) - 60} more"
    checks = "\n".join(f"- {'passed' if x['passed'] else 'FAILED'}: {x['command']} {x['details']}"[:400] for x in t["tests"]) or "- none"
    head = (f"Task #{t['id']} changed this project. The changes are committed here: `git diff {t['base']} HEAD` shows them.\n\n"
            f"### What was asked\n{t['brief'][:18_000]}\n\n### Done when\n" + ("\n".join(f"- {c}" for c in t["criteria"]) or "- not given")
            + f"\n\n### What its worker said\n{(t['result'] or 'Nothing.')[:4000]}\n\n### Checks its worker reported\n{checks}\n\n### Files\n{files}\n\n### Your part\n")
    if t["conflict_of"]:
        head += (f"This merges {t['base_branch'] or 'the live branch'} into the work of task #{t['conflict_of']}, with the conflicts resolved by hand. "
                 "`git log -1 --merges -p --cc` shows where the result differs from both sides. Check that nothing either side "
                 "meant is lost, also in files without conflict markers: deleted, renamed or binary ones.\n\n")
    for x in held:
        head += (f"The branch also holds how task #{x['id']} resolved the conflicts of task #{x['conflict_of']}, and approving this approves "
                 f"that too. `git diff {x['base']} HEAD` shows it all, and `git log --merges -p --cc {x['base']}..HEAD` where a resolution "
                 "differs from both sides. Check that nothing either side meant is lost, also in deleted, renamed or binary files.\n\n")
    if kind == "review":
        return head + ("Review the diff. Look for bugs, security problems, missed requirements and unrelated changes. Read the code "
                       "around it where you need to. Report only what matters, each with file, line and what goes wrong. Don't fix "
                       "anything.")
    return head + ("Check that it works. Run the project's tests and try each \"done when\" point for real, including a case "
                   "that should fail. Don't trust the reported checks. Don't fix anything.")
