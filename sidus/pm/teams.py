"""Changes a manager (the project manager's chat) makes to its team, while the owner's pm_team setting is on: add a
worker from the hire template within hires.check_budget, turn one off and on again, change its role, and give a task
that hasn't started to someone else.

Every change needs a reason and is a row in team_changes, which is append-only: an undo is a new row. What isn't an
argument here can't be changed here: approval, access, an existing worker's model, limits, folders, SOUL.md and settings
stay the owner's.
The checks and the change are one write transaction, so use its `con`: d.x and d.log would commit half of it."""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from pathlib import Path

from . import db as pmdb
from . import connections, hires, memory, routing, souls, threads

PER_DAY = 10               # changes by the manager in 24 hours, its undos included
WHY_MAX = NOTE_MAX = 600
ROLE_MAX = 60
CHECKERS = ("reviewer", "tester")   # as in routing.reviewers
OWNERS_ROLES = ("review", "test", "manag", "operator", "homelab")   # in a role, these claim a say or access
NOT_MOVED = {"review_of": "a review", "homelab": "a homelab task", "operator": "an operator task", "thread": "an answer",
             "hook": "a webhook's task", "scheduled": "a scheduled task"}


# ---------- checks ----------

def _text(value, name: str, limit: int, least: int = 1) -> str:
    from ..notify.telegram import scrub   # not at the top: it reads the settings
    v = scrub(" ".join(pmdb.printable(str(value or "")).split()))
    if not least <= len(v) <= limit:
        raise ValueError(f"{name} is {least} to {limit} characters.")
    return v


def _text_block(value: str, name: str, limit: int) -> str:
    """Like _text, but it may have several lines."""
    from ..notify.telegram import scrub   # not at the top: it reads the settings
    v = scrub(value)
    if not 1 <= len(v) <= limit:
        raise ValueError(f"{name} is 1 to {limit} characters.")
    return v


def _allowed(d, by: str, now: float, *, preset: bool = False) -> None:
    """preset: tailoring a preset's worker, which the templates setting covers instead of pm_team."""
    from . import automation, policy, sandbox   # policy loads the runner's modules
    if by not in ("pm", "owner"):
        raise ValueError("A team change is by pm or owner.")
    if preset:
        if by == "pm" and not automation.templates(d):
            raise ValueError("Business templates are off. Only the owner can turn them on.")
    elif policy.get_settings(d)["pm_team"] is not True:
        raise ValueError("Team changes are off. Only the owner can turn them on, in Settings > Automation.")
    if not sandbox.enabled():   # an unboxed worker could read the project manager's token
        raise ValueError("The sandbox is off (SIDUS_SANDBOX), so the team can't be changed.")
    if by == "pm" and d.q("SELECT COUNT(*) AS n FROM team_changes WHERE by='pm' AND at>?", (now - 86400,))[0]["n"] >= PER_DAY:
        raise ValueError(f"You can make {PER_DAY} team changes a day.")


def _worker(d, agent_id: str) -> dict:
    """A worker that a manager may change at all."""
    a = d.agent(agent_id)
    if not a:
        raise ValueError(f"No worker with id {agent_id}.")
    kind = ("the project manager" if a["is_pm"] else "an operator" if a["operator"] else "the release agent" if a["release"]
            else "the full-homelab worker" if routing.full_homelab(a["id"]) else None)
    if kind:
        raise ValueError(f"{a['nick']} is {kind}. Only the owner can change that.")
    return a


def _no_checker(d, a: dict) -> None:
    """Also someone with that role who isn't serving now: they could be next."""
    if any(w in a["role"].lower() or (routing.serving(d, w) or {}).get("id") == a["id"] for w in CHECKERS):
        raise ValueError(f"{a['nick']} is a reviewer or tester. Only the owner can change that.")


