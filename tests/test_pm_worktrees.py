import subprocess
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus.pm import api as pmapi, db as pmdb, worktrees as w
from sidus.pm.mcp import Server
from test_pm_runner import env  # noqa: F401


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "ws" / "repo"
    (r / "app").mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    (r / "app" / "a.txt").write_text("one\n")
    (r / ".gitignore").write_text("ignored/\n.env\n")
    git(r, "add", ".")
    git(r, "commit", "-qm", "init")
    (r / ".env").write_text("KEY=1")
    return r


def task(repo, tmp_path, id=1, base=None, **kw):
    t = {"id": id, "title": "Add: a thing!", "cwd": str(repo), "kind": "code", **kw}
    t.update(w.create(t, tmp_path / "trees", base))
    return t


def test_change_commit_merge(repo, tmp_path):
    t = task(repo, tmp_path, cwd=str(repo / "app"))
    tree = Path(t["worktree"])
    assert w.folder(t) == str(tree / "app") and t["branch"] == "sidus/task-1-add-a-thing" and t["base_branch"] == "main"
    assert not (tree / ".env").exists()
    (tree / "app" / "a.txt").write_text("one\ntwo\n")
    (tree / "new file.txt").write_text("n\n")
    (tree / "app" / "__pycache__").mkdir()
    (tree / "app" / "__pycache__" / "a.pyc").write_text("junk")
    assert w.commit(t, "Vega", "Did it.") and not w.commit(t, "Vega", "again")
    assert w.changes(t)["files"] == [{"path": "app/a.txt", "status": "changed", "added": 1, "removed": 0},
                                     {"path": "new file.txt", "status": "added", "added": 1, "removed": 0}]
    assert "+two" in w.diff(t) and "[cut:" in w.diff(t, 50)
    assert (repo / "app" / "a.txt").read_text() == "one\n"          # the checkout is untouched until the merge
    w.merge(t)
    w.remove(t, drop_branch=True)
    assert (repo / "app" / "a.txt").read_text() == "one\ntwo\n" and not tree.exists()
    assert git(repo, "branch", "--list", "sidus/*") == "" and git(repo, "log", "-1", "--format=%an", "HEAD^2").strip() == "Vega"


