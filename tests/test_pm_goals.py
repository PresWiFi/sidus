import re
import sqlite3
import subprocess

import pytest

from sidus.pm import db as pmdb
from sidus.pm import goals, mcp


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


def structured(d):
    return [(r["event"], r["ref"]) for r in d.q("SELECT event, ref FROM events WHERE event IS NOT NULL ORDER BY id")]


def task(d, **more):
    return d.create_task("x", "y", "reviewer", "/tmp", **more)


def milestone(d):
    return goals.create_milestone(d, goals.create_goal(d, "Ship")["id"], "Sprint 1", starts="2027-01-01", due="2027-01-14")


def test_goals_and_milestones(d):
    g = goals.create_goal(d, "Ship", priority=1, project_id=3)
    assert g["status"] == "open" and goals.goals(d) == [g]
    a, b = goals.create_milestone(d, g["id"], "A"), goals.create_milestone(d, g["id"], "B")
    assert (a["position"], b["position"]) == (1, 2) and a["priority"] == 2
    assert goals.update_goal(d, g["id"], status="done")["status"] == "done"
    for bad in ({"priority": 4}, {"due": "soon"}, {"status": "closed"}, {"id": 9}, {"title": " "}):
        with pytest.raises(ValueError):
            goals.update_milestone(d, a["id"], **bad)
    with pytest.raises(ValueError):
        goals.create_milestone(d, 99, "C")


def test_tasks_and_backlog_planning_fields(d):
    m = milestone(d)
    t = task(d, milestone=m["id"], priority=1, due="2027-01-05")
    assert (t["milestone"], t["priority"], t["due"]) == (m["id"], 1, "2027-01-05")
    assert task(d)["priority"] == 2 and d.add_backlog("idea")["priority"] == 2
    assert d.add_backlog("idea", milestone=m["id"], priority=3)["milestone"] == m["id"]
    with pytest.raises(ValueError):
        task(d, milestone=99)


def test_unmerged_branch_is_not_done_and_only_owner_closes(d):
    m = milestone(d)
    t = task(d, milestone=m["id"])
    d.set_task(t["id"], status="done", collected=1.0, branch="b", merge="proposed")
    assert goals.unfinished(d, m["id"]) == [t["id"]]
    with pytest.raises(ValueError):
        goals.update_milestone(d, m["id"], status="done")
    assert goals.milestone(d, m["id"])["status"] == "open"
    assert goals.update_milestone(d, m["id"], status="done", owner=True)["status"] == "done"
    d.set_task(t["id"], merge="merged")
    goals.update_milestone(d, m["id"], status="open")
    assert goals.unfinished(d, m["id"]) == [] and goals.update_milestone(d, m["id"], status="done")["status"] == "done"


def test_retry_stands_in_for_its_task(d):
    m = milestone(d)
    t = task(d, milestone=m["id"])
    new = task(d, milestone=m["id"], retry_of=t["id"])
    assert goals.unfinished(d, m["id"]) == [new["id"]]


@pytest.fixture
def failed_with_branch(d, tmp_path):
    """A repository and a failed task in a milestone that left commits on branch `a`."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "start")
    git("checkout", "-q", "-b", "a")
    git("commit", "-q", "--allow-empty", "-m", "work")
    git("checkout", "-q", "main")
    m = milestone(d)
    t = task(d, milestone=m["id"])
    d.set_task(t["id"], status="failed", collected=1.0, repo=str(tmp_path), base_branch="main", branch="a")
    return git, m, t


def test_cancelled_retry_does_not_hide_an_unmerged_branch(d, failed_with_branch):
    _, m, t = failed_with_branch
    new = task(d, milestone=m["id"], retry_of=t["id"])
    d.set_task(new["id"], status="cancelled", collected=1.0)
    assert goals.unfinished(d, m["id"]) == [t["id"]]
    with pytest.raises(ValueError):
        goals.update_milestone(d, m["id"], status="done")
    d.set_task(t["id"], merge="discarded")
    assert goals.unfinished(d, m["id"]) == []


def test_merged_retry_that_covers_the_branch_closes_it(d, failed_with_branch):
    git, m, t = failed_with_branch
    new = task(d, milestone=m["id"], retry_of=t["id"])
    git("branch", "b", "a")
    d.set_task(new["id"], status="done", collected=1.0, repo=d.task(t["id"])["repo"], base_branch="main", branch="b",
               merge="proposed")
    assert goals.unfinished(d, m["id"]) == [t["id"], new["id"]]
    git("merge", "-q", "--no-ff", "b")
    git("branch", "-q", "-d", "b")
    d.set_task(new["id"], merge="merged")
    assert goals.unfinished(d, m["id"]) == []
    assert goals.update_milestone(d, m["id"], status="done")["status"] == "done"


def test_one_event_per_real_change(d):
    i = task(d)["id"]
    assert [e for e, _ in structured(d)] == ["task.status"]
    d.set_task(i, status="waiting", merge=None, held="x")   # nothing changes
    assert not d.move_task(i, "running", "done")             # lost
    assert len(structured(d)) == 1
    assert d.move_task(i, "waiting", "queued")
    d.set_task(i, status="done", merge="proposed")
    assert [e for e, _ in structured(d)][1:] == ["task.status", "task.status", "task.merge"]
    assert '"from": null, "to": "proposed"' in structured(d)[-1][1]
    assert [e["text"] for e in d.events()] == ["#1 x handed to Vega"]
    assert set(d.events()[0]) == {"id", "ts", "kind", "task", "agent", "text"}


def test_event_and_change_share_a_transaction(d, monkeypatch):
    i = task(d)["id"]

    def fail(*a):
        raise sqlite3.OperationalError("disk")
    monkeypatch.setattr(d, "_event", fail)
    for change in (lambda: d.set_task(i, status="done"), lambda: d.move_task(i, "waiting", "queued"), lambda: task(d)):
        with pytest.raises(sqlite3.OperationalError):
            change()
    assert d.task(i)["status"] == "waiting" and len(d.tasks()) == 1


def test_mcp_cannot_write_structured_events():
    with open(mcp.__file__) as f:
        source = f.read()
    assert not re.search(r"\b_event\(|INTO events", source)


def test_old_database_migrates(tmp_path):
    path = tmp_path / "pm.db"
    old = pmdb.DB(path)
    i = task(old)["id"]
    old.add_backlog("idea")
    old.con.executescript("DROP TABLE goals; DROP TABLE milestones; DELETE FROM events WHERE event IS NOT NULL;")
    for table, cols in (("tasks", ("milestone", "priority", "due")), ("backlog", ("milestone", "priority", "due")),
                        ("events", ("event", "ref"))):
        for c in cols:
            old.con.execute(f"ALTER TABLE {table} DROP COLUMN {c}")
    old.con.commit()
    before = [len(old.q(f"SELECT * FROM {t}")) for t in ("tasks", "backlog", "events")]
    old.con.close()
    d = pmdb.DB(path)
    assert [len(d.q(f"SELECT * FROM {t}")) for t in ("tasks", "backlog", "events")] == before == [1, 1, 1]
    assert d.task(i)["priority"] == 2 and d.backlog()[0]["priority"] == 2 and goals.goals(d) == []
    d.move_task(i, "waiting", "queued")
    assert len(structured(d)) == 1