def _can_retire(d, a: dict) -> None:
    if not a["enabled"]:
        raise ValueError(f"{a['nick']} is already off.")
    if d.q(f"SELECT 1 FROM tasks WHERE agent=? AND status IN ({','.join('?' * len(pmdb.OPEN))})", (a["id"], *pmdb.OPEN)):
        raise ValueError(f"{a['nick']} has open tasks. Move them or let them finish first.")
    if d.q("SELECT 1 FROM schedules WHERE owner=?", (a["id"],)):
        raise ValueError(f"{a['nick']} has scheduled tasks. Only the owner can give them to someone else.")


def _can_restore(d, a: dict, by: str) -> None:
    if a["enabled"]:
        raise ValueError(f"{a['nick']} is already on.")
    if by == "pm" and not a["retired"]:
        raise ValueError(f"{a['nick']} wasn't turned off by you. Only the owner can turn it on.")
    if by == "pm" and a["id"] in hires.added(d):
        hires.check_budget(d, a["id"])
    pmdb._can_enable({**a, "enabled": 1})


def open_role(role) -> str:
    """The role, cleaned, if it isn't one that only the owner gives."""
    role = _text(unicodedata.normalize("NFKC", str(role or "")), "role", ROLE_MAX, 2)
    letters = re.sub(r"[\W_]", "", role.casefold())   # "Re-viewer" too
    if any(w in letters for w in OWNERS_ROLES):
        raise ValueError("Only the owner can give someone a review, test, manager, operator or homelab role.")
    return role


def _new_role(d, role, but: str = "") -> str:
    role = open_role(role)
    # A question to a role goes to whoever has it, before anyone with that name (threads.recipient).
    if role.casefold() == threads.OWNER or any(role.casefold() in (x["id"].casefold(), x["nick"].casefold())
                                               for x in d.agents() if x["id"] != but):
        raise ValueError(f"{role} is someone's name, so it can't be a role.")
    return role


def _check_folder(d, base, folder: str, own: bool) -> None:
    """Whether a manager may give a new worker this folder. own: it is the worker's own in the agents' folder, which can
    be outside every workspace."""
    from . import manager_box   # these two read the settings
    from ..config import settings
    real = os.path.realpath(folder)
    if real != folder:
        raise ValueError(f"{folder} is a link to {real}, so it can't be a worker's folder.")
    if not own and not any(real.startswith(os.path.realpath(w).rstrip("/") + "/") for w in settings.workspaces):
        raise ValueError(f"{folder} isn't a folder inside a workspace.")
    if not own and not pmdb.folder_allowed(d.pm(), real):
        raise ValueError(f"You may not work in {folder}, so you can't give it to a worker.")
    if manager_box.holds_private(d, real):
        raise ValueError(f"{folder} holds Sidus's data or secrets. Only the owner can give it to a worker.")
    if at := manager_box.writable_near(d, base, real):
        raise ValueError(f"{folder} is in, or holds, {at}, which you can write to. Only the owner can give it to a worker.")


def _movable(d, task_id, statuses: tuple) -> dict:
    t = d.task(task_id)
    if not t:
        raise ValueError(f"No task #{task_id}.")
    if kind := next((name for key, name in NOT_MOVED.items() if (pmdb.reviewed_task(t, d.task) if key == "review_of" else t[key])), None):
        raise ValueError(f"#{t['id']} is {kind}, so it can't be moved.")
    if connections.needs(d, d.agent(t["agent"]), t):
        raise ValueError(f"#{t['id']} is for a worker with connections of its own, so it can't be moved.")
    if t["status"] not in statuses or t["started"]:
        raise ValueError(f"#{t['id']} can only be moved before it starts, and it is {t['status'].replace('_', ' ')}.")
    return t


# ---------- writing: inside the transaction ----------

def _set_agent(d, con, a: dict, values: dict, by: str) -> None:
    d.touch_agent(a, values)
    if "enabled" in values:
        values = {**values, "retired": int(by == "pm" and not values["enabled"])}
    con.execute(f"UPDATE agents SET {','.join(f'{k}=?' for k in values)} WHERE id=?", [*values.values(), a["id"]])


