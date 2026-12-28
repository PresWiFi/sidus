"""templates.py: what a template file may hold, and applying and undoing one."""
import copy
import json
import re
from pathlib import Path

import pytest

from sidus.pm import automation, db as pmdb, goals, hires, souls, teams, templates

TABLES = ("agents", "goals", "milestones", "tasks", "backlog", "schedules", "meta", "events", "hire_requests",
          "team_changes", "template_applications")


@pytest.fixture
def d(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    automation.set_settings(d, {"planning": True})
    return d


@pytest.fixture
def base(tmp_path):
    return tmp_path / "agents"


def everything(d, *without):
    return {t: d.q(f"SELECT * FROM {t} ORDER BY rowid") for t in TABLES if t not in without}


def ids(app, kind):
    return [i["id"] for i in app["items"] if i["kind"] == kind]


def kept(app):
    return {(k["kind"], k["id"]): k["why"] for k in app["result"]["kept"]}


def schedule(d, owner):
    d.x("INSERT INTO schedules (name, title, owner, created, since) VALUES ('job', 'Job', ?, 1, 1)", (owner,))


def ended_task(d, agent, at, **more):
    """A finished task, written directly: the worker is off."""
    t = d.create_task("x", "y", "reviewer", "/tmp")
    d.x("UPDATE tasks SET created=? WHERE id=?", (at, t["id"]))
    return d.set_task(t["id"], **{"status": "done", "agent": agent, "finished": at, **more})


# ---------- the files ----------

PRESETS = {"software": 2, "content": 2, "shop": 2, "sysadmin": 1, "cybersecurity": 1, "msp": 1, "agency": 1, "local-service": 1}


def test_shipped_templates():
    found = {t["id"]: t["name"] for t in templates.available()}
    assert set(found) == set(PRESETS) and {t["id"]: t["version"] for t in templates.available()} == PRESETS
    names = [w[k].casefold() for t in templates.available() for w in t["workers"] for k in ("role", "nick")]
    assert len(set(names)) == len(names)


def test_templates_are_in_the_image():
    root = Path(templates.__file__).parents[2]
    assert templates.FOLDER == root / "sidus" / "templates"
    assert "COPY sidus ./sidus" in (root / "Dockerfile").read_text()
    ignored = (root / ".dockerignore").read_text().split()
    assert not [p for p in ignored if "json" in p or "templates" in p or p.startswith("sidus")]


LEVELS = {"top": lambda t: t, "worker": lambda t: t["workers"][0], "goal": lambda t: t["goals"][0],
          "milestone": lambda t: t["goals"][0]["milestones"][0]}


@pytest.mark.parametrize("level", LEVELS)
def test_only_the_known_keys(level):
    good = templates.load("software")
    for key in ("tasks", "backlog", "schedules", "settings", "enabled", "model", "folders", "homelab", "auto", "soul", "due", "x"):
        t = copy.deepcopy(good)
        LEVELS[level](t)[key] = []
        with pytest.raises(ValueError, match=f"can't have {key}"):
            templates.parse(json.dumps(t))
    for key in LEVELS[level](good):
        t = copy.deepcopy(good)
        del LEVELS[level](t)[key]
        with pytest.raises(ValueError, match=f"needs {key}"):
            templates.parse(json.dumps(t))


@pytest.mark.parametrize("level, key, bad", [
    ("top", "id", "Bad Id"), ("top", "id", "../x"), ("top", "version", 0), ("top", "version", True), ("top", "version", "1"),
    ("top", "name", "x" * 61), ("top", "summary", None), ("top", "workers", []), ("top", "workers", {}),
    ("top", "workers", ["x"]), ("top", "goals", []), ("worker", "nick", ""), ("worker", "nick", 5),
    ("worker", "strengths", "x" * 301), ("worker", "strengths", "a\x1bb"), ("worker", "strengths", "a\nb"),
    ("goal", "title", "x" * 201), ("goal", "note", ["x"]), ("goal", "milestones", []),
    ("goal", "milestones", [{"title": "x", "note": ""}] * 11), ("milestone", "title", " "), ("milestone", "note", "x" * 1001),
    # taken or reserved names
    ("worker", "role", "Reviewer"), ("worker", "role", "Re-viewer"), ("worker", "role", "QA tester"),
    ("worker", "role", "Project manager"), ("worker", "role", "Operator"), ("worker", "role", "Homelab helper"),
    ("worker", "role", "Owner"), ("worker", "nick", "Owner"), ("worker", "nick", "Manager"), ("worker", "nick", "Maia"),
])
def test_bad_values(level, key, bad):
    t = templates.load("software")
    LEVELS[level](t)[key] = bad
    with pytest.raises(ValueError):
        templates.parse(json.dumps(t))


def test_other_bad_files(tmp_path, monkeypatch):
    text = json.dumps(templates.load("software"))
    for bad in ("", "[]", "null", text[:-1], text.replace('{"id"', '{"id": "a", "id"', 1), "[" * 100_000):
        with pytest.raises(ValueError):
            templates.parse(bad)
    for bad in ("nope", "", "../templates/software", "/etc/passwd"):
        with pytest.raises(ValueError, match="No template"):
            templates.load(bad)
    monkeypatch.setattr(templates, "FOLDER", tmp_path)
    (tmp_path / "other.json").write_text(text)
    with pytest.raises(ValueError, match="has the id software"):
        templates.load("other")


# ---------- applying ----------

@pytest.mark.parametrize("name", PRESETS)
def test_apply_adds_only_goals_and_workers_that_are_off(d, base, name):
    before, t = everything(d), templates.load(name)
    app = templates.apply(d, base, name)
    after = everything(d)
    for table in ("tasks", "backlog", "schedules", "meta", "hire_requests", "team_changes"):
        assert after[table] == before[table]
    assert [a for a in after["agents"] if a["id"] not in ids(app, "worker")] == before["agents"]
    assert (app["template"], app["version"], app["undone"], app["result"]) == (name, PRESETS[name], None, None)

    made = goals.goals(d)
    assert sorted(g["id"] for g in made) == ids(app, "goal")
    for g, want in zip(sorted(made, key=lambda g: g["id"]), t["goals"], strict=True):
        assert (g["title"], g["note"]) == (want["title"], want["note"])
        ms = goals.milestones(d, g["id"])
        assert [{"title": m["title"], "note": m["note"]} for m in ms] == want["milestones"]
        assert [m["position"] for m in ms] == list(range(1, len(ms) + 1))

    for w, i in zip(t["workers"], ids(app, "worker"), strict=True):
        a = d.agent(i)
        assert {k: a[k] for k in w if k != "about"} == {k: v for k, v in w.items() if k != "about"}
        assert (a["enabled"], a["auto"], a["adapter"], a["model"], a["tier"], a["homelab"], a["operator"], a["is_pm"]) == \
            (0, "ask", "claude", "sonnet", "plan", 0, 0, 0)
        assert {k: a[k] for k in hires.CAPS} == {k: hires.TEMPLATE[k] for k in hires.CAPS}
        assert a["folders"] == [str((base / i).resolve())]
        assert (base / i / "SOUL.md").read_text() == templates.soul_text(a, w["about"])
    assert "applied the template" in d.events(1)[0]["text"]


def test_refuses_with_planning_off_or_applied_already(d, base):
    automation.set_settings(d, {"planning": False})
    before = everything(d)
    with pytest.raises(ValueError, match="Planning is off"):
        templates.apply(d, base, "shop")
    assert everything(d) == before and not automation.planning(d) and not base.exists()
    automation.set_settings(d, {"planning": True})
    templates.apply(d, base, "shop")
    before = everything(d)
    with pytest.raises(ValueError, match="applied already"):
        templates.apply(d, base, "shop")
    assert everything(d) == before
    templates.apply(d, base, "content")   # another one is fine


def test_refuses_a_role_that_is_someones_name(d, base):
    d.update_agent("engineer", {"nick": "Shop developer"})
    before = everything(d)
    with pytest.raises(ValueError, match="someone's name"):
        templates.apply(d, base, "shop")
    assert everything(d) == before and list(base.iterdir()) == []


@pytest.mark.parametrize("where", ["milestone", "worker", "soul", "record"])
def test_a_failure_midway_leaves_nothing(d, base, monkeypatch, where):
    def fail_second(module, name):
        real, calls = getattr(module, name), []

        def fn(*a, **kw):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return real(*a, **kw)
        monkeypatch.setattr(module, name, fn)

    if where == "record":
        d.x("CREATE TRIGGER boom BEFORE INSERT ON template_applications BEGIN SELECT RAISE(ABORT, 'boom'); END")
    else:
        fail_second(*{"milestone": (goals, "insert_milestone"), "worker": (d, "_insert_agent"), "soul": (souls, "write")}[where])
    before = everything(d)
    with pytest.raises(Exception, match="boom"):
        templates.apply(d, base, "software")
    assert everything(d) == before
    assert not base.exists() or list(base.iterdir()) == []


def test_takes_a_new_folder_and_a_free_nick(d, base):
    old = base / "shop-developer"
    old.mkdir(parents=True)
    (old / "notes.txt").write_text("an earlier worker's")
    d.update_agent("engineer", {"nick": "Alnair"})
    app = templates.apply(d, base, "shop")
    a = d.agent("shop-developer-2")
    assert a["id"] in ids(app, "worker") and a["nick"] == "Alnair 2" and a["folders"] == [str((base / a["id"]).resolve())]
    assert [p.name for p in old.iterdir()] == ["notes.txt"]


# ---------- undoing ----------

def test_undo_of_an_untouched_one_twice_and_again(d, base):
    schedule(d, "engineer")
    d.add_backlog("idea")
    d.create_task("x", "y", "reviewer", "/tmp")
    goals.create_milestone(d, goals.create_goal(d, "Mine")["id"], "M")
    before = everything(d, "events", "template_applications")
    app = templates.apply(d, base, "shop")
    undone = templates.undo(d, base, app["id"])
    assert everything(d, "events", "template_applications") == before and list(base.iterdir()) == []
    assert undone["undone"] and undone["result"]["kept"] == undone["result"]["gone"] == []
    assert {(x["kind"], x["id"]) for x in undone["result"]["removed"]} == {(i["kind"], i["id"]) for i in app["items"]}

    before = everything(d)
    with pytest.raises(ValueError, match="undone already"):
        templates.undo(d, base, app["id"])
    with pytest.raises(ValueError, match="No template application"):
        templates.undo(d, base, 99)
    assert everything(d) == before

    again = templates.apply(d, base, "shop")
    assert again["id"] != app["id"] and ids(again, "worker") == ids(app, "worker")
    with pytest.raises(ValueError, match="undone already"):   # the first one's undo doesn't reach the new items
        templates.undo(d, base, app["id"])
    assert len(goals.goals(d)) == 2


def _attempt(d, a):
    ended_task(d, "reviewer", a["created"] + 1, attempts=[{"agent": a["id"], "ended": a["created"] + 1}])


def retire_and_restore(d, a):
    """The manager's path, see teams.py."""
    for on in (1, 0):
        with d.tx() as con:
            teams._set_agent(d, con, d.agent(a["id"]), {"enabled": on}, "pm")


WORKER_KEPT = {
    "turned on": (lambda d, base, a: d.update_agent(a["id"], {"enabled": True}), "turned on"),
    "turned on then off": (lambda d, base, a: [d.update_agent(a["id"], {"enabled": on}) for on in (True, False)],
                           "turned on"),
    "retired and restored": (lambda d, base, a: retire_and_restore(d, a), "turned on"),
    "edited then reverted": (lambda d, base, a: [d.update_agent(a["id"], {"strengths": s}) for s in ("Other.", a["strengths"])],
                             "it was edited"),
    "edited": (lambda d, base, a: d.update_agent(a["id"], {"strengths": "Other."}), r"edited \(strengths\)"),
    "role note": (lambda d, base, a: d.x("UPDATE agents SET role_note='x' WHERE id=?", (a["id"],)), r"edited \(role_note\)"),
    "soul": (lambda d, base, a: souls.write(base, a, "Mine"), "SOUL.md"),
    "unreadable soul": (lambda d, base, a: (base / a["id"] / "SOUL.md").write_bytes(b"\xff"), "SOUL.md"),
    "ended task": (lambda d, base, a: ended_task(d, a["id"], a["created"] + 1), "had a task"),
    "older open task": (lambda d, base, a: ended_task(d, a["id"], 5.0, status="queued", finished=None), "had a task"),
    "task that moved on": (lambda d, base, a: _attempt(d, a), "had a task"),
    "schedule": (lambda d, base, a: schedule(d, a["id"]), "scheduled task"),
    "fallback": (lambda d, base, a: d.update_agent("engineer", {"fallback": [a["id"]]}), "fallback of Procyon"),
    "files": (lambda d, base, a: (base / a["id"] / "notes.txt").write_text("x"), "files in it"),
}


@pytest.mark.parametrize("case", WORKER_KEPT)
def test_undo_keeps_a_worker(d, base, case):
    change, why = WORKER_KEPT[case]
    app = templates.apply(d, base, "shop")
    a = d.agent(ids(app, "worker")[0])
    change(d, base, a)
    now = d.agent(a["id"])
    out = templates.undo(d, base, app["id"])
    [(item, said)] = kept(out).items()
    assert item == ("worker", a["id"])
    assert re.search(why, said)
    assert d.agent(a["id"]) == now and [p.name for p in base.iterdir()] == [a["id"]]
    assert len(out["result"]["removed"]) == len(app["items"]) - 1 and goals.goals(d) == []


def test_undo_ignores_what_an_earlier_worker_with_the_id_did(d, base):
    old = d.add_agent("shop-developer", {"enabled": False})
    ended_task(d, old["id"], 5.0)
    d.delete_agent(old["id"])
    app = templates.apply(d, base, "shop")
    assert old["id"] in ids(app, "worker")
    assert templates.undo(d, base, app["id"])["result"]["kept"] == []


def test_undo_leaves_a_later_worker_with_the_same_id(d, base):
    app = templates.apply(d, base, "shop")
    i = ids(app, "worker")[0]
    d.delete_agent(i)
    new = d.add_agent(i, {"enabled": False})
    out = templates.undo(d, base, app["id"])
    assert d.agent(i) == new and (base / i / "SOUL.md").exists()
    assert [(x["kind"], x["id"]) for x in out["result"]["gone"]] == [("worker", i)]


MILESTONE_KEPT = {
    "edited": (lambda d, m: goals.update_milestone(d, m, due="2027-01-31"), "it was edited (due)"),
    "closed": (lambda d, m: goals.update_milestone(d, m, status="done"), "it was edited (status)"),
    "task": (lambda d, m: d.create_task("x", "y", "reviewer", "/tmp", milestone=m), "a task belongs to it"),
    "backlog": (lambda d, m: d.add_backlog("idea", milestone=m), "a backlog item belongs to it"),
}


@pytest.mark.parametrize("case", MILESTONE_KEPT)
def test_undo_keeps_a_milestone_and_its_goal(d, base, case):
    change, why = MILESTONE_KEPT[case]
    app = templates.apply(d, base, "software")
    m, [g] = ids(app, "milestone")[1], ids(app, "goal")
    change(d, m)
    now = goals.milestone(d, m)
    out = templates.undo(d, base, app["id"])
    assert kept(out) == {("milestone", m): why, ("goal", g): "one of its milestones was kept"}
    assert goals.milestones(d, g) == [now]
    assert not [i for i in ids(app, "worker") if d.agent(i)]


def test_undo_keeps_an_edited_goal_and_one_with_another_milestone(d, base):
    app = templates.apply(d, base, "software")
    [g] = ids(app, "goal")
    goals.update_goal(d, g, title="My app")
    assert kept(templates.undo(d, base, app["id"])) == {("goal", g): "it was edited (title)"}
    assert goals.goal(d, g)["title"] == "My app" and goals.milestones(d, g) == []

    app = templates.apply(d, base, "software")
    [g] = ids(app, "goal")
    mine = goals.create_milestone(d, g, "Mine")
    assert kept(templates.undo(d, base, app["id"])) == {("goal", g): "it has a milestone the template didn't add"}
    assert goals.milestones(d, g) == [mine]


def test_undo_with_things_the_owner_removed(d, base):
    app = templates.apply(d, base, "content")
    goals.delete_goal(d, ids(app, "goal")[0])
    out = templates.undo(d, base, app["id"])["result"]
    assert {x["kind"] for x in out["gone"]} == {"goal", "milestone"} and out["kept"] == []


def test_a_failed_undo_changes_nothing(d, base):
    app = templates.apply(d, base, "content")
    d.x("CREATE TRIGGER boom BEFORE UPDATE ON template_applications BEGIN SELECT RAISE(ABORT, 'boom'); END")
    before = everything(d)
    with pytest.raises(Exception, match="boom"):
        templates.undo(d, base, app["id"])
    assert everything(d) == before and all((base / i / "SOUL.md").exists() for i in ids(app, "worker"))


@pytest.mark.parametrize("name", ["software", "content", "shop"])
def test_apply_again_after_a_partial_undo(d, base, name):
    app = templates.apply(d, base, name)
    workers = [d.update_agent(i, {"enabled": True}) for i in ids(app, "worker")]
    goals.update_goal(d, ids(app, "goal")[0], priority=1)
    templates.undo(d, base, app["id"])
    again = templates.apply(d, base, name)
    assert [d.agent(a["id"]) for a in workers] == workers
    assert ids(again, "worker") == [f"{a['id']}-2" for a in workers]
    assert [d.agent(i)["nick"] for i in ids(again, "worker")] == [f"{a['nick']} 2" for a in workers]
    out = templates.undo(d, base, again["id"])["result"]
    assert out["kept"] == [] and len(out["removed"]) == len(again["items"])
    assert [d.agent(a["id"]) for a in workers] == workers
