"""The sprint board. A card's column is worked out from the task's state: nothing is stored, and nothing is dragged.

Standard library only, like db.py."""
from __future__ import annotations

from . import goals
from .db import DB, OPEN, reviewed_task

COLUMNS = (("planned", "Planned"), ("waiting", "Waiting"), ("running", "Running"), ("needs_you", "Needs you"),
           ("checking", "Checking"), ("done", "Done"))
ASKS = ("needs_ok", "needs_you")


def column(t: dict, reviews: list[dict] = ()) -> str:
    """The column of a task, given its reviews and tests. Planned is for backlog items, which aren't tasks yet."""
    status = t["status"]
    if status in ASKS or any(r["status"] in ASKS for r in reviews):
        return "needs_you"
    if status == "waiting":
        return "waiting"
    if status in ("queued", "running"):
        return "running"
    # done, failed or cancelled
    if (not t["collected"] or t["sidus_check"].get("state") == "pending" or t["review"] and not t["reviewed"]
            or any(r["status"] in OPEN for r in reviews)):
        return "checking"
    if t["branch"] and t["merge"] not in ("merged", "discarded"):
        return "needs_you"   # merge or discard
    return "done"


def cards(d: DB) -> list[dict]:
    """Backlog items and tasks. Reviews and tests are inside their task, and a retried task is left out unless it
    still has a branch to deal with. Script runs are left out, as in db.tasks()."""
    tasks = sorted(d.tasks(limit=100_000), key=lambda t: t["id"])
    by_id = {t["id"]: t for t in tasks}
    retried = {(t["retry_of"], t["milestone"]) for t in tasks if t["retry_of"]}
    hidden = {t["id"] for t in tasks
              if (t["id"], t["milestone"]) in retried and goals.left_to_retry(t | {"retried": True})}

    top, under = [], {}
    for t in tasks:
        if t["id"] in hidden:
            continue
        of = reviewed_task(t, by_id.get)
        if of in by_id and of not in hidden:
            under.setdefault(of, []).append(t)
        elif not of or t["status"] in OPEN:   # an open review of a retried task still shows
            top.append(t)

    nicks = {a["id"]: a["nick"] for a in d.agents()}

    def view(t: dict, reviews: list[dict] = ()) -> dict:
        return {k: t[k] for k in ("id", "title", "status", "milestone", "priority", "due", "verdict")} | {
            "type": "task", "column": column(t, reviews), "agent": nicks.get(t["agent"], t["agent"])}

    out = [{"type": "backlog", "id": x["id"], "title": x["text"], "column": "planned",
            "milestone": x["milestone"], "priority": x["priority"], "due": x["due"]} for x in d.backlog()]
    out += [view(t, under.get(t["id"], [])) | {"reviews": [view(r) for r in under.get(t["id"], [])]}
            for t in reversed(top)]
    return sorted(out, key=lambda c: c["priority"])   # stable: newest tasks first within a priority


def board(d: DB) -> dict:
    return {"columns": [list(c) for c in COLUMNS], "cards": cards(d),
            "goals": [g | {"milestones": goals.milestones(d, g["id"])} for g in goals.goals(d)]}