def _set_task(d, con, t: dict, a: dict, approved: float | None) -> None:
    """Give the task to `a`. One that waits for others stays so; one that is ready starts or asks the owner, as in
    Runner._ready, but in this transaction: a crash in between must not leave it queued without its approval."""
    status = t["status"]
    if status != "waiting":
        ask = not approved and (t["proposed"] or pmdb.needs_approval(a, d.get_meta("claude_pct"), d.get_meta("plans")))
        status = "needs_ok" if ask else "queued"
    con.execute("UPDATE tasks SET agent=?, approved=?, held=NULL, status=? WHERE id=?", (a["id"], approved, status, t["id"]))
    if status != t["status"]:
        d._event("task.status", t["id"], a["id"], t["status"], status)


def _record(con, now: float, *, by: str, action: str, agent: str, before: dict, after: dict, why: str, log: str,
            task: int | None = None, undoes: int | None = None) -> tuple[int, int]:
    """The row and its log line."""
    row = con.execute("INSERT INTO team_changes (by, action, agent, task, before, after, why, at, undoes) "
                      "VALUES (?,?,?,?,?,?,?,?,?)",
                      (by, action, agent, task, json.dumps(before), json.dumps(after), why, now, undoes)).lastrowid
    event = con.execute("INSERT INTO events (ts, kind, task, agent, text) VALUES (?,?,?,?,?)",
                        (now, "routing" if task else "approval", task, agent,
                         f"Team change #{row} by {_who(by)}: {log}. {why}"[:1000])).lastrowid
    return row, event


def _who(by: str) -> str:
    return "the project manager" if by == "pm" else "you"


def _get(d, change_id: int) -> dict:
    rows = d.q("SELECT * FROM team_changes WHERE id=?", (change_id,))
    if not rows:
        raise ValueError(f"No team change #{change_id}.")
    return {**rows[0], "before": json.loads(rows[0]["before"]), "after": json.loads(rows[0]["after"])}


def shown(c: dict) -> dict:
    """A change as the tools show it."""
    return {k: v for k, v in c.items() if v is not None} | {"at": time.strftime("%Y-%m-%d %H:%M", time.localtime(c["at"]))}


def recent(d, limit: int = 30) -> list[dict]:
    """The last changes, newest first, as the tools show them."""
    return [shown(c) for c in history(d, limit)]


def history(d, limit: int = 100) -> list[dict]:
    rows = d.q("SELECT c.*, u.id AS undone_by, o.action AS undoes_action FROM team_changes c "
               "LEFT JOIN team_changes u ON u.undoes=c.id LEFT JOIN team_changes o ON o.id=c.undoes "
               "ORDER BY c.id DESC LIMIT ?", (limit,))
    return [{**r, "before": json.loads(r["before"]), "after": json.loads(r["after"])} for r in rows]


def _decide(d, change_id: int, event: int) -> dict:
    """After the commit, with d.lock still held, so the indexer can't read the log line first."""
    c = _get(d, change_id)
    prefix = f"task:{c['task']}" if c["task"] else f"agent:{c['agent']}"
    lines = memory.changes(c["before"], c["after"], c["after"], prefix)
    what = f"task #{c['task']}" if c["task"] else f"agent {c['agent']}"
    memory.decide(d, f"{_who(c['by']).capitalize()} changed {what} (team change #{c['id']}, {c['action']}).\n"
                     + "\n".join(lines.values()) + f"\nWhy: {memory.secretless(c['why'])}",
                  lines, by=c["by"], events=[event], task=d.task(c["task"]) if c["task"] else None)
    return c


# ---------- the changes ----------
# Call these only for the project manager's own chat. Each returns its team_changes row.

def _change_agent(d, agent_id: str, action: str, why: str, plan) -> dict:
    """plan(a): checks the change and returns (new values, log text)."""
    why, now = _text(why, "why", WHY_MAX), time.time()
    with d.lock:
        with d.tx() as con:
            _allowed(d, "pm", now)
            a = _worker(d, agent_id)
            _no_checker(d, a)
            values, log = plan(a)
            _set_agent(d, con, a, values, "pm")
            ids = _record(con, now, by="pm", action=action, agent=a["id"], before={k: a[k] for k in values}, after=values,
                          why=why, log=log)
        return _decide(d, *ids)


