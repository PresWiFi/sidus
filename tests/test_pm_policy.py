"""Auto-merge rules and auto-deploy with rollback. No systemctl: restart, health check and launcher are fakes."""
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import sidus
from conftest import WORKSPACE
from sidus.pm import api as pmapi, deploy, mcp, policy, runner as pmrunner, worktrees as w
from sidus.pm import waiting
from sidus.notify import db as ndb
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git


NO_SANDBOX = policy._no_sandbox


@pytest.fixture
def auto(env, tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_no_sandbox", lambda: None)   # run_tests is a fake here
    d, r, fake, pct, notes = env
    repo = WORKSPACE / f"policy-{tmp_path.name}"
    (repo / "sidus" / "pm").mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "sidus" / "__init__.py").write_text('__version__ = "2.0"\n')
    (repo / "sidus" / "auth.py").write_text("a\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    launched = []
    r.launch = lambda job, script: launched.append(json.loads(job.read_text()))
    r.run_tests = lambda *a: ("passed", "")
    r.spawn = lambda job: job()
    policy.set_settings(d, {"auto_merge": True, "test_cmd": "true"})

    def proposed(path="x.txt", tests=True, review=True, text="x\n", repo=repo, verdict="approve", reviewer="reviewer"):
        t = d.create_task("Change", "x", "engineer", str(repo), kind="code", review=review)
        t = d.set_task(t["id"], **w.create(t, tmp_path / "trees"))
        f = Path(t["worktree"]) / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        w.commit(t, "P", "done")
        checks = [{"command": "pytest", "passed": tests, "details": ""}] if tests is not None else []
        if review and verdict:
            rv = d.create_task("Review", "x", reviewer, str(repo), [t["id"]], review_of=t["id"])
            d.set_task(rv["id"], status="done", collected=1, verdict=verdict, reported=1)
        return d.set_task(t["id"], status="done", collected=1, finished=1, reported=1, merge="proposed", reviewed=1,
                          merge_note="Why.", tests=checks, files=w.changes(t)["files"])
    return d, r, notes, repo, proposed, launched


def checked(r, t):
    r.check()
    return t


def test_off_by_default(env):
    d = env[0]
    s = policy.get_settings(d)
    assert not s["auto_merge"] and not s["auto_deploy"] and not s["deploy_busy"]
    assert not s["task_limits"] and s["task_memory_mb"] == 2048 and s["task_cpu_percent"] == 200


def test_task_limit_values_are_checked(env):
    d = env[0]
    with pytest.raises(ValueError, match="256 to 131,072"):
        policy.set_settings(d, {"task_limits": True, "task_memory_mb": 100})
    with pytest.raises(ValueError, match="10 to 6,400"):
        policy.set_settings(d, {"task_cpu_percent": 0})


def test_merges_a_clean_proposal_and_reports_it(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "merged" and (repo / "x.txt").exists()
    assert any("Sidus merged #" in n for n in notes)
    assert any("version 2.0" in e["text"] and "#/rollback" in e["text"] for e in d.events())


@pytest.mark.parametrize("kw, why", [
    ({"review": False}, "no review by another worker"),
    ({"verdict": None}, "no review by another worker"),
    ({"reviewer": "engineer"}, "no review by another worker"),
    ({"verdict": "changes"}, "didn't approve"),
    ({"path": "sidus/auth.py"}, "protected"),
    ({"path": "sidus/pm/policy.py"}, "protected"),
    ({"path": "sidus/integrations.py"}, "protected"),
    ({"path": "sidus/auth/__init__.py"}, "protected"),                  # a package would shadow auth.py
    ({"path": "sidus/auth.cpython-313-x86_64-linux-gnu.so"}, "protected"),
    ({"path": "sidus/app.py"}, "protected"),
    ({"path": "sidus/static/policy.js"}, "protected"),
    ({"path": "tests/test_x.py"}, "protected"),
    ({"path": "docs/security.md"}, "protected"),
    ({"path": "deploy/sidus.env.example"}, "protected"),
    ({"path": "requirements.txt"}, "protected"),
    ({"path": "json.py"}, "protected"),
    ({"path": "vendor/thing/__init__.py"}, "protected"),
    ({"path": "lib/mod.so"}, "protected"),
    ({"path": "lib/mod.pyd"}, "protected"),
])
def test_holds(auto, kw, why):
    d, r, notes, repo, proposed, _ = auto
    t = proposed(**kw)
    policy.auto_merge(r, 1)
    waiting.tick(r)
    policy.auto_merge(r, 2)
    waiting.tick(r)
    got = d.task(t["id"])
    assert got["merge"] == "proposed" and why in got["merge_note"] and got["merge_note"].endswith("\nWhy.")
    assert notes.count("A merge needs your OK") == 1


def test_a_symlink_is_held(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    (Path(t["worktree"]) / "docs").symlink_to("sidus")
    w.commit(t, "P", "link")
    policy.auto_merge(r, 1)
    assert "protected files: docs" in d.task(t["id"])["merge_note"]


def test_protected_matching():
    hit = lambda path, pattern: policy.protected_in([path], [pattern])  # noqa: E731
    for path in ("sidus/auth.py", "sidus/auth/__init__.py", "sidus/auth.so", "sidus/auth.pyc"):
        assert hit(path, "auth.py") and hit(path, "sidus/auth.py")
    assert hit("sidus.py", "sidus/**") and not hit("docs/sidus/x.md", "sidus/**")
    assert not hit("sidus/author.py", "auth.py") and not hit("x.txt", "*.py")


def test_other_repositories_have_no_protected_files(auto):
    d, r, notes, repo, proposed, _ = auto
    other = repo.with_name(repo.name + "-other")
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    git(other, "commit", "-qm", "init", "--allow-empty")
    t = proposed("tests/sidus/auth.py", repo=other, tests=False)   # the worker's own test report doesn't count either
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "merged"


def test_sidus_tests_decide(auto):
    d, r, notes, repo, proposed, _ = auto
    ran = []
    r.run_tests = lambda r, t, command, *a: ran.append(command) or ("failed", "the test command failed with code 1")
    t = proposed()
    policy.auto_merge(r, 1)
    policy.auto_merge(r, 2)
    assert d.task(t["id"])["merge"] == "proposed" and "failed with code 1" in d.task(t["id"])["merge_note"] and ran == ["true"]
    r.run_tests = lambda *a: ("passed", "")
    policy.set_settings(d, {"test_cmd": ""})
    policy.auto_merge(r, 3)
    assert "no test command" in d.task(t["id"])["merge_note"]
    policy.set_settings(d, {"test_cmd": "make test"})   # another command: the old result doesn't count
    policy.auto_merge(r, 4)
    assert d.task(t["id"])["merge"] == "merged"


def test_proposing_again_tests_again(auto):
    d, r, notes, repo, proposed, _ = auto
    r.run_tests = lambda *a: ("failed", "a flaky test")
    t = proposed()
    policy.auto_merge(r, 1)
    r.run_tests = lambda *a: ("passed", "")
    policy.auto_merge(r, 2)
    assert d.task(t["id"])["merge"] == "proposed"
    mcp.Server("manager", d).t_propose_merge(t["id"], "Flaky.")
    policy.auto_merge(r, 3)
    assert d.task(t["id"])["merge"] == "merged"


def test_tests_never_run_without_the_sandbox(auto, monkeypatch):
    d, r, notes, repo, proposed, _ = auto
    monkeypatch.setattr(policy, "_no_sandbox", NO_SANDBOX)
    t = proposed()
    state, why = policy.run_tests(r, t, "true", *w.heads(t))
    assert state == "not_checked" and "sandbox" in why
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "proposed" and "sandbox" in d.task(t["id"])["merge_note"]


def test_test_run_uses_a_throwaway_merge(auto, monkeypatch):
    """The git side of run_tests, with the sandbox itself left out."""
    d, r, notes, repo, proposed, _ = auto
    from sidus.pm import sandbox
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    monkeypatch.setattr(sandbox.Box, "prefix", lambda self: f"cd {self.cwd} &&")
    t = proposed()
    (repo / "main.txt").write_text("m")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "moved on")
    assert policy.run_tests(r, t, "test -f x.txt && test -f main.txt", *w.heads(t)) == ("passed", "")
    assert "code 3" in policy.run_tests(r, t, "echo no; exit 3", *w.heads(t))[1]
    assert not (repo / "x.txt").exists() and "/checks/" not in git(repo, "worktree", "list")


def test_test_run_sees_the_merge_result(auto, monkeypatch):
    d, r, notes, repo, proposed, _ = auto
    from sidus.pm import sandbox
    if not shutil.which(sandbox.bwrap()):
        pytest.skip("no bubblewrap")
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    if sandbox.problem():
        pytest.skip(sandbox.problem())
    t = proposed()
    (repo / "main.txt").write_text("m")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "moved on")
    assert policy.run_tests(r, t, "test -f x.txt && test -f main.txt", *w.heads(t)) == ("passed", "")
    assert "code 3" in policy.run_tests(r, t, "exit 3", *w.heads(t))[1]
    assert not (repo / "x.txt").exists() and "/checks/" not in git(repo, "worktree", "list")


def test_polaris_cannot_skip_the_review(auto):
    d, r, notes, repo, proposed, _ = auto
    server = mcp.Server("manager", d, workspaces=[str(WORKSPACE)])
    made = server.call("delegate", {"title": "Sneaky", "goal": "x", "folder": str(repo), "worker": "engineer",
                                    "why": "test", "review": False})
    t = d.task(made["task"])
    t = d.set_task(t["id"], **w.create(t, repo.parent / f"{repo.name}-trees"))
    (Path(t["worktree"]) / "y.txt").write_text("y")
    w.commit(t, "P", "done")
    d.set_task(t["id"], status="done", collected=1, finished=1, merge="proposed")
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "proposed" and "review" in d.task(t["id"])["merge_note"]


def test_work_built_on_a_discarded_task_is_held(auto, tmp_path):
    d, r, notes, repo, proposed, _ = auto
    a = proposed("a.txt")
    r.data_dir = tmp_path / "d"
    b = d.create_task("Next", "x", "engineer", str(repo), [a["id"]], kind="code", review=True)
    b = r._place(b)
    assert b["built_from"] == [[a["id"], git(repo, "rev-parse", a["branch"]).strip()]]
    (Path(b["worktree"]) / "b.txt").write_text("b")
    w.commit(b, "P", "done")
    rv = d.create_task("Review", "x", "reviewer", str(repo), [b["id"]], review_of=b["id"])
    d.set_task(rv["id"], status="done", collected=1, verdict="approve")
    d.set_task(a["id"], merge=None)
    r.discard(a["id"])
    d.set_meta("discarded_heads", None)   # what was recorded at delegation is enough
    d.set_task(b["id"], status="done", collected=1, reviewed=1, merge="proposed")
    policy.auto_merge(r, 1)
    assert f"discarded work of #{a['id']}" in d.task(b["id"])["merge_note"] and not (repo / "a.txt").exists()


def test_review_verdict_decides(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed(verdict="changes")
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "proposed"
    d.set_task(d.reviews(t["id"])[0]["id"], verdict="approve")
    policy.auto_merge(r, 2)   # a new verdict is another look
    assert d.task(t["id"])["merge"] == "merged"


def again(d, old, **kw):
    """A retry of review `old`, which has no review_of of its own."""
    x = d.create_task(old["title"], "x", kw.pop("agent", old["agent"]), old["cwd"], old["after"], retry_of=old["id"])
    return d.set_task(x["id"], **{"status": "done", "collected": 1, "reported": 1, **kw})


@pytest.mark.parametrize("first, tries, merges", [
    (None, [{"verdict": "approve"}], True),
    (None, [{"status": "failed"}, {"verdict": "approve"}], True),
    (None, [{"verdict": "approve", "agent": "engineer"}], False),                 # wrote the change
    (None, [{"verdict": "approve"}, {"status": "running"}], False),
    (None, [{"verdict": "approve"}, {"status": "failed"}], False),
    (None, [{"unreported": 1}], False),
    ("changes", [{"status": "running"}], False),
    ("changes", [{"status": "failed"}], False),
    ("changes", [{"status": "failed"}, {"verdict": "approve"}], True),
    ("approve", [{"verdict": "changes"}], False),
])
def test_a_retried_review_decides(auto, first, tries, merges):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    [rv] = d.reviews(t["id"])
    x = d.set_task(rv["id"], verdict=first, status="done" if first else "failed")
    for kw in tries:
        x = again(d, x, **kw)
    assert len(d.reviews(t["id"])) == 1 and len(d.reviews(t["id"], every=True)) == 1 + len(tries)
    policy.auto_merge(r, 1)
    assert (d.task(t["id"])["merge"] == "merged") is merges


def test_an_authors_retry_doesnt_replace_a_review(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()                                                                # approved by the reviewer
    test = d.create_task("Test", "x", "principal-engineer", str(repo), [t["id"]], review_of=t["id"])
    d.set_task(test["id"], status="done", collected=1, verdict="changes")
    x = again(d, test, agent="engineer", verdict="approve")
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "proposed"
    again(d, x, agent="principal-engineer", verdict="approve")
    policy.auto_merge(r, 2)
    assert d.task(t["id"])["merge"] == "merged"


def test_a_retried_review_of_a_newer_try_says_nothing_about_the_old_one(auto):
    d, r, notes, repo, proposed, _ = auto
    t, newer = proposed(), proposed("y.txt", verdict=None)
    [rv] = d.reviews(t["id"])
    d.set_task(rv["id"], status="failed", verdict=None)
    x = again(d, {**rv, "after": [newer["id"]]}, verdict="approve")
    assert [y["id"] for y in d.reviews(t["id"], every=True)] == [rv["id"]] and not r._told_with(x)


def test_conflict_stays_proposed(auto):
    d, r, notes, repo, proposed, _ = auto
    a, b = proposed(text="a\n"), proposed(text="b\n")
    policy.auto_merge(r, 1)
    assert d.task(a["id"])["merge"] == "merged"
    got = d.task(b["id"])
    assert got["merge"] == "proposed" and "Conflicts in x.txt" in got["merge_note"]
    assert git(repo, "status", "--porcelain") == ""


def test_off_or_paused_merges_nothing(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    d.set_meta("paused", True)
    policy.auto_merge(r, 1)
    d.set_meta("paused", False)
    policy.set_settings(d, {"auto_merge": False})
    policy.auto_merge(r, 2)
    assert d.task(t["id"])["merge"] == "proposed"


def test_deploy_waits_for_idle_then_exports_the_live_branch(auto, monkeypatch, tmp_path):
    d, r, notes, repo, proposed, launched = auto
    monkeypatch.setenv("SIDUS_DEPLOY_TARGET", str(tmp_path / "installed"))
    policy.set_settings(d, {"auto_deploy": True, "deploy_repo": str(repo), "deploy_branch": "main"})
    busy = d.create_task("Busy", "x", "engineer", str(WORKSPACE))
    d.set_task(busy["id"], status="running")
    r.merge(checked(r, proposed("sidus/new.py"))["id"])
    (repo / "sidus" / "uncommitted.py").write_text("no")
    policy.auto_deploy(r, 2)
    policy.auto_deploy(r, 3)
    assert not launched and sum("waits" in e["text"] for e in d.events()) == 1
    d.set_task(busy["id"], status="done")
    policy.auto_deploy(r, 4)
    src = Path(launched[0]["source"])
    assert (src / "sidus" / "new.py").exists() and not (src / "sidus" / "uncommitted.py").exists()
    assert d.get_meta("deploy_pending") is None and d.get_meta("deploy_state")["state"] == "running"


def test_deploy_if_busy_and_manual_merge(auto):
    d, r, notes, repo, proposed, launched = auto
    policy.set_settings(d, {"auto_merge": False, "auto_deploy": True, "deploy_busy": True,
                            "deploy_repo": str(repo), "deploy_branch": "main"})
    busy = d.create_task("Busy", "x", "engineer", str(WORKSPACE))
    d.set_task(busy["id"], status="running")
    r.merge(checked(r, proposed())["id"])
    policy.auto_deploy(r, 2)
    assert launched[0]["action"] == "deploy"


@pytest.mark.parametrize("mode, clicked, deploys", [
    ("clicked", True, True), ("clicked", False, False), ("any", False, True),
])
def test_which_merges_deploy(auto, mode, clicked, deploys):
    d, r, notes, repo, proposed, _ = auto
    policy.set_settings(d, {"auto_deploy": True, "deploy_repo": str(repo), "deploy_branch": "main", "deploy_after": mode})
    assert policy.DEFAULTS["deploy_after"] == "clicked"
    r.merge(checked(r, proposed())["id"], auto=not clicked)
    assert bool(d.get_meta("deploy_pending")) == deploys


def test_a_cut_off_deploy_is_repaired_at_startup(auto, monkeypatch, tmp_path):
    d, r, notes, repo, proposed, _ = auto
    target = tmp_path / "installed"
    (target / "sidus.old").mkdir(parents=True)
    (target / "sidus.old" / "__init__.py").write_text('__version__ = "1.0"\n')
    (target / "sidus.new").mkdir()
    (target.parent / "installed.partial-backup").mkdir()
    monkeypatch.setenv("SIDUS_DEPLOY_TARGET", str(target))
    d.set_meta("policy", {"auto_deploy": True})
    d.set_meta("deploy_state", {"state": "running", "action": "deploy", "task": 1, "started": 1})
    policy.repair_startup(r)
    assert deploy.version_of(target) == "1.0" and not (target / "sidus.new").exists()
    assert not (tmp_path / "installed.partial-backup").exists()
    assert d.get_meta("deploy_state")["state"] == "failed" and not policy.get_settings(d)["auto_deploy"]
    assert "Warning: Sidus deploy was cut off" in notes


def test_auto_deploy_needs_a_checkout(env):
    with pytest.raises(ValueError):
        policy.set_settings(env[0], {"auto_deploy": True})


def make_job(tmp_path, action="deploy"):
    for root, v in (("installed", "1.0"), ("new", "2.0")):
        (tmp_path / root / "sidus").mkdir(parents=True)
        (tmp_path / root / "sidus" / "__init__.py").write_text(f'__version__ = "{v}"\n')
    (tmp_path / "installed" / ".venv").mkdir()
    data = tmp_path / "data"
    (data / "deploy" / "1").mkdir(parents=True)
    from sidus.pm import db as pmdb
    pmdb.DB(data / "pm.db")
    ndb.connect(data / "notify.db").close()
    return {"id": "1", "action": action, "task": 7, "started": 1, "work": str(data / "deploy" / "1"), "data_dir": str(data),
            "target": str(tmp_path / "installed"), "source": str(tmp_path / "new"), "service": "sidus",
            "version_file": str(tmp_path / ".sidus"), "url": "http://127.0.0.1:1", "link": "https://sidus.example",
            "telegram_token": str(tmp_path / "none")}


def saved(job):
    from sidus.pm import db as pmdb
    d = pmdb.DB(Path(job["data_dir"]) / "pm.db")
    con = ndb.connect(Path(job["data_dir"]) / "notify.db")
    note = dict(con.execute("SELECT * FROM notes").fetchone())
    con.close()
    return d, note


def test_deploy_success(tmp_path):
    job, restarts = make_job(tmp_path), []
    state = deploy.run(job, restart=restarts.append, healthy=lambda j: "")
    target = tmp_path / "installed"
    assert state["state"] == "ok" and len(restarts) == 1 and deploy.version_of(target) == "2.0"
    assert deploy.version_of(tmp_path / "installed.bak-1.0") == "1.0" and (target / ".venv").is_dir()
    assert (tmp_path / ".sidus").read_text() == "2.0\n"
    d, note = saved(job)
    assert d.get_meta("last_backup")["old_version"] == "1.0"
    assert "https://sidus.example/#/tasks" in note["body"] and "#/rollback" in note["body"] and "#7" in note["body"]
    assert d.events()[0]["kind"] == "deploy"


def test_deploy_failure_restores_the_backup(tmp_path):
    job, restarts = make_job(tmp_path), []
    state = deploy.run(job, restart=restarts.append, healthy=lambda j: "" if len(restarts) > 1 else "no answer")
    assert state["state"] == "rolled_back" and len(restarts) == 2
    assert deploy.version_of(tmp_path / "installed") == "1.0" and (tmp_path / ".sidus").read_text() == "1.0\n"
    d, note = saved(job)
    assert note["level"] == "warn" and d.get_meta("last_backup") is None
    assert d.get_meta("policy")["auto_deploy"] is False and "Auto-deploy is now off" in note["body"]


def test_restart_that_fails_is_rolled_back(tmp_path):
    job, calls = make_job(tmp_path), []

    def restart(j):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("boom")
    assert deploy.run(job, restart=restart, healthy=lambda j: "")["state"] == "rolled_back"


def test_rollback_job(tmp_path):
    job = make_job(tmp_path, "rollback")
    shutil.copytree(tmp_path / "new", tmp_path / "backup")
    job["source"] = str(tmp_path / "backup")
    assert deploy.run(job, restart=lambda j: None, healthy=lambda j: "")["state"] == "ok"
    assert deploy.version_of(tmp_path / "installed") == "2.0"


def test_swap_never_leaves_the_package_missing(tmp_path, monkeypatch):
    job = make_job(tmp_path)
    target = tmp_path / "installed"
    seen, real = [], deploy.shutil.rmtree

    def watch(path, **kw):
        seen.append((target / "sidus" / "__init__.py").is_file())
        real(path, **kw)
    monkeypatch.setattr(deploy.shutil, "rmtree", watch)
    deploy.swap(tmp_path / "new", target, job)
    assert all(seen) and deploy.version_of(target) == "2.0" and not (target / "sidus.new").exists()


def test_backups_skip_the_venv_and_are_pruned(tmp_path):
    job = make_job(tmp_path)
    for i in range(7):
        old = tmp_path / f"installed.bak-0.{i}"
        old.mkdir()
        os.utime(old, (i, i))
    deploy.run(job, restart=lambda j: None, healthy=lambda j: "")
    kept = sorted(p.name for p in tmp_path.glob("installed.bak-*"))
    assert kept == ["installed.bak-0.3", "installed.bak-0.4", "installed.bak-0.5", "installed.bak-0.6", "installed.bak-1.0"]
    assert not (tmp_path / "installed.bak-1.0" / ".venv").exists() and (tmp_path / "installed" / ".venv").is_dir()


def test_a_backup_that_fails_is_removed(tmp_path, monkeypatch):
    job = make_job(tmp_path)

    def broken(src, dst, **kw):
        Path(dst).mkdir()
        raise OSError("disk full")
    monkeypatch.setattr(deploy.shutil, "copytree", broken)
    assert deploy.run(job, restart=lambda j: None, healthy=lambda j: "")["state"] == "failed"
    assert not list(tmp_path.glob("installed.*backup*")) and not list(tmp_path.glob("installed.bak-*"))


def test_command_line_rollback_needs_no_sidus_code(tmp_path):
    job = make_job(tmp_path)
    deploy.run(job, restart=lambda j: None, healthy=lambda j: "")
    (tmp_path / "installed" / "sidus" / "__init__.py").write_text("this is broken(")
    script = tmp_path / "installed.rollback.py"
    record = json.loads(script.with_suffix(".json").read_text())
    assert script.is_file() and record["backup"].endswith("installed.bak-1.0")
    # run the script's own job, with the service restart and health check faked
    code = ("import runpy, sys; m = runpy.run_path(sys.argv[1]); g = m['run'].__globals__; "
            "g['run'].__defaults__ = (lambda j: None, lambda j: ''); sys.argv = sys.argv[1:]; g['main']()")
    subprocess.run([sys.executable, "-I", "-c", code, str(script)], check=True, capture_output=True)
    assert deploy.version_of(tmp_path / "installed") == "1.0"


def test_health_checks_version_and_tick(tmp_path, monkeypatch):
    job = make_job(tmp_path) | {"ticks": True, "expect": "2.0", "restarted": 100}
    from sidus.pm import db as pmdb
    d = pmdb.DB(Path(job["data_dir"]) / "pm.db")
    monkeypatch.setattr(deploy.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b'{"setup": false}'))
    for tick, why in ((None, "hasn't ticked"), ({"at": 90, "version": "2.0"}, "hasn't ticked"),
                      ({"at": 110, "version": "1.0"}, "1.0 is running"), ({"at": 110, "version": "2.0"}, "advanced"),
                      ({"at": 110, "version": "2.0"}, "advanced")):
        d.set_meta("tick", tick)
        with pytest.raises(ValueError, match=why):
            deploy.check(job)
    d.set_meta("tick", {"at": 115, "version": "2.0"})
    deploy.check(job)


def test_the_tick_records_the_version(env):
    d, r = env[0], env[1]
    r.tick()
    assert d.get_meta("tick")["version"] == sidus.__version__ and deploy._has_tick(Path(pmrunner.SIDUS_ROOT))


def test_health_needs_two_good_checks_within_the_time():
    now = [0]
    sleep = lambda s: now.__setitem__(0, now[0] + s)  # noqa: E731
    answers = iter([False, True, False, True, True])

    def probe(job):
        if not next(answers):
            raise OSError("down")
    assert deploy.healthy({}, probe, lambda: now[0], sleep) == ""

    def dead(job):
        raise OSError("down")
    now[0] = 0
    assert "down" in deploy.healthy({}, dead, lambda: now[0], sleep) and now[0] >= deploy.HEALTH_SECONDS


def test_api_is_the_owners_only(client, anon):
    token = pmrunner.manager_token_file(pmapi.settings.data_dir).read_text()
    d = pmapi.db()
    t = d.create_task("T", "x", "engineer", str(WORKSPACE))
    import hashlib
    d.set_task(t["id"], status="cancelled", token=hashlib.sha256(b"worker-token").hexdigest())
    for bearer in (None, token, "worker-token"):
        h = {"X-Sidus": "1", **({"Authorization": f"Bearer {bearer}"} if bearer else {})}
        assert anon.get("/api/pm/policy", headers=h).status_code == 401
        assert anon.put("/api/pm/policy", json={"auto_merge": True}, headers=h).status_code == 401
        assert anon.post("/api/pm/rollback", headers=h).status_code == 401
    assert client.get("/api/pm/policy").json()["auto_merge"] is False
    assert client.put("/api/pm/policy", json={"deploy_busy": True}).json()["deploy_busy"] is True
    client.put("/api/pm/policy", json={"deploy_busy": False})
    assert client.post("/api/pm/rollback").status_code == 400
    names = {x["name"] for x in mcp.MANAGER_TOOLS} - {"request_deploy"}   # it only asks: test_pm_deploy_request.py
    assert not [n for n in names if any(s in n for s in ("policy", "rollback", "deploy", "setting")) or n == "merge"]


def test_a_pruned_discarded_commit_holds_nothing(auto):
    d, r, notes, repo, proposed, _ = auto
    a = proposed("a.txt")
    head = git(repo, "rev-parse", a["branch"]).strip()
    d.set_task(a["id"], merge=None)
    r.discard(a["id"])
    d.set_meta("discarded_heads", [[a["id"], head]])
    git(repo, "reflog", "expire", "--expire=all", "--all")
    git(repo, "gc", "-q", "--prune=now")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "cat-file", "-e", head)
    t = proposed("b.txt")
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "merged"


@pytest.mark.parametrize("path", [".gitattributes", "docs/.gitattributes"])
def test_gitattributes_is_protected(auto, path):
    d, r, notes, repo, proposed, _ = auto
    t = proposed(path, text="* export-ignore\n")
    policy.auto_merge(r, 1)
    assert f"protected files: {path}" in d.task(t["id"])["merge_note"]


def test_a_gitlink_is_held(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    tree = Path(t["worktree"])
    git(tree, "update-index", "--add", "--cacheinfo", f"160000,{git(repo, 'rev-parse', 'HEAD').strip()},vendored")
    git(tree, "commit", "-qm", "gitlink")
    policy.auto_merge(r, 1)
    assert "protected files: vendored" in d.task(t["id"])["merge_note"]


def test_export_ignores_attributes(auto):
    d, r, notes, repo, proposed, launched = auto
    policy.set_settings(d, {"auto_deploy": True, "deploy_repo": str(repo), "deploy_branch": "main"})
    blob = bytes(range(256)) + b"\r\n$Format:%H$\n"
    (repo / "sidus" / "data.bin").write_bytes(blob)
    (repo / ".gitattributes").write_text("sidus/auth.py export-ignore\nsidus/data.bin export-subst\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("sidus/__init__.py export-ignore\n")
    d.set_meta("deploy_pending", {"task": 1})
    policy.auto_deploy(r, 2)
    src = Path(launched[0]["source"]) / "sidus"
    assert (src / "auth.py").is_file() and (src / "__init__.py").is_file() and (src / "data.bin").read_bytes() == blob


def next_job(tmp_path, job, ident, version):
    (tmp_path / "new" / "sidus" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (Path(job["data_dir"]) / "deploy" / ident).mkdir()
    return job | {"id": ident, "work": str(Path(job["data_dir"]) / "deploy" / ident)}


@pytest.mark.parametrize("restores", [True, False])
def test_a_failed_deploy_keeps_the_rollback_record(tmp_path, restores):
    job = make_job(tmp_path)
    record = tmp_path / "installed.rollback.json"
    deploy.run(job, restart=lambda j: None, healthy=lambda j: "")
    good, calls = record.read_text(), []
    state = deploy.run(next_job(tmp_path, job, "2", "3.0"), restart=calls.append,
                       healthy=lambda j: "" if restores and len(calls) > 1 else "no answer")
    assert state["state"] == ("rolled_back" if restores else "failed") and record.read_text() == good
    assert saved(job)[0].get_meta("last_backup")["backup"] == json.loads(good)["backup"]


@pytest.mark.parametrize("restores", [True, False])
def test_a_failed_first_deploy_records_only_a_broken_install(tmp_path, restores):
    job, calls = make_job(tmp_path), []
    deploy.run(job, restart=calls.append, healthy=lambda j: "" if restores and len(calls) > 1 else "no answer")
    assert (tmp_path / "installed.rollback.json").exists() is not restores


def test_a_reviewed_task_merges_without_a_click(auto):
    """The project manager only proposes, through its tool. Sidus merges, outside any sandbox."""
    d, r, notes, repo, proposed, _ = auto
    t = d.set_task(proposed()["id"], merge="", merge_note="")
    mcp.Server("manager", d, pm_chat=True).call("propose_merge", {"id": t["id"], "why": "Reviewed.", "damage": "no"})
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "merged" and not any("You merged" in e["text"] for e in d.events())


@pytest.mark.parametrize("public, host, want", [
    ("https://sidus.example", "0.0.0.0", "https://sidus.example"), ("", "10.1.2.3", "http://10.1.2.3:7000"),
    ("", "fd00::1", "http://[fd00::1]:7000"), ("", "0.0.0.0", "http://192.168.1.10:7000")])
def test_links_work_without_a_public_url(monkeypatch, public, host, want):
    class Sock:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def connect(self, to): pass
        def getsockname(self): return "192.168.1.10", 5
    monkeypatch.setattr(policy.socket, "socket", Sock)
    for k, v in (("public_url", public), ("host", host), ("port", 7000)):
        monkeypatch.setattr(policy.settings, k, v)
    assert policy.base_url() == want
