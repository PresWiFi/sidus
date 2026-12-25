"""Business templates: JSON files shipped in sidus/templates/. Applying one adds goals with milestones, and workers that
are turned off. It never adds tasks, backlog items or schedules, and never changes a setting or an existing agent.

A file holds only the keys below, so it can't carry a model, folder, command or access. Workers get those from
hires.TEMPLATE. An undo removes what nobody has changed or used since, and says why it kept the rest.
The checks and the change are one write transaction, so nothing in it may use d.x or d.log: they commit."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import automation, goals, hires, memory, souls, teams, threads
from .db import ID_RE, OPEN, printable

FOLDER = Path(__file__).resolve().parent.parent / "templates"

# A file's shape. Every key is required and no other is allowed.
# (shortest, longest) is text, a one-item list with (fewest, most) is a list, int is a whole number from 1.
SHAPE = {
    "id": (1, 40), "version": int, "name": (1, 60), "summary": (1, 300),
    "workers": ([{"role": (2, teams.ROLE_MAX), "nick": (2, 40), "strengths": (1, 300)}], 1, 5),
    "goals": ([{"title": (1, 200), "note": (0, 1000),
                "milestones": ([{"title": (1, 200), "note": (0, 1000)}], 1, 10)}], 1, 3),
}


# ---------- the files ----------

def _check(value, shape, at: str) -> None:
    if shape is int:
        if type(value) is not int or value < 1:
            raise ValueError(f"{at} is a whole number from 1.")
    elif isinstance(shape, dict):
        if not isinstance(value, dict):
            raise ValueError(f"{at} is an object.")
        if unknown := set(value) - set(shape):
            raise ValueError(f"{at} can't have {', '.join(sorted(unknown))}.")
        if missing := set(shape) - set(value):
            raise ValueError(f"{at} needs {', '.join(sorted(missing))}.")
        for k, s in shape.items():
            _check(value[k], s, f"{at}.{k}")
    elif isinstance(shape[0], list):
        [item], least, most = shape
        if not isinstance(value, list) or not least <= len(value) <= most:
            raise ValueError(f"{at} is a list of {least} to {most}.")
        for i, v in enumerate(value):
            _check(v, item, f"{at}[{i}]")
    else:
        least, most = shape
        if not isinstance(value, str) or not least <= len(value) <= most:
            raise ValueError(f"{at} is text of {least} to {most} characters.")
        if value != " ".join(printable(value).split()):
            raise ValueError(f"{at} is one line without extra spaces or control characters.")


def _once(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key is there twice")
    return out


def parse(text: str) -> dict:
    """A template file's content, checked. ValueError says what is wrong with it."""
    try:
        t = json.loads(text, object_pairs_hook=_once)
    except (ValueError, RecursionError) as e:
        raise ValueError(f"Not a valid template file: {e}") from None
    _check(t, SHAPE, "template")
    if not ID_RE.fullmatch(t["id"]):
        raise ValueError("template.id is lower-case letters, digits or dashes.")
    names = [teams.open_role(w[k]).casefold() for w in t["workers"] for k in ("role", "nick")]
    if len(set(names)) != len(names) or threads.OWNER in names:
        raise ValueError(f"Each role and nick is used once, and none is {threads.OWNER}.")
    return t


def load(template_id: str) -> dict:
    path = FOLDER / f"{template_id}.json"
    if not ID_RE.fullmatch(template_id or "") or not path.is_file():
        raise ValueError(f"No template {template_id}.")
    t = parse(path.read_text(encoding="utf-8"))
    if t["id"] != template_id:
        raise ValueError(f"{path.name} has the id {t['id']}.")
    return t


def available() -> list[dict]:
    return [load(p.stem) for p in sorted(FOLDER.glob("*.json"))]


def view(d) -> dict:
    """For Team > Templates: what applying each template would add now, and what was applied or undone."""
    files = []
    for t in available():
        workers = [{**w, "nick": _free_nick(d, w["nick"])} for w in t["workers"]]
        files.append({**t, "workers": workers})
    names = {t["id"]: t["name"] for t in files}
    apps = [get(d, r["id"]) for r in d.q("SELECT id FROM template_applications ORDER BY id DESC LIMIT 50")]
    config = dict(hires.TEMPLATE)
    hires.set_option(config, "sonnet")
    return {"planning": automation.planning(d), "templates": files,
            "worker": {k: config[k] for k in ("model", "task_tokens", "task_minutes", "month_tokens")},
            "applications": [{k: a[k] for k in ("id", "template", "version", "at", "undone", "result")}
                             | {"name": names.get(a["template"], a["template"])} for a in apps]}