def add(d, base, role: str, why: str, tier: str, folder: str = "") -> dict:
    """Make a worker from the hire template and turn it on. base: the agents' folder, where it gets a folder of its own
    if none is given. An undo turns it off."""
    why, now = _text(why, "why", WHY_MAX), time.time()
    if tier not in hires.AGENT_TIERS:
        raise ValueError(f"tier is one of {', '.join(hires.AGENT_TIERS)}. Only the owner can choose others.")
    if folder and not (os.path.isabs(folder) and os.path.isdir(folder)):
        raise ValueError(f"{folder} isn't a folder. Give its full path.")
    with d.lock:
        with d.tx() as con:
            _allowed(d, "pm", now)
            role = _new_role(d, role)
            hires.check_budget(d)
            config = dict(hires.TEMPLATE, role=role, nick=role, folders=[os.path.realpath(folder)] if folder else [])
            hires.set_option(d, config, hires.tier_option(d, tier))
            a = hires.make(d, config, base, enabled=True, by_pm=True,
                           check_folder=lambda f: _check_folder(d, base, f, own=not folder))
            souls.write(base, a, souls.default_soul(a))   # a removed worker with this id may have left one
            now = time.time()   # not before the worker's `created`, see hires.added
            ids = _record(con, now, by="pm", action="add", agent=a["id"], before={"enabled": 0}, after={"enabled": 1}, why=why,
                          log=f"{a['nick']} added ({hires.OPTIONS[config['option']][3]}, folder {a['folders'][0]})")
        return _decide(d, *ids)


def retire(d, agent_id: str, why: str) -> dict:
    """Turn a worker off. It keeps everything it has."""
    def plan(a: dict):
        _can_retire(d, a)
        return {"enabled": 0}, f"{a['nick']} turned off"
    return _change_agent(d, agent_id, "retire", why, plan)


def restore(d, agent_id: str, why: str) -> dict:
    """Turn on a worker that a manager retired."""
    def plan(a: dict):
        _can_restore(d, a, "pm")
        return {"enabled": 1}, f"{a['nick']} turned on"
    return _change_agent(d, agent_id, "restore", why, plan)


def change_role(d, agent_id: str, why: str, *, role: str | None = None, role_note: str | None = None) -> dict:
    """Change a worker's role, the note about it, or both. An empty note removes it."""
    def plan(a: dict):
        new = {}
        if role is not None:
            new["role"] = _new_role(d, role, a["id"])
        if role_note is not None:
            new["role_note"] = _text(role_note, "role_note", NOTE_MAX, 0)
        new = {k: v for k, v in new.items() if v != a[k]}
        if not new:
            raise ValueError("That changes nothing.")
        return new, f"{a['nick']}: " + ", ".join(f"{k} is now {v!r}" for k, v in new.items())
    return _change_agent(d, agent_id, "change_role", why, plan)


# What the owner may have set on a preset's worker. The project manager turns one on only while these are as the preset made
# them.
AS_MADE = ("adapter", "model", "tier", "server", "homelab", "operator", "folders", "max_tasks", "task_tokens",
           "task_minutes", "month_tokens", "auto", "fallback", "limits", "denied", "role_note")


def _preset_item(d, a: dict) -> dict:
    for r in d.q("SELECT items FROM template_applications WHERE undone IS NULL"):
        for i in json.loads(r["items"]):
            if i["kind"] == "worker" and i["id"] == a["id"] and i["values"]["created"] == a["created"]:
                return i
    raise ValueError(f"{a['nick']} wasn't added by an applied preset, so you can't tailor them.")


