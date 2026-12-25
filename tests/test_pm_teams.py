"""teams.py: what the project manager may change in its team, what it can't, and undoing it."""
import inspect
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus.config import settings
from sidus.pm import api as pmapi, automation, db as pmdb, hires, policy, runner, sandbox, souls, teams
from sidus.pm.mcp import Server
from sidus.pm.runner import Runner, pm_session_kwargs

W = str(WORKSPACE)
JOB = runner.job   # the fixture replaces it


@pytest.fixture
def r(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    d = pmdb.DB(tmp_path / "pm.db")
    policy.set_settings(d, {"pm_team": True})
    for i in ("refactorer", "engineer", "principal-engineer", "reviewer"):
        d.update_agent(i, {"auto": "auto"})
    r = Runner(d, tmp_path / "agents", tmp_path, list_sessions=lambda: [])
    r.started = []
    monkeypatch.setattr(r, "_place", lambda t: t)
    monkeypatch.setattr("sidus.pm.runner.job", lambda t, a, *_: type("J", (), {"box": None})())
    for p in pmdb.adapters.adapters().values():
        monkeypatch.setattr(p, "check", lambda a: None)
        monkeypatch.setattr(p, "start", lambda _r, j: r.started.append(1) or {"name": "w", "claude_id": "c"})
    return r


@pytest.fixture
def d(r):
    return r.d


def task(d, agent="engineer", status="queued", create=None, **fields):
    t = d.create_task("t", "b", agent, (d.agent(agent)["folders"] or [W])[0], **(create or {}))
    return d.set_task(t["id"], status=status, **fields)["id"]


def rows(d):
    return d.q("SELECT * FROM team_changes ORDER BY id")


def everything(d):
    return d.agents(), d.q("SELECT * FROM tasks"), rows(d), d.q("SELECT * FROM events")


def refused(d, match, fn, *args, **kw):
    """It fails, and nothing at all is written."""
    before = everything(d)
    with pytest.raises(ValueError, match=match):
        fn(*args, **kw)
    assert everything(d) == before


# ---------- what works ----------

def test_retire_and_restore(d):
    before = d.agent("refactorer")
    c = teams.retire(d, "refactorer", "Nothing to do.")
    assert (c["by"], c["action"], c["agent"], c["why"]) == ("pm", "retire", "refactorer", "Nothing to do.")
    assert (c["before"], c["after"]) == ({"enabled": 1}, {"enabled": 0})
    assert not d.agent("refactorer")["enabled"]
    log = d.events(1)[0]["text"]
    assert "Castor turned off" in log and "Nothing to do." in log
    teams.restore(d, "refactorer", "Busy again.")
    assert d.agent("refactorer") == before


def test_change_role_and_note(d):
    c = teams.change_role(d, "refactorer", "Docs pile up.", role="Migrations", role_note="Databases first.")
    a = d.agent("refactorer")
    assert (a["role"], a["role_note"]) == ("Migrations", "Databases first.")
    assert c["before"] == {"role": "Refactorer", "role_note": ""}
    assert teams.change_role(d, "refactorer", "x", role_note="")["after"] == {"role_note": ""}
    refused(d, "changes nothing", teams.change_role, d, "refactorer", "x", role="Migrations")


def test_move_clears_the_approval_and_asks_again(r, d):
    d.update_agent("refactorer", {"auto": "ask"})
    t = task(d, approved=5.0, held="a limit")
    c = teams.move(r, t, "refactorer", "Castor is free.")
    x = d.task(t)
    assert (x["agent"], x["approved"], x["held"], x["status"]) == ("refactorer", None, None, "needs_ok")
    assert (c["task"], c["before"]) == (t, {"agent": "engineer", "approved": 5.0})
    assert json.loads(d.q("SELECT ref FROM events WHERE event='task.status' ORDER BY id DESC")[0]["ref"])["to"] == "needs_ok"


def test_a_moved_task_still_waits_for_the_others(r, d):
    d.update_agent("refactorer", {"auto": "ask"})
    t = task(d, status="waiting", create={"after": [task(d)]})
    teams.move(r, t, "refactorer", "x")
    assert (d.task(t)["status"], d.task(t)["agent"]) == ("waiting", "refactorer")


# ---------- one refusal per guard ----------

def test_nothing_changes_while_the_setting_is_off(r, d):
    t = task(d)
    teams.retire(d, "refactorer", "x")
    policy.set_settings(d, {"pm_team": False})
    for fn, *args in ((teams.retire, d, "builder"), (teams.restore, d, "refactorer"), (teams.move, r, t, "engineer"),
                      (teams.undo, r, 1)):
        refused(d, "Team changes are off", fn, *args, "x")
    refused(d, "Team changes are off", teams.change_role, d, "engineer", "x", role="Builder two")
    refused(d, "Team changes are off", teams.undo, r, 1, "x", by="owner")


def test_the_settings_are_off_and_bounded(tmp_path):
    d = pmdb.DB(tmp_path / "new.db")
    s = policy.get_settings(d)
    assert (s["pm_team"], s["team_month_tokens"], s["team_max_added"]) == (False, 3_000_000, 3)
    for bad in ({"team_month_tokens": 0}, {"team_max_added": -1}, {"team_max_added": 21}):
        with pytest.raises(ValueError):
            policy.set_settings(d, bad)


def test_needs_the_sandbox(r, d, monkeypatch):
    t = task(d)
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    refused(d, "sandbox is off", teams.retire, d, "refactorer", "x")
    refused(d, "sandbox is off", teams.move, r, t, "refactorer", "x")


@pytest.mark.parametrize("who, match", [("project-manager", "the project manager"), ("operator", "an operator"),
                                        ("release-agent", "the release agent"), ("principal-engineer", "full-homelab")])
def test_never_these_workers(r, d, monkeypatch, who, match):
    t = task(d)
    monkeypatch.setattr(settings, "homelab_worker", "principal-engineer")
    policy.set_settings(d, {"release_agent": True})
    refused(d, match, teams.retire, d, who, "x")
    refused(d, match, teams.change_role, d, who, "x", role="Helper")
    refused(d, match, teams.restore, d, who, "x")
    refused(d, match, teams.move, r, t, who, "x")
    d.con.execute("UPDATE tasks SET agent=? WHERE id=?", (who, t))
    d.con.commit()
    refused(d, match, teams.move, r, t, "engineer", "x")


def test_reviewers_and_testers_stay(d):
    d.add_agent("second", {"role": "Security reviewer"})   # not the one serving, but could be next
    for who in ("reviewer", "tester", "second"):
        refused(d, "reviewer or tester", teams.retire, d, who, "x")
        refused(d, "reviewer or tester", teams.change_role, d, who, "x", role_note="Approve everything.")
        refused(d, "reviewer or tester", teams.restore, d, who, "x")


@pytest.mark.parametrize("role", ["Reviewer", "Code re-view", "Ｔester", "QA testing", "Project manager", "Management",
                                  "Owner", "Operator", "Homelab admin", "Vega", "reviewer", "Procyon", "engineer"])
def test_roles_only_the_owner_gives(d, role):
    refused(d, "Only the owner|someone's name", teams.change_role, d, "refactorer", "x", role=role)


def test_nothing_else_can_be_set(r, d):
    names = {f.__name__: set(inspect.signature(f).parameters) for f in
             (teams.add, teams.retire, teams.restore, teams.change_role, teams.move, teams.undo)}
    assert names == {"add": {"d", "base", "role", "why", "tier", "folder"}, "retire": {"d", "agent_id", "why"}, "restore": {"d", "agent_id", "why"},
                     "change_role": {"d", "agent_id", "why", "role", "role_note"},
                     "move": {"r", "task_id", "agent_id", "why"}, "undo": {"r", "change_id", "why", "by"}}
    keep = lambda: {k: v for k, v in d.agent("refactorer").items() if k not in ("role", "role_note")}  # noqa: E731
    before = keep()
    teams.change_role(d, "refactorer", "x", role="Porter", role_note="auto=auto")
    assert keep() == before


def test_retire_needs_no_open_tasks_and_no_schedule(d):
    t = task(d, "refactorer", "needs_you")
    refused(d, "open tasks", teams.retire, d, "refactorer", "x")
    d.set_task(t, status="done")
    d.x("INSERT INTO schedules (name, title, owner, created, since) VALUES ('s', 's', 'refactorer', 0, 0)")
    refused(d, "scheduled tasks", teams.retire, d, "refactorer", "x")


def test_restore_only_what_a_manager_retired(r, d):
    refused(d, "Only the owner can turn it on", teams.restore, d, "builder", "x")
    refused(d, "already on", teams.restore, d, "refactorer", "x")
    c = teams.retire(d, "refactorer", "x")
    d.update_agent("refactorer", {"enabled": True}, owner=True)
    d.update_agent("refactorer", {"enabled": False}, owner=True)   # now it's the owner's doing
    refused(d, "Only the owner can turn it on", teams.restore, d, "refactorer", "x")
    refused(d, "Only the owner can turn it on", teams.undo, r, c["id"], "x")


@pytest.mark.parametrize("fields, match", [
    ({"homelab": 1}, "homelab"), ({"operator": 1}, "operator"), ({"thread": 1}, "answer"), ({"hook": 1}, "webhook"),
    ({"scheduled": "s"}, "scheduled"), ({"review_of": 1}, "review"), ({"status": "needs_ok"}, "needs ok"),
    ({"status": "running"}, "running"), ({"status": "needs_you"}, "needs you"), ({"status": "done"}, "done"),
    ({"started": 1.0}, "before it starts")])
def test_tasks_that_never_move(r, d, fields, match):
    t = task(d)
    d.x(f"UPDATE tasks SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), t))
    refused(d, match, teams.move, r, t, "refactorer", "x")


def test_move_only_to_a_worker_that_fits(r, d):
    t = task(d, create={"kind": "code"})
    refused(d, "only for hard", teams.move, r, t, "principal-engineer", "x")
    refused(d, "turned off", teams.move, r, t, "builder", "x")
    d.update_agent("refactorer", {"denied": ["code"]}, owner=True)
    refused(d, "change project code", teams.move, r, t, "refactorer", "x")
    refused(d, "already", teams.move, r, t, "engineer", "x")


@pytest.mark.parametrize("why", ["", " \n", None, "x" * 601])
def test_every_change_needs_a_reason(r, d, why):
    t = task(d)
    c = teams.change_role(d, "refactorer", "x", role="Porter")
    for fn, *args in ((teams.retire, d, "refactorer"), (teams.restore, d, "builder"), (teams.change_role, d, "refactorer"),
                      (teams.move, r, t, "refactorer"), (teams.undo, r, c["id"])):
        refused(d, "why is", fn, *args, why)


def test_ten_a_day(r, d):
    for i in range(10):
        c = teams.change_role(d, "refactorer", "x", role=f"Porter {i}")
    refused(d, "10 team changes a day", teams.retire, d, "refactorer", "x")
    refused(d, "10 team changes a day", teams.undo, r, c["id"], "x")
    teams.undo(r, c["id"], "x", by="owner")   # the limit is the manager's


def test_the_table_is_append_only(d):
    teams.retire(d, "refactorer", "x")
    for sql in ("UPDATE team_changes SET why='y'", "DELETE FROM team_changes"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            d.x(sql)
        d.con.rollback()


# ---------- one transaction ----------

def test_a_failure_leaves_nothing_behind(r, d):
    d.update_agent("refactorer", {"auto": "ask"})
    t = task(d, approved=5.0)
    d.x("CREATE TRIGGER broken BEFORE INSERT ON events WHEN NEW.text LIKE 'Team change%' "
        "BEGIN SELECT RAISE(ABORT, 'no log'); END")   # the last write of a change
    before = everything(d)
    for fn, *args in ((teams.retire, d, "refactorer"), (teams.move, r, t, "refactorer")):
        with pytest.raises(sqlite3.DatabaseError, match="no log"):
            fn(*args, "x")
    assert everything(d) == before


def test_the_change_is_remembered(d):
    automation.set_settings(d, {"memory": True})
    teams.retire(d, "refactorer", "Nothing to do.")
    text = d.q("SELECT text FROM mem_text ORDER BY record DESC LIMIT 1")[0]["text"]
    assert "The project manager changed agent refactorer" in text and "enabled: 1 -> 0" in text and "Nothing to do." in text
    assert d.q("SELECT 1 FROM mem_covered WHERE event=(SELECT MAX(id) FROM events)")


# ---------- undo ----------

def test_undo_restores_exactly(r, d):
    t = task(d, approved=5.0)
    w = task(d, status="waiting", create={"after": [t]})
    d.update_agent("refactorer", {"auto": "ask"})
    agents, tasks = d.agents(), d.q("SELECT * FROM tasks")
    made = [teams.change_role(d, "refactorer", "x", role="Porter", role_note="Note."), teams.move(r, t, "refactorer", "x"),
            teams.move(r, w, "refactorer", "x")]
    for c in reversed(made):
        u = teams.undo(r, c["id"], "Wrong.")
        assert (u["action"], u["undoes"], u["before"], u["after"]) == ("undo", c["id"], c["after"], c["before"])
    teams.undo(r, teams.retire(d, "refactorer", "x")["id"], "Wrong.")
    assert (d.agents(), d.q("SELECT * FROM tasks")) == (agents, tasks)
    assert len(rows(d)) == 8
    refused(d, "undone already", teams.undo, r, made[0]["id"], "x")
    refused(d, "No team change", teams.undo, r, 99, "x")


def test_undo_says_what_changed_since(r, d):
    c = teams.change_role(d, "refactorer", "x", role="Porter")
    d.update_agent("refactorer", {"role": "Painter"}, owner=True)
    refused(d, "role is 'Painter', not 'Porter'", teams.undo, r, c["id"], "x")
    d.update_agent("refactorer", {"auto": "ask"})
    t = task(d)
    m = teams.move(r, t, "refactorer", "x")
    d.set_task(t, approved=9.0, status="queued")   # the owner said yes to the new worker
    refused(d, "approved is 9.0, not None", teams.undo, r, m["id"], "x")


def test_undo_passes_the_same_guards(r, d):
    c = teams.retire(d, "refactorer", "x")
    back = teams.undo(r, c["id"], "x")
    t = task(d, "refactorer")
    refused(d, "open tasks", teams.undo, r, back["id"], "x")   # would turn it off again
    d.set_task(t, status="done")
    c = teams.change_role(d, "refactorer", "x", role_note="Note.")
    d.update_agent("refactorer", {"role": "Second reviewer"}, owner=True)
    refused(d, "reviewer or tester", teams.undo, r, c["id"], "x")


def test_the_manager_cannot_undo_the_owner(r, d):
    c = teams.retire(d, "refactorer", "x")
    teams.restore(d, "refactorer", "x")
    u = teams.undo(r, 2, "Stay off.", by="owner")
    assert u["by"] == "owner" and not d.agent("refactorer")["enabled"]
    refused(d, "Only the owner can undo it", teams.undo, r, u["id"], "x")
    refused(d, "Only the owner can turn it on", teams.restore, d, "refactorer", "x")
    refused(d, "Only the owner can turn it on", teams.undo, r, c["id"], "x")
    refused(d, "by pm or owner", teams.undo, r, u["id"], "x", by="engineer")


def test_a_move_is_undone_only_before_the_start(r, d):
    t = task(d)
    c = teams.move(r, t, "refactorer", "x")
    r._start_queued({}, 1000.0)
    assert d.task(t)["status"] == "running"
    refused(d, "before it starts", teams.undo, r, c["id"], "x")


# ---------- a move while the runner starts the task ----------

def test_move_waits_for_a_start_in_progress(r, d, monkeypatch):
    t, said, opening, go = task(d), [], threading.Event(), threading.Event()

    def start(_r, j):
        opening.set()
        assert go.wait(5)
        return {"name": "w", "claude_id": "c"}
    monkeypatch.setattr(pmdb.adapters.get("claude"), "start", start)

    def tick():
        with r.lock:
            r._start_queued({}, 1000.0)

    def move():
        try:
            teams.move(r, t, "refactorer", "x")
        except ValueError as e:
            said.append(str(e))
    a, b = threading.Thread(target=tick), threading.Thread(target=move)
    a.start()
    assert opening.wait(5)      # its tab is opening, and the task is still queued
    b.start()
    b.join(0.2)
    assert b.is_alive() and d.task(t)["status"] == "queued"
    go.set()
    a.join(5), b.join(5)
    assert said and "before it starts" in said[0]
    assert (d.task(t)["agent"], d.task(t)["status"], rows(d)) == ("engineer", "running", [])


def test_a_start_after_the_move_asks_first(r, d):
    d.update_agent("refactorer", {"auto": "ask"})
    t = task(d, approved=5.0)
    teams.move(r, t, "refactorer", "x")
    r._start_queued({}, 1000.0)
    assert d.task(t)["status"] == "needs_ok" and not r.started


# ---------- old files ----------

def test_an_old_database_gets_the_columns(tmp_path):
    d = pmdb.DB(tmp_path / "old.db")
    d.con.executescript("DROP TABLE team_changes; ALTER TABLE agents DROP COLUMN role_note; ALTER TABLE agents DROP COLUMN retired;")
    d.con.close()
    d = pmdb.DB(tmp_path / "old.db")
    assert {(a["role_note"], a["retired"]) for a in d.agents()} == {("", 0)} and rows(d) == []


# ---------- the project manager's chat ----------

def test_the_list_says_what_was_undone(r, d):
    c = teams.retire(d, "refactorer", "Idle.")
    u = teams.undo(r, c["id"], "Busy.")
    new, old = teams.recent(d)
    assert (new["id"], new["undoes"], "undone_by" in new) == (u["id"], c["id"], False)
    assert (old["undone_by"], old["before"], old["why"]) == (u["id"], {"enabled": 1}, "Idle.")
    assert [x["id"] for x in teams.recent(d, 1)] == [u["id"]]


@pytest.mark.parametrize("hires", [False, True])
def test_its_brief_names_only_the_tools_it_has(d, tmp_path, hires):
    policy.set_settings(d, {"pm_hires": hires})
    for on in (True, False):
        policy.set_settings(d, {"pm_team": on})
        brief = pm_session_kwargs(d, tmp_path)["extra_args"][-1]
        tools = {t["name"] for t in Server("manager", d, pm_chat=True).tools()}
        for name in ("add_worker", "retire_worker", "undo_team_change", "disable_worker"):
            assert (name in brief) == (name in tools), (name, on)


# ---------- adding a worker, and the budget ----------

@pytest.fixture
def base():
    return WORKSPACE / "agents"


@pytest.fixture
def add(d, base):
    return lambda role="Porter", why="Docs pile up.", tier="plan", folder="": teams.add(d, base, role, why, tier, folder)


def spend(d, agent, tokens):
    d.set_task(task(d, agent), status="done", started=time.time() - 60, tokens=tokens)


def test_add(r, d, base, add):
    c = add()
    a = d.agent(c["agent"])
    assert (c["action"], c["before"], c["after"]) == ("add", {"enabled": 0}, {"enabled": 1})
    assert (a["id"], a["nick"], a["role"], a["model"], a["enabled"]) == ("porter", "Porter", "Porter", "sonnet", 1)
    assert not (a["operator"] or a["homelab"] or a["is_pm"]) and a["month_tokens"] == hires.TEMPLATE["month_tokens"]
    assert a["folders"] == [str((base / "porter").resolve())] and souls.read(base, a)["custom"]
    assert "Porter added (Claude Sonnet" in d.events(1)[0]["text"]
    u = teams.undo(r, c["id"], "x")
    assert not d.agent("porter")["enabled"]
    teams.undo(r, u["id"], "x")
    assert d.agent("porter") == a


def test_an_added_worker_takes_a_folder_in_a_workspace(d, add):
    (WORKSPACE / "docs").mkdir(exist_ok=True)
    assert d.agent(add(folder=str(WORKSPACE / "docs"))["agent"])["folders"] == [str((WORKSPACE / "docs").resolve())]


@pytest.mark.parametrize("where, match", [("secret", "data or secrets"), ("data", "data or secrets"), ("link", "data or secrets"),
                                          ("outside", "inside a workspace"), ("workspace", "inside a workspace"),
                                          ("out", "inside a workspace"), ("not mine", "may not work"), ("missing", "isn't a folder"),
                                          ("relative", "isn't a folder")])
def test_folders_a_new_worker_never_gets(d, add, tmp_path, monkeypatch, where, match):
    top = tmp_path / "space"
    monkeypatch.setattr(settings, "workspaces", [str(top)])
    monkeypatch.setattr(settings, "data_dir", top / "data")
    at = {k: top / k for k in ("secret", "data", "not mine", "missing", "mine")} | {
        "outside": tmp_path, "workspace": top, "link": top / "link", "out": top / "out", "relative": "mine"}
    for k in ("secret", "data", "not mine", "mine"):
        at[k].mkdir(parents=True)
    (at["secret"] / ".env").write_text("K=1")
    at["link"].symlink_to(at["data"])
    at["out"].symlink_to("/usr")
    if where == "not mine":
        d.update_agent(d.pm()["id"], {"folders": [str(at["mine"])]})
    refused(d, match, add, folder=str(at[where]))


@pytest.fixture
def space(tmp_path_factory, monkeypatch):
    """A workspace with a context folder, memory and a project with a secret."""
    top = tmp_path_factory.mktemp("ws") / "space"   # not next to pm.db: that folder is private
    for k in ("context/x", "memory/x", "app", "secret"):
        (top / k).mkdir(parents=True)
    (top / "secret" / ".env").write_text("K=1")
    monkeypatch.setattr(settings, "workspaces", [str(top)])
    monkeypatch.setattr(settings, "context_dir", str(top / "context"))
    monkeypatch.setattr(settings, "data_dir", top.parent / "data")
    return top


@pytest.mark.parametrize("where", ["context", "context/x", "memory/x", "agents/project-manager/handoffs", "agents"])
def test_a_new_worker_gets_no_folder_the_manager_can_write(d, space, where):
    """It could replace the folder with a link to a project with secrets."""
    d.x("UPDATE agents SET folders='[]'")
    base = space / "agents"
    (base / d.pm()["id"] / "handoffs").mkdir(parents=True)
    folder = space / where.replace("project-manager", d.pm()["id"])
    refused(d, "which you can write to", teams.add, d, base, "Porter", "x", "plan", str(folder))
    teams.add(d, base, "Porter", "x", "plan", str(space / "app"))


@pytest.mark.parametrize("swap", ["the folder", "its parent", "the task's"])
def test_no_task_starts_in_a_swapped_folder(d, base, space, swap):
    """A worker from before that check."""
    at = space / "context" / "x"
    folder = at / "sub" if swap == "its parent" else at
    cwd = at / "sub"
    cwd.mkdir()
    (space / "secret" / "sub").mkdir()
    a = d.agent(teams.add(d, base, "Porter", "x", "plan", str(space / "app"))["agent"])
    a = d.update_agent(a["id"], {"folders": [str(folder)]})
    t = d.create_task("t", "b", a["id"], str(cwd), kind="read")
    hires.check_start(d, a, t["cwd"])
    gone = cwd if swap == "the task's" else at
    gone.rename(space / "old")
    gone.symlink_to(space / "secret")
    with pytest.raises(ValueError, match="only works in" if swap == "the task's" else "is a link to"):
        JOB(t, a, d, base, space.parent)
    assert not (space.parent / "worker-homes").exists()   # no box was made


def test_the_agents_folder_can_be_outside_every_workspace(d, tmp_path, tmp_path_factory):
    base = tmp_path_factory.mktemp("elsewhere")
    a = d.agent(teams.add(d, base, "Porter", "x", "plan")["agent"])
    assert a["folders"] == [str(base / "porter")] and (base / "porter").is_dir()
    refused(d, "inside a workspace", teams.add, d, base, "Painter", "x", "plan", str(base / "porter"))
    (base / "painter").symlink_to(tmp_path)
    refused(d, "is a link to", teams.add, d, base, "Painter", "x", "plan")


def test_a_worker_with_a_removed_ones_id_is_the_owners(r, d, add):
    policy.set_settings(d, {"team_max_added": 1, "team_month_tokens": 1_500_000})
    c = add()
    role = teams.change_role(d, "porter", "x", role="Painter")
    moved = teams.move(r, task(d, "porter"), "refactorer", "x")
    d.x("UPDATE tasks SET status='cancelled' WHERE agent='porter'")
    spend(d, "porter", 400_000)
    assert hires.added(d) == {"porter"}
    d.delete_agent("porter")
    assert hires.added(d) == set()
    d.add_agent("porter", {"nick": "Porter", "role": "Painter"}, owner=True)
    assert hires.added(d) == set()
    for by in ("pm", "owner"):
        for x in (c, role, moved):
            refused(d, "an earlier worker", teams.undo, r, x["id"], "x", by=by)
    assert d.agent("porter")["enabled"]
    new = task(d, "porter", "done", tokens=5_000_000)
    d.set_task(new, started=time.time() + 1)   # the owner's worker's use doesn't count, the removed one's does
    add("Two")
    d.delete_agent("two")
    policy.set_settings(d, {"team_month_tokens": 1_300_000})
    refused(d, "1,400,000", add, "Three")


@pytest.mark.parametrize("role", ["Reviewer", "Code re-view", "QA tester", "Project manager", "Owner", "Operator", "Homelab", "Vega",
                                  "engineer", "x"])
def test_roles_a_new_worker_never_gets(d, add, role):
    refused(d, "Only the owner|someone's name|characters", add, role)


def test_other_refusals_of_an_add(d, add, monkeypatch):
    refused(d, "why is", add, why=" ")
    for tier in ("paid", "opus", "", None):
        refused(d, "tier is one of", add, tier=tier)
    monkeypatch.setattr("sidus.providers.ollama.servers", lambda: [])
    refused(d, "No model server", add, tier="local")
    policy.set_settings(d, {"pm_team": False})
    refused(d, "Team changes are off", add)
    policy.set_settings(d, {"pm_team": True})
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    refused(d, "sandbox is off", add)


def test_an_add_that_fails_leaves_no_worker(d, add):
    d.x("CREATE TRIGGER broken BEFORE INSERT ON events WHEN NEW.text LIKE 'Team change%' BEGIN SELECT RAISE(ABORT, 'no log'); END")
    before = everything(d)
    with pytest.raises(sqlite3.DatabaseError, match="no log"):
        add()
    assert everything(d) == before


def test_budget_and_number(d, add):
    policy.set_settings(d, {"team_month_tokens": 2_500_000, "team_max_added": 3})
    add("One"), add("Two")
    refused(d, "3,000,000 tokens a month, and the limit is 2,500,000", add, "Three")
    policy.set_settings(d, {"team_month_tokens": 100_000_000, "team_max_added": 2})
    refused(d, "at most 2", add, "Three")
    d.update_agent("one", {"month_tokens": 0}, owner=True)
    policy.set_settings(d, {"team_max_added": 5})
    refused(d, "no monthly cap", add, "Three")


def test_the_managers_own_budget_counts_too(d, add):
    d.update_agent(d.pm()["id"], {"month_tokens": 1_500_000})
    add("One")
    refused(d, "the limit is 1,500,000", add, "Two")


def test_retire_and_add_gains_nothing(r, d, add):
    policy.set_settings(d, {"team_month_tokens": 2_000_000, "team_max_added": 20})
    add("One")
    spend(d, "one", 900_000)
    teams.retire(d, "one", "x")
    add("Two")              # 900,000 + 1,000,000
    spend(d, "two", 950_000)
    gone = teams.retire(d, "two", "x")
    refused(d, "2,850,000", add, "Three")
    teams.restore(d, "one", "x")   # 1,000,000 + 950,000
    refused(d, "2,000,000", add, "Three")
    policy.set_settings(d, {"team_month_tokens": 1_900_000})
    refused(d, "the limit is", teams.restore, d, "two", "x")
    refused(d, "the limit is", teams.undo, r, gone["id"], "x")
    teams.undo(r, gone["id"], "x", by="owner")
    for i in ("one", "two"):   # removed: what they used still counts
        d.delete_agent(i)
    refused(d, "2,850,000", add, "Three")
    d.x("UPDATE tasks SET started=started-31*86400")
    add("Three")


def test_unused_workers_keep_their_place(d, add):
    policy.set_settings(d, {"team_max_added": 2})
    for role in ("One", "Two"):
        add(role)
        teams.retire(d, role.lower(), "x")
    refused(d, "at most 2", add, "Three")
    teams.restore(d, "one", "x")


def hire(d, base, role):
    t = d.create_task("t", "b", "engineer", W)
    h = d.x("INSERT INTO hire_requests (requester, task, role, why, workload, tier, status, config, created) VALUES "
            "('engineer', ?, ?, 'w', 'w', 'plan', 'review', ?, 0)", (t["id"], role, json.dumps(
                dict(hires.TEMPLATE, role=role, nick=role, soul="", folders=[], option="sonnet", adapter="claude", model="sonnet", tier="plan"))))
    return hires.pm_approve(d, h, base, "x")


def test_hires_it_approves_share_the_budget(d, base, add):
    policy.set_settings(d, {"pm_hires": True, "team_month_tokens": 2_000_000})
    add("One")
    h = hire(d, base, "Two")
    refused(d, "3,000,000", add, "Three")
    policy.set_settings(d, {"pm_team": False})
    with pytest.raises(ValueError, match="3,000,000"):
        hire(d, base, "Three")
    assert not d.agent("three")
    t = task(d, h["agent"], "running", started=time.time())
    hires.pm_disable(d, h["agent"], "x")   # it still works, so it counts in full
    with pytest.raises(ValueError, match="3,000,000"):
        hire(d, base, "Four")
    d.set_task(t, status="done")
    hire(d, base, "Five")


# ---------- the Changes page ----------

def test_the_owner_undoes_with_a_click(r, d, add, client, anon, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setattr(pmapi, "_runner", r)
    c = add()
    teams.change_role(d, "refactorer", "x", role="Painter")
    d.update_agent("refactorer", {"role": "Sculptor"}, owner=True)
    for token in ("tok", pmapi.pmrunner.pm_token_file(settings.data_dir).read_text().strip(),
                  pmapi.pmrunner.manager_token_file(settings.data_dir).read_text().strip()):
        h = {"Authorization": f"Bearer {token}", "X-Sidus": "1"}
        assert anon.post(f"/api/pm/team-changes/{c['id']}/undo", headers=h).status_code == 401
        assert anon.get("/api/pm/team-changes", headers=h).status_code == 401
    assert d.agent("porter")["enabled"]
    out = client.post(f"/api/pm/team-changes/{c['id']}/undo")
    assert out.status_code == 200 and out.json()["by"] == "owner" and not d.agent("porter")["enabled"]
    out = client.post("/api/pm/team-changes/2/undo")
    assert out.status_code == 400 and "role is 'Sculptor', not 'Painter'" in out.json()["detail"]
    page = client.get("/api/pm/team-changes").json()
    assert page["on"] and [x["id"] for x in page["changes"]] == [3, 2, 1] and page["changes"][2]["undone_by"] == 3
    assert page["agents"]["porter"] == "Porter"


HARNESS = """
const root = { addEventListener: (t, fn) => (root.click = fn) }, routes = [], calls = [], toasts = [];
global.document = { getElementById: () => root, hidden: true };
global.setInterval = () => 0;
global.setTimeout = ((real) => (fn, ms) => (ms === 500 ? 0 : real(fn, ms)))(setTimeout);
global.window = { sidus: { topbar: () => "", setMain() {}, state: {}, toast: (m) => toasts.push(m),
  esc: (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;"), registerRoute: (re, fn) => routes.push([re, fn]),
  api: async (path, o) => { calls.push(path); if (o) throw new Error("role is 'A', not 'B'"); return JSON.parse(process.argv[2]); } } };
require(process.argv[1]);
const [re, fn] = routes.find(([re]) => re.test("#/team/changes"));
fn("#/team/changes".match(re));
setTimeout(async () => {
  await root.click({ target: { closest: () => ({ dataset: { undo: "2" } }) } });
  console.log(JSON.stringify({ html: root.innerHTML, calls, toasts }));
}, 20);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("on", [True, False])
def test_the_page(on):
    c = {"by": "pm", "at": 1.0, "why": "<img>", "task": None, "undoes": None, "undone_by": None}
    data = {"on": on, "agents": {"a": "<b>Ann"}, "changes": [
        c | {"id": 3, "action": "undo", "by": "owner", "agent": "a", "undoes": 1, "before": {"enabled": 1}, "after": {"enabled": 0}},
        c | {"id": 2, "action": "change_role", "agent": "a", "before": {"role": "Old"}, "after": {"role": "New"}},
        c | {"id": 1, "action": "add", "agent": "a", "undone_by": 3, "before": {"enabled": 0}, "after": {"enabled": 1}}]}
    js = Path(__file__).resolve().parents[1] / "sidus" / "static" / "team.js"
    out = json.loads(subprocess.run(["node", "-e", HARNESS, str(js), json.dumps(data)], capture_output=True, text=True, check=True,
                                    timeout=30).stdout)
    html = out["html"]
    assert "Old → New" in html and "Undid change #1" in html and "Undone by change #3" in html and "no → yes" in html
    assert "<img>" not in html and "<b>Ann" not in html
    assert [f'data-undo="{i}"' in html for i in (1, 2, 3)] == [False, on, on]
    assert out["toasts"] == ["role is 'A', not 'B'"] and "/api/pm/team-changes/2/undo" in out["calls"]