# ---------- applying ----------

def get(d, application_id: int) -> dict:
    rows = d.q("SELECT * FROM template_applications WHERE id=?", (application_id,))
    if not rows:
        raise ValueError(f"No template application #{application_id}.")
    return {**rows[0], "items": json.loads(rows[0]["items"]), "result": json.loads(rows[0]["result"] or "null")}


def _free_nick(d, nick: str) -> str:
    """The nick, with a number if someone has that name already, such as a worker an undo kept."""
    taken = {x[k].casefold() for x in d.agents() for k in ("id", "nick", "role")}
    out, n = nick, 1
    while out.casefold() in taken:
        n += 1
        out = f"{nick} {n}"
    return out


def _add_worker(d, base, w: dict, folders: list[str]) -> dict:
    """folders: gets the worker's new folder before it is made."""
    config = dict(hires.TEMPLATE, role=teams._new_role(d, w["role"]), nick=_free_nick(d, w["nick"]),
                  strengths=w["strengths"], folders=[])
    hires.set_option(config, "sonnet")
    a = hires.make(d, config, base, enabled=False, by_pm=False, check_folder=folders.append, fresh=True)
    soul = souls.default_soul(a)
    souls.write(Path(base), a, soul)
    return {"kind": "worker", "id": a["id"], "values": a, "soul": soul}


def _drop_folder(folder: str) -> None:
    """A template worker's own folder, unless it holds more than SOUL.md."""
    try:
        for name in ("SOUL.md", "SOUL.md.part"):
            Path(folder, name).unlink(missing_ok=True)
        os.rmdir(folder)
    except OSError:
        pass


def _finish(d, application_id: int, text: str) -> dict:
    """Log and record it after the commit, with d.lock still held."""
    app = get(d, application_id)
    event = d.log("plan", text)
    memory.decide(d, text, [f"template:{app['template']}"], events=[event])
    return app


def apply(d, base, template_id: str) -> dict:
    """Add the template's goals and workers. base: the agents' folder. Call only for a signed-in owner."""
    t, items, folders = load(template_id), [], []
    with d.lock:
        try:
            with d.tx() as con:
                if not automation.planning(d):
                    raise ValueError("Planning is off. Turn it on in Settings > Automation first.")
                if d.q("SELECT 1 FROM template_applications WHERE template=? AND undone IS NULL", (t["id"],)):
                    raise ValueError(f"{t['name']} is applied already. Undo that first.")
                for g in t["goals"]:
                    goal, _ = goals.insert_goal(d, g["title"], note=g["note"])
                    items.append({"kind": "goal", "id": goal["id"], "values": goal})
                    for m in g["milestones"]:
                        new, _ = goals.insert_milestone(d, goal["id"], m["title"], note=m["note"])
                        items.append({"kind": "milestone", "id": new["id"], "values": new})
                for w in t["workers"]:
                    items.append(_add_worker(d, base, w, folders))
                application = con.execute("INSERT INTO template_applications (template, version, items, at) VALUES (?,?,?,?)",
                                          (t["id"], t["version"], json.dumps(items), time.time())).lastrowid
        except BaseException:
            for f in folders:
                _drop_folder(f)
            raise
        made = ", ".join(f"{i['kind']} {i['id']}" for i in items)
        return _finish(d, application, f"You applied the template {t['name']} (version {t['version']}): {made}. "
                                       "The workers are turned off.")


# ---------- undoing ----------

def _edited(first: dict, now: dict) -> str | None:
    """Only the fields there were then: a newer Sidus may have added some."""
    changed = [k for k, v in first.items() if k in now and now[k] != v]
    return f"it was edited ({', '.join(changed)})" if changed else None


def _keep_milestone(d, item: dict, now: dict) -> str | None:
    for table, name in (("tasks", "a task"), ("backlog", "a backlog item")):
        if d.q(f"SELECT 1 FROM {table} WHERE milestone=? LIMIT 1", (now["id"],)):
            return f"{name} belongs to it"
    return _edited(item["values"], now)


