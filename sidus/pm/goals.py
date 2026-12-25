"""Goals and their milestones. A sprint is a milestone with dates.

Standard library only, like db.py."""
from __future__ import annotations

from . import routing, worktrees
from .db import DB, PLAN_STATUSES, check_date, check_priority

GOAL_FIELDS = ("title", "note", "status", "priority", "due", "project_id")
MILESTONE_FIELDS = ("goal", "title", "note", "starts", "due", "priority", "status", "position")


def _clean(d: DB, fields: dict, allowed: tuple) -> dict:
    if bad := set(fields) - set(allowed):
        raise ValueError(f"Can't set {', '.join(sorted(bad))}")
    out = dict(fields)
    for k, v in out.items():
        if k == "title":
            out[k] = (v or "").strip()
            if not 1 <= len(out[k]) <= 200:
                raise ValueError("A title is 1 to 200 characters.")
        elif k == "note":
            out[k] = (v or "").strip()
            if len(out[k]) > 10_000:
                raise ValueError("A note is up to 10,000 characters.")
        elif k == "status" and v not in PLAN_STATUSES:
            raise ValueError(f"A status is one of {', '.join(PLAN_STATUSES)}.")
        elif k == "priority":
            out[k] = check_priority(v)
        elif k in ("starts", "due"):
            out[k] = check_date(v)
        elif k == "project_id" and v is not None and type(v) is not int:
            raise ValueError("A project id is a whole number.")
        elif k == "position" and not isinstance(v, int):
            raise ValueError("A position is a whole number.")
        elif k == "goal" and not goal(d, v):
            raise ValueError(f"Goal {v} doesn't exist.")
    return out


def _insert(d: DB, table: str, row: dict) -> int:
    return d.con.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values())).lastrowid


def _update(d: DB, table: str, item_id: int, row: dict) -> None:
    if row:
        d.con.execute(f"UPDATE {table} SET {','.join(f'{k}=?' for k in row)} WHERE id=?", (*row.values(), item_id))


def goal(d: DB, goal_id: int) -> dict | None:
    r = d.q("SELECT * FROM goals WHERE id=?", (goal_id,))
    return r[0] if r else None


def goals(d: DB) -> list[dict]:
    return d.q("SELECT * FROM goals ORDER BY priority, id")


def _log(d: DB, by: str, what: str, row: dict | None = None) -> None:
    """The activity log is in pm.db, which agents can't reach. It cuts long lines, so a note is logged as its length
    and the title goes last: every changed field is recorded."""
    parts = [f"note=({len(v)} characters)" if k == "note" else f"{k}={v!r}"
             for k, v in sorted((row or {}).items(), key=lambda kv: kv[0] == "title")]
    d.log("plan", f"{by}: {what}" + (" " + ", ".join(parts) if parts else ""))


def create_goal(d: DB, title: str, *, by: str = "owner", **fields) -> dict:
    with d.tx():
        new, row = insert_goal(d, title, **fields)
    _log(d, by, f"created goal {new['id']}:", row)
    return new


def insert_goal(d: DB, title: str, **fields) -> tuple[dict, dict]:
    """create_goal without the commit and the log line: the goal, and the values given. Call it inside tx()."""
    row = _clean(d, {**fields, "title": title}, GOAL_FIELDS)
    return goal(d, _insert(d, "goals", row)), row


def update_goal(d: DB, goal_id: int, *, by: str = "owner", **fields) -> dict:
    if not goal(d, goal_id):
        raise KeyError(goal_id)
    row = _clean(d, fields, GOAL_FIELDS)
    with d.tx():
        _update(d, "goals", goal_id, row)
    _log(d, by, f"changed goal {goal_id}:", row)
    return goal(d, goal_id)


def _drop_milestone(d: DB, milestone_id: int) -> None:
    for table in ("tasks", "backlog"):
        d.con.execute(f"UPDATE {table} SET milestone=NULL WHERE milestone=?", (milestone_id,))
    d.con.execute("DELETE FROM milestones WHERE id=?", (milestone_id,))