def tailor(d, base, agent_id: str, why: str, *, role: str | None = None, nick: str | None = None,
           strengths: str | None = None, about: str | None = None, turn_on: bool = False) -> dict:
    """The project manager adapts a worker that a preset added, and turns it on if the owner lets it decide hires.
    `about` is the "About this role" part of SOUL.md. What the owner changed stays theirs. An undo puts it back."""
    why, now = _text(why, "why", WHY_MAX), time.time()
    with d.lock:
        with d.tx() as con:
            _allowed(d, "pm", now, preset=True)
            a = _worker(d, agent_id)
            _no_checker(d, a)
            item = _preset_item(d, a)
            soul = souls.read(Path(base), a)["text"]
            made = {**item["values"], "soul": item["soul"]}   # plus every logged change since: what isn't the owner's
            for c in d.q("SELECT after FROM team_changes WHERE agent=? AND at>=? AND task IS NULL ORDER BY id",
                         (a["id"], a["created"])):
                made.update(json.loads(c["after"]))
            new = {}
            if role is not None:
                new["role"] = _new_role(d, role, a["id"])
            if nick is not None:
                new["nick"] = _text(open_role(nick), "nick", 40, 2)
                others = {x[k].casefold() for x in d.agents() if x["id"] != a["id"] for k in ("id", "nick", "role")}
                if new["nick"].casefold() in others | {threads.OWNER}:
                    raise ValueError(f"{new['nick']} is someone's name or role already.")
            if strengths is not None:
                new["strengths"] = _text(strengths, "strengths", 300)
            new = {k: v for k, v in new.items() if v != a[k]}
            if about is not None:
                about = "\n".join(pmdb.printable(x).rstrip() for x in str(about).splitlines()).strip()
                about = _text_block(about, "about", hires.SOUL_MAX)
            if new or about is not None:
                if about is None:
                    about = soul.partition("\n## About this role\n")[2].strip()
                from .templates import soul_text   # templates imports this module
                text = soul_text({**a, **new}, about)
                if text != soul:
                    new["soul"] = text
            if theirs := [k for k in new if (soul if k == "soul" else a[k]) != made[k]]:
                raise ValueError(f"The owner changed {a['nick']}'s {', '.join(theirs)}, so only they can change that.")
            if turn_on:
                if a["enabled"]:
                    raise ValueError(f"{a['nick']} is already on.")
                hires._need_setting(d)
                if "on" in d.touched(a) and not a["retired"]:
                    raise ValueError(f"The owner turned {a['nick']} off. Only they can turn it on.")
                if changed := [k for k in AS_MADE if k in item["values"] and a[k] != item["values"][k]]:
                    raise ValueError(f"The owner changed {a['nick']}'s {', '.join(changed)}. Only they can turn it on.")
                hires.check_budget(d, a["id"] if a["id"] in hires.added(d) else "")
                pmdb._can_enable({**a, "enabled": 1})
                new["enabled"] = 1
            if not new:
                raise ValueError("That changes nothing.")
            before = {k: soul if k == "soul" else a[k] for k in new}
            if values := {k: v for k, v in new.items() if k != "soul"}:
                _set_agent(d, con, a, values, "pm")
            ids = _record(con, now, by="pm", action="tailor_on" if turn_on else "tailor", agent=a["id"], before=before,
                          after=new, why=why, log=f"{a['nick']}: " + ("turned on, " if turn_on else "")
                                                  + (", ".join(k for k in new if k != "enabled") or "no other change"))
            if "soul" in new:
                souls.write(Path(base), a, new["soul"])
        return _decide(d, *ids)


def move(r, task_id: int, agent_id: str, why: str) -> dict:
    """Give a task that hasn't started to another worker. An approval was for the old one, so it is asked again.
    r: the runner, whose lock keeps a tick from starting the task meanwhile."""
    d, why, now = r.d, _text(why, "why", WHY_MAX), time.time()
    with r.lock, d.lock:
        with d.tx() as con:
            _allowed(d, "pm", now)
            t = _movable(d, task_id, ("waiting", "queued"))
            if d.agent(t["agent"]):
                _worker(d, t["agent"])
            a = _worker(d, agent_id)
            if a["id"] == t["agent"]:
                raise ValueError(f"#{t['id']} is {a['nick']}'s already.")
            if no := routing.unfit(a, t):
                raise ValueError(f"{a['nick']} {no}.")
            _set_task(d, con, t, a, None)
            ids = _record(con, now, by="pm", action="move", agent=a["id"], task=t["id"], why=why,
                          before={"agent": t["agent"], "approved": t["approved"]}, after={"agent": a["id"], "approved": None},
                          log=f"#{t['id']} moved from {_nick(d, t['agent'])} to {a['nick']}")
        return _decide(d, *ids)


