"""The sprint board. A card's column is worked out from the task's state: nothing is stored, and nothing is dragged.

Standard library only, like db.py."""
from __future__ import annotations

import os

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


def resolver(d: DB, projects: list[dict]):
    """A function giving the project id of a task or backlog item, or None. A backlog item's own project comes first,
    then the project of its milestone's goal. For a task it is the other way round: the goal, then the project of the
    backlog item it handed out. A task without either belongs to the deepest project folder holding its
    cwd. A project that no longer exists counts as none."""
    ids = {p["id"] for p in projects}
    of_goal = {g["id"]: g["project_id"] for g in goals.goals(d)}
    of_milestone = {m["id"]: of_goal.get(m["goal"]) for m in d.q("SELECT id, goal FROM milestones")}
    folders = sorted(((p["folder"].rstrip("/"), p["id"]) for p in projects if p["folder"]), key=lambda x: -len(x[0]))

    def project_of(item: dict) -> int | None:
        own, goal = item.get("project_id"), of_milestone.get(item.get("milestone"))
        for pid in (goal, own) if "cwd" in item else (own, goal):
            if pid in ids:
                return pid
        cwd = os.path.normpath(item["cwd"]) if item.get("cwd") else ""
        return next((pid for folder, pid in folders if cwd == folder or cwd.startswith(folder + "/")), None)
    return project_of


def cards(d: DB, projects: list[dict] = ()) -> list[dict]:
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

    project_of = resolver(d, projects)

    def view(t: dict, reviews: list[dict] = ()) -> dict:
        return {k: t[k] for k in ("id", "title", "status", "milestone", "priority", "due", "verdict")} | {
            "type": "task", "project": project_of(t), "column": column(t, reviews), "agent": nicks.get(t["agent"], t["agent"])}

    out = [{"type": "backlog", "id": x["id"], "title": x["text"], "column": "planned", "project": project_of(x),
            "milestone": x["milestone"], "priority": x["priority"], "due": x["due"]} for x in d.backlog()]
    out += [view(t, under.get(t["id"], [])) | {"reviews": [view(r) for r in under.get(t["id"], [])]}
            for t in reversed(top)]
    return sorted(out, key=lambda c: c["priority"])   # stable: newest tasks first within a priority


def board(d: DB, projects: list[dict] = (), project: str = "") -> dict:
    """project: a project id, "none" for work in no project, or empty for everything. Goals are not filtered: the
    cards' milestone menus need them all."""
    out = cards(d, projects)
    if project:
        want = None if project == "none" else int(project)
        out = [c for c in out if c["project"] == want]
    return {"columns": [list(c) for c in COLUMNS], "cards": out,
            "goals": [g | {"milestones": goals.milestones(d, g["id"])} for g in goals.goals(d)]}