def delete_goal(d: DB, goal_id: int, *, by: str = "owner") -> None:
    """With its milestones. Their tasks and backlog items stay, without a milestone. Only the owner's web API calls this."""
    with d.tx():
        current = goal(d, goal_id)
        if not current:
            raise KeyError(goal_id)
        for m in milestones(d, goal_id):
            _drop_milestone(d, m["id"])
        d.con.execute("DELETE FROM goals WHERE id=?", (goal_id,))
    _log(d, by, f"deleted goal {goal_id} ({current['title']}) and its milestones")


def delete_milestone(d: DB, milestone_id: int, *, by: str = "owner") -> None:
    with d.tx():
        current = milestone(d, milestone_id)
        if not current:
            raise KeyError(milestone_id)
        _drop_milestone(d, milestone_id)
    _log(d, by, f"deleted milestone {milestone_id} ({current['title']})")


def milestone(d: DB, milestone_id: int) -> dict | None:
    r = d.q("SELECT * FROM milestones WHERE id=?", (milestone_id,))
    return r[0] if r else None


def milestones(d: DB, goal_id: int) -> list[dict]:
    return d.q("SELECT * FROM milestones WHERE goal=? ORDER BY position, id", (goal_id,))


def create_milestone(d: DB, goal_id: int, title: str, *, by: str = "owner", **fields) -> dict:
    """A new one goes last unless a position is given."""
    with d.tx():
        new, row = insert_milestone(d, goal_id, title, **fields)
    _log(d, by, f"created milestone {new['id']}:", row)
    return new


def insert_milestone(d: DB, goal_id: int, title: str, **fields) -> tuple[dict, dict]:
    """create_milestone without the commit and the log line, like insert_goal."""
    row = _clean(d, {**fields, "goal": goal_id, "title": title}, MILESTONE_FIELDS)
    row.setdefault("position", max((m["position"] for m in milestones(d, goal_id)), default=0) + 1)
    return milestone(d, _insert(d, "milestones", row)), row


def task_done(t: dict) -> bool:
    """Done for a milestone: settled, and nothing left on a branch."""
    return routing.settled(t) and (not t["branch"] or t["merge"] == "merged")


def unfinished(d: DB, milestone_id: int) -> list[int]:
    """The milestone's tasks that aren't done."""
    rows = d.q("""SELECT id, collected, review, reviewed, repo, branch, base_branch, "merge",
                  EXISTS (SELECT 1 FROM tasks r WHERE r.retry_of=t.id AND r.milestone=t.milestone) AS retried
                  FROM tasks t WHERE milestone=? ORDER BY id""", (milestone_id,))
    return [t["id"] for t in rows if not (task_done(t) or left_to_retry(t))]


def left_to_retry(t: dict) -> bool:
    """A task with a retry in its milestone is left to the retry, unless it has a branch that is neither discarded
    nor merged into the one it started from."""
    return bool(t["retried"] and (not t["branch"] or t["merge"] in ("merged", "discarded") or _landed(t)))


def _landed(t: dict) -> bool:
    """The branch a retried task left is in its base branch, as after its retry's merge. False if git can't tell."""
    return bool(routing.settled(t) and t["base_branch"]
                and worktrees.built_on({"repo": t["repo"], "branch": t["base_branch"]}, t))


def update_milestone(d: DB, milestone_id: int, *, owner: bool = False, by: str = "owner", **fields) -> dict:
    """owner: the signed-in owner asked for this. Only they can close one that has unfinished tasks."""
    row = _clean(d, fields, MILESTONE_FIELDS)
    with d.tx():   # no task can be added or reopened between the check and the change
        current = milestone(d, milestone_id)
        if not current:
            raise KeyError(milestone_id)
        closing = current["status"] == "open" and row.get("status", "open") != "open"
        if closing and not owner and (left := unfinished(d, milestone_id)):
            raise ValueError(f"Only the owner can close a milestone with unfinished tasks: {', '.join(f'#{i}' for i in left[:20])}.")
        _update(d, "milestones", milestone_id, row)
        if row.get("status") == "done" != current["status"]:
            d.add_event("milestone.done", {"milestone": milestone_id}, f"milestone {milestone_id} done")
    _log(d, by, f"changed milestone {milestone_id}:", row)
    return milestone(d, milestone_id)