def _keep_goal(d, item: dict, now: dict, ours: set[int]) -> str | None:
    """Call it after the template's milestones that can go are gone."""
    left = {m["id"] for m in goals.milestones(d, now["id"])}
    if left - ours:
        return "it has a milestone the template didn't add"
    return "one of its milestones was kept" if left else _edited(item["values"], now)


def _had_task(d, a: dict) -> bool:
    """Any task given to this worker, also one that moved on. An ended one from before it was an earlier worker's, with
    the same id."""
    return bool(d.q(f"""SELECT 1 FROM tasks t WHERE
                        agent=? AND (status IN ({','.join('?' * len(OPEN))}) OR COALESCE(finished, started, created)>=?)
                        OR EXISTS (SELECT 1 FROM json_each(t.attempts) x WHERE json_extract(x.value, '$.agent')=?
                                   AND COALESCE(json_extract(x.value, '$.ended'), t.created)>=?) LIMIT 1""",
                    (a["id"], *OPEN, a["created"], a["id"], a["created"])))


def _soul_edited(base, item: dict, now: dict) -> bool:
    try:
        soul = souls.read(Path(base), now)
    except (OSError, ValueError):
        return True
    return soul["custom"] and soul["text"] != item["soul"]


def _keep_worker(d, base, item: dict, now: dict) -> str | None:
    touched = d.touched(now)
    if now["enabled"] or "on" in touched:
        return "it was turned on"
    if _had_task(d, now):
        return "it has had a task"
    if d.q("SELECT 1 FROM schedules WHERE owner=?", (now["id"],)):
        return "it has a scheduled task"
    if user := next((a for a in d.agents() if now["id"] in a["fallback"]), None):
        return f"it is a fallback of {user['nick']}"
    if why := _edited(item["values"], now):
        return why
    if "edited" in touched:
        return "it was edited"
    if _soul_edited(base, item, now):
        return "its SOUL.md was edited"
    folder = item["values"]["folders"][0]
    if os.path.isdir(folder) and set(os.listdir(folder)) - {"SOUL.md"}:
        return "its folder has files in it"
    return None


def _now(d, item: dict) -> dict | None:
    """What the item is now, or None if it is gone. Ids of workers are reused: another one with this id isn't it."""
    if item["kind"] == "worker":
        a = d.agent(item["id"])
        return a if a and a["created"] == item["values"]["created"] else None
    return (goals.goal if item["kind"] == "goal" else goals.milestone)(d, item["id"])


def undo(d, base, application_id: int) -> dict:
    """Remove what the template added, as far as nobody changed or used it. The application's `result` lists what was
    removed, kept (and why) and gone before. It counts as undone either way, so the template can be applied again.
    Call only for a signed-in owner."""
    with d.lock:
        with d.tx() as con:
            app = get(d, application_id)
            if app["undone"]:
                raise ValueError(f"Template application #{app['id']} is undone already.")
            result = {"removed": [], "kept": [], "gone": []}
            ours = {i["id"] for i in app["items"] if i["kind"] == "milestone"}
            keeps = {"milestone": lambda i, now: _keep_milestone(d, i, now), "goal": lambda i, now: _keep_goal(d, i, now, ours),
                     "worker": lambda i, now: _keep_worker(d, base, i, now)}
            folders = []
            for kind, keep in keeps.items():   # milestones first: a goal stays if one of its own does
                for i in (x for x in app["items"] if x["kind"] == kind):
                    now = _now(d, i)
                    shown = {"kind": kind, "id": i["id"], "name": (now or i["values"])["nick" if kind == "worker" else "title"]}
                    if not now:
                        result["gone"].append(shown)
                    elif why := keep(i, now):
                        result["kept"].append({**shown, "why": why})
                    else:
                        con.execute(f"DELETE FROM {'agents' if kind == 'worker' else kind + 's'} WHERE id=?", (i["id"],))
                        result["removed"].append(shown)
                        folders += i["values"]["folders"] if kind == "worker" else []
            con.execute("UPDATE template_applications SET undone=?, result=? WHERE id=?",
                        (time.time(), json.dumps(result), app["id"]))
        for f in folders:
            _drop_folder(f)
        kept = "; ".join(f"{k['kind']} {k['id']}: {k['why']}" for k in result["kept"])
        return _finish(d, app["id"], f"You undid the template {app['template']} (application #{app['id']}): "
                                     f"{len(result['removed'])} items removed. " + (f"Kept: {kept}." if kept else "Nothing kept."))