def _nick(d, agent_id: str) -> str:
    return (d.agent(agent_id) or {}).get("nick", agent_id)


def _unchanged(c: dict, now: dict) -> None:
    if other := [f"{k} is {now[k]!r}, not {v!r}" for k, v in c["after"].items() if now[k] != v]:
        raise ValueError(f"Team change #{c['id']} can't be undone, because something changed since: {'; '.join(other)}.")


def undo(r, change_id: int, why: str, *, by: str = "pm") -> dict:
    """Put back what a change replaced. by="owner": only for the signed-in owner. The project manager can't undo what
    the owner did, and an undo by it has to pass the same checks as any other change by it."""
    d, why, now = r.d, _text(why, "why", WHY_MAX), time.time()
    with r.lock, d.lock:
        with d.tx() as con:
            c = _get(d, change_id)
            if c["undoes"] and _get(d, c["undoes"])["action"].startswith("tailor"):
                raise ValueError(f"Team change #{c['id']} is the undo of a tailoring, which can't be undone. "
                                 "Tailor the worker again instead.")
            tailored = c["action"].startswith("tailor")
            _allowed(d, by, now, preset=tailored)
            if by == "pm" and c["by"] != "pm":
                raise ValueError(f"Team change #{c['id']} was the owner's. Only the owner can undo it.")
            if d.q("SELECT 1 FROM team_changes WHERE undoes=?", (c["id"],)):
                raise ValueError(f"Team change #{c['id']} is undone already.")
            agent = _undo_move(d, con, c) if c["task"] else _undo_agent(d, con, c, by, r.base if tailored else None)
            ids = _record(con, now, by=by, action="undo", agent=agent, task=c["task"], before=c["after"], after=c["before"],
                          why=why, undoes=c["id"], log=f"#{c['id']} ({c['action']}) undone for "
                                                       + (f"task #{c['task']}" if c["task"] else _nick(d, agent)))
        return _decide(d, *ids)


def _same_worker(c: dict, a: dict) -> None:
    if c["at"] < a["created"]:
        raise ValueError(f"Team change #{c['id']} can't be undone: it was about an earlier worker with the id {a['id']}.")


def _undo_agent(d, con, c: dict, by: str, base=None) -> str:
    """base: the agents' folder, needed for a change that rewrote SOUL.md."""
    a = d.agent(c["agent"]) if by == "owner" else _worker(d, c["agent"])
    if not a:
        raise ValueError(f"No worker with id {c['agent']}.")
    _same_worker(c, a)
    if by == "pm":
        _no_checker(d, a)
    _unchanged(c, {**a, "soul": souls.read(Path(base), a)["text"]} if "soul" in c["after"] else a)
    if "enabled" in c["before"]:
        _can_restore(d, a, by) if c["before"]["enabled"] else _can_retire(d, a)
    if values := {k: v for k, v in c["before"].items() if k != "soul"}:
        _set_agent(d, con, a, values, by)
    if "soul" in c["before"]:
        souls.write(Path(base), a, c["before"]["soul"])
    return a["id"]


def _undo_move(d, con, c: dict) -> str:
    """The approval comes back too: it was the owner's, for this task and this worker."""
    t = _movable(d, c["task"], ("waiting", "needs_ok", "queued"))   # needs_ok: the move may have caused that
    _unchanged(c, t)
    for i in {c["agent"], c["before"]["agent"]}:
        _same_worker(c, _worker(d, i))
    a = d.agent(c["before"]["agent"])
    if no := routing.unfit(a, t):
        raise ValueError(f"{a['nick']} {no}.")
    _set_task(d, con, t, a, c["before"]["approved"])
    return a["id"]