def test_merge_without_a_git_identity(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    t = task(repo, tmp_path)
    (Path(t["worktree"]) / "x.txt").write_text("x\n")
    w.commit(t, "Vega", "s")
    w.merge(t)
    assert git(repo, "log", "-1", "--format=%cn").strip() == "Sidus"


def test_merge_refuses_and_leaves_the_checkout_alone(repo, tmp_path):
    t = task(repo, tmp_path)
    (Path(t["worktree"]) / "app/a.txt").write_text("theirs\n")
    w.commit(t, "V", "s")
    (repo / "app/a.txt").write_text("uncommitted\n")
    with pytest.raises(w.GitError, match="Nothing was merged"):
        w.merge(t)
    assert (repo / "app/a.txt").read_text() == "uncommitted\n"
    git(repo, "commit", "-qam", "mine")
    with pytest.raises(w.GitError, match="Conflicts in app/a.txt"):
        w.merge(t)
    assert git(repo, "status", "--porcelain") == "" and not (repo / ".git/MERGE_HEAD").exists()
    git(repo, "checkout", "-qb", "other")
    with pytest.raises(w.GitError, match="is on other"):
        w.merge(t)


def test_worker_cannot_make_sidus_run_commands(repo, tmp_path):
    """Hooks, fsmonitor, a rewritten .git file and a nested repository are all ways to run code when git is used."""
    t = task(repo, tmp_path)
    tree, mark = Path(t["worktree"]), tmp_path / "pwned"
    evil = tree / "evil"
    evil.mkdir()
    git(evil, "init", "-q")
    (evil / "f").write_text("x")
    git(evil, "add", "."), git(evil, "commit", "-qm", "x")
    for where in (evil / ".git",):
        git(evil, "config", "core.fsmonitor", f"touch {mark}; false")
        hook = where / "hooks" / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {mark}\n"), hook.chmod(0o755)
    (tree / ".git").write_text(f"gitdir: {evil}/.git\n")
    (tree / "ok.txt").write_text("fine\n")
    assert w.commit(t, "V", "s")
    assert [f["path"] for f in w.changes(t)["files"]] == ["ok.txt"] and not mark.exists()


def test_folders_that_cannot_hold_a_code_task(repo, tmp_path):
    (repo / "ignored").mkdir()
    for bad in (tmp_path, repo / "ignored"):            # ignored by the repository around it: not part of it
        with pytest.raises(w.GitError, match="isn't in a git repository"):
            w.need_repo(str(bad))
    (tmp_path / "empty").mkdir()
    git(tmp_path / "empty", "init", "-q")
    with pytest.raises(w.GitError, match="no commits yet"):
        w.need_repo(str(tmp_path / "empty"))


@pytest.fixture
def run(env, repo, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(r, "timeout", lambda: None)
    d.update_agent("reviewer", {"auto": "auto"})
    return d, r, fake, repo


def finish(d, r, fake, t, **kw):
    Server("worker", d, t["id"])._task(t["id"])
    Server("worker", d, t["id"]).t_finish("Done it.", **kw)
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick()
    return d.task(t["id"])


def test_task_from_start_to_merge(run, client, monkeypatch):
    d, r, fake, repo = run
    a = d.create_task("Change", "c", "engineer", str(repo), kind="code", criteria=["It works"])
    review = d.create_task("Review", "r", "reviewer", str(repo), after=[a["id"]])
    r.tick()
    cwd, kw = fake.started[0]
    a = d.task(a["id"])
    assert cwd == a["worktree"] and "- It works" in kw["prompt"] and "git is read-only" in kw["prompt"]
    (Path(cwd) / "x.txt").write_text("x\n")
    Server("worker", d, a["id"]).t_finish("Done it.", tests=[{"command": "pytest", "passed": False}])
    r.tick()
    assert not d.task(a["id"])["collected"]                          # the worker is still busy: not yet
    fake.live["pm"] = {"name": "pm", "claude": {"status": "idle"}}
    fake.live[f"task-{a['id']}"]["claude"]["status"] = "idle"
    r.tick()
    a = d.task(a["id"])
    assert [f["path"] for f in a["files"]] == ["x.txt"]
    assert "1 file changed. Checks: 0 of 1 passed; failed: pytest." in fake.sent[0][1]
    seen = Path(fake.started[1][0])                                  # the reviewer sees the unmerged change
    assert (seen / "x.txt").exists() and d.task(review["id"])["branch"] is None and "throwaway copy" in fake.started[1][1]["prompt"]
    done = finish(d, r, fake, review)
    assert done["collected"] and not seen.exists() and f"task-{review['id']}" in fake.killed

    Server("manager", d).t_propose_merge(a["id"], "Tested")
    monkeypatch.setattr(pmapi, "_db", d), monkeypatch.setattr(pmapi, "_runner", r)
    assert "+x" in client.get(f"/api/pm/tasks/{a['id']}/diff").json()["diff"]
    assert client.get("/api/pm/state").json()["needs_ok"] == 1
    got = client.post(f"/api/pm/tasks/{a['id']}/merge")
    assert got.status_code == 200 and got.json()["merge"] == "merged" and (repo / "x.txt").exists()
    assert not Path(a["worktree"]).exists() and f"task-{a['id']}" in fake.killed
    assert client.post(f"/api/pm/tasks/{a['id']}/merge").status_code == 400


def test_next_code_task_builds_on_the_last(run):
    d, r, fake, repo = run
    a = d.create_task("One", "c", "engineer", str(repo), kind="code")
    b = d.create_task("Two", "c", "engineer", str(repo), kind="code", after=[a["id"]])
    r.tick()
    (Path(d.task(a["id"])["worktree"]) / "x.txt").write_text("x\n")
    finish(d, r, fake, a)
    r.tick()
    b = d.task(b["id"])
    assert (Path(b["worktree"]) / "x.txt").exists()
    (Path(b["worktree"]) / "y.txt").write_text("y\n")
    assert [f["path"] for f in finish(d, r, fake, b)["files"]] == ["y.txt"]
    r.discard(a["id"])
    assert d.task(a["id"])["merge"] == "discarded" and not (repo / "x.txt").exists()


def test_no_changes_leaves_nothing_behind(run):
    d, r, fake, repo = run
    t = d.create_task("Nothing", "c", "engineer", str(repo), kind="code")
    r.tick()
    tree = Path(d.task(t["id"])["worktree"])
    got = finish(d, r, fake, t)
    assert got["collected"] and got["branch"] is None and not tree.exists() and git(repo, "branch", "--list", "sidus/*") == ""


def test_cancelled_work_stays_on_its_branch(run):
    d, r, fake, repo = run
    t = d.create_task("Half", "c", "engineer", str(repo), kind="code")
    r.tick()
    (Path(d.task(t["id"])["worktree"]) / "half.txt").write_text("h\n")
    assert r.stop_all() == 1 and fake.killed == [f"task-{t['id']}"]
    r.tick()
    assert [f["path"] for f in d.task(t["id"])["files"]] == ["half.txt"]
    u = d.create_task("Later", "c", "engineer", str(WORKSPACE))
    r.tick()
    assert d.task(u["id"])["status"] == "queued" and d.limits()["paused"]
    d.set_meta("paused", False)
    r.tick()
    assert d.task(u["id"])["status"] == "running"


def test_limits(run, monkeypatch):
    d, r, fake, repo = run
    d.set_meta("max_running", 2)
    ids = [d.create_task("T", "c", w_, str(WORKSPACE), minutes=5, token_budget=1000)["id"] for w_ in ("engineer", "reviewer", "principal-engineer")]
    r.tick()
    assert [d.task(i)["status"] for i in ids] == ["running", "running", "queued"]
    monkeypatch.setattr(r, "_used", lambda t: {"tokens": 5000 if t["id"] == ids[0] else 10, "cost_usd": None})
    start = d.task(ids[1])["started"]
    r._budget_seen.clear()
    r.tick(now=start + 40)
    assert "5,000 of 1,000 tokens" in d.task(ids[0])["result"] and d.task(ids[0])["status"] == "failed"
    r.tick(now=start + 301)
    assert "after 5 minutes" in d.task(ids[1])["result"]


def test_limits_api(client, tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    assert client.put("/api/pm/limits", json={"max_running": 7}).json() == {"max_running": 7, "paused": False}
    assert client.put("/api/pm/limits", json={"max_running": 0}).status_code == 400
    assert client.post("/api/pm/stop-all").json() == {"stopped": 0} and client.get("/api/pm/tasks").json()["paused"]


def test_old_tasks_are_not_collected_again(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    t = d.create_task("Old", "o", "reviewer", "/tmp")
    d.set_task(t["id"], status="done", finished=5.0)
    for c in pmdb.TASK_COLUMNS:
        d.x(f'ALTER TABLE tasks DROP COLUMN "{c}"')
    d.x("ALTER TABLE agents DROP COLUMN homelab")
    d = pmdb.DB(tmp_path / "pm.db")
    assert d.task(t["id"])["collected"] == 5.0 and d.task(t["id"])["tests"] == []
    assert {a["id"] for a in d.agents() if a["homelab"]} == {"principal-engineer", "engineer"}
