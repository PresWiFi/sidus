"""Sidus's own run of the owner's test command on a finished code task."""
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import WORKSPACE
from sidus.config import settings
from sidus.pm import api as pmapi, mcp, policy, runner as pmrunner, sandbox, waiting, worktrees
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git


@pytest.fixture
def check(env, tmp_path):
    d, r, fake, pct, notes = env
    r.spawn = lambda job: job()
    repo = WORKSPACE / f"checks-{tmp_path.name}"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-qm", "init", "--allow-empty")

    def finished(worker_passed=True):
        t = d.create_task("Change", "x", "engineer", str(repo), kind="code")
        d.set_task(t["id"], approved=1)
        t = r._place(t)
        (Path(t["worktree"]) / "x.txt").write_text("x")
        d.set_task(t["id"], status="running", started=1)
        mcp.Server("worker", d, t["id"]).call("finish", {"summary": "ok", "tests": [{"command": "mine", "passed": worker_passed}]})
        d.set_task(t["id"], finished=1)
        r._collect({}, 1000)
        r.check()
        return d.task(t["id"])
    return d, r, repo, finished


@pytest.fixture
def boxed(monkeypatch):
    """The real bubblewrap sandbox."""
    if not shutil.which(sandbox.bwrap()):
        pytest.skip("no bubblewrap")
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    if why := sandbox.problem():
        pytest.skip(why)


def fake_box(monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    monkeypatch.setattr(sandbox.Box, "prefix", lambda self: f"cd {self.cwd} &&")


@pytest.mark.parametrize("command, state, says", [
    ("test -f x.txt && echo fine", "passed", "passed"),
    ("echo broken; exit 3", "failed", "failed"),
    ("sleep 30", "timeout", "timed out"),
    ("", "not_checked", "not checked"),
])
def test_results_are_recorded_and_shown(check, monkeypatch, command, state, says):
    d, r, repo, finished = check
    fake_box(monkeypatch)
    monkeypatch.setattr(policy, "TEST_TIMEOUT", 1)
    policy.set_settings(d, {"test_cmds": {str(repo): command}})
    t = finished()
    assert t["sidus_check"]["state"] == state and t["tests"][0]["passed"]   # the worker's report stays as it was
    assert f"Sidus's own test run: {says}." in pmrunner.report_text(t, d.agent("engineer"), d)
    shown = mcp.view(t, d)
    assert shown["sidus_tests"]["result"] == state.replace("_", " ") and shown["tests"][0]["command"] == "mine"
    assert pmapi._shown(t)["sidus_check"] == t["sidus_check"]   # what the task page gets
    if state == "failed":
        assert "code 3: broken" in t["sidus_check"]["details"]
    assert "/data/checks/" not in git(repo, "worktree", "list")


def test_never_without_the_sandbox(check, tmp_path):
    d, r, repo, finished = check
    marker = tmp_path / "ran"
    policy.set_settings(d, {"test_cmd": f"touch {marker}"})
    t = finished()
    assert t["sidus_check"]["state"] == "not_checked" and "sandbox" in t["sidus_check"]["details"] and not marker.exists()


def test_the_report_waits_and_output_cannot_type(check, monkeypatch):
    d, r, repo, finished = check
    jobs = []
    r.spawn = jobs.append
    r.run_tests = lambda *a: ("failed", "bad\x1b[201~\rrm")
    policy.set_settings(d, {"test_cmds": {str(repo): "t"}})
    t = finished()
    live, sent = {pmrunner.PM_SESSION: {"claude": {"status": "idle"}}}, []
    r.send_text = lambda name, text: sent.append(text)
    assert not r._report(live) and not sent
    assert mcp.view(t, d)["sidus_tests"]["result"] == "running" and not mcp.view(t, d)["ended"]
    jobs[0]()
    assert r._report(live) and "Sidus's own test run: failed." in sent[0] and "rm" not in sent[0].split("run:")[1][:12]
    assert "\x1b" not in d.task(t["id"])["sidus_check"]["details"] and r.testing is None


@pytest.fixture
def secrets(check, tmp_path, monkeypatch):
    """Logins, keys and tokens where Sidus keeps them, with an owner's extra mount that would bring them all in."""
    d, r, repo, finished = check
    home = tmp_path / "home"
    files = [home / ".ssh" / "id_ed25519", home / ".config" / "gh" / "hosts.yml",
             settings.claude_dir / ".credentials.json", settings.codex_home / "auth.json",
             r.data_dir / "manager-token",
             pmrunner.worker_home(r.data_dir, "engineer") / ".claude" / ".credentials.json"]
    made = []
    for f in files:
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("SECRET")
            made.append(f)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SIDUS_SANDBOX_READ", ":".join(map(str, (tmp_path, settings.claude_dir.parent))))
    for name in ("SIDUS_TOKEN", "SIDUS_PASSWORD", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "SSH_AUTH_SOCK"):
        monkeypatch.setenv(name, "SECRET")
    yield files
    for f in made:
        f.unlink()


def test_the_run_reads_no_logins_keys_or_tokens(check, boxed, secrets):
    d, r, repo, finished = check
    paths = " ".join(f"'{f}'" for f in secrets)
    command = f'for f in {paths}; do if cat "$f"; then exit 4; fi; done; if env | grep SECRET; then exit 5; fi'
    policy.set_settings(d, {"test_cmds": {str(repo): command}})
    t = finished()
    assert t["sidus_check"]["state"] == "passed", t["sidus_check"]


def test_the_sandbox_it_asks_for_leaves_secrets_out(check, secrets, tmp_path, monkeypatch):
    """The same without user namespaces: a stand-in for bwrap records what it is started with."""
    d, r, repo, finished = check
    fake, seen = tmp_path / "bwrap", tmp_path / "seen"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}.args\n/usr/bin/env > {seen}.env\n')
    fake.chmod(0o755)
    monkeypatch.setenv("SIDUS_BWRAP", str(fake))
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    policy.set_settings(d, {"test_cmds": {str(repo): "true"}})
    assert finished()["sidus_check"]["state"] == "passed"
    assert "SECRET" not in Path(f"{seen}.env").read_text()
    args = Path(f"{seen}.args").read_text().splitlines()
    mounts = []   # (inside, outside or None for an empty tmpfs), in order: later ones win
    for i, a in enumerate(args):
        if a in ("--bind", "--ro-bind", "--ro-bind-try"):
            mounts.append((Path(args[i + 2]), Path(args[i + 1])))
        elif a == "--tmpfs":
            mounts.append((Path(args[i + 1]), None))
    for f in secrets:
        src = None
        for inside, outside in mounts:
            if f.is_relative_to(inside):
                src = outside and outside / f.relative_to(inside)
        assert src is None or not src.exists(), f"{f} is visible"


def test_only_the_owner_sets_the_command(check, anon, client, monkeypatch):
    d, r, repo, finished = check
    monkeypatch.setattr(pmapi, "db", lambda: d)
    body = {"test_cmds": {str(repo): "true"}}
    assert anon.put("/api/pm/policy", json=body, headers={"X-Sidus": "1"}).status_code == 401
    r.data_dir.mkdir(parents=True, exist_ok=True)
    token = pmrunner.manager_token_file(r.data_dir).read_text()
    assert anon.put("/api/pm/policy", json=body, headers={"Authorization": f"Bearer {token}"}).status_code in (401, 403)
    for tool in [*mcp.MANAGER_TOOLS, *mcp.WORKER_TOOLS]:
        assert not {"test_cmd", "test_cmds", "sidus_check"} & set(tool["inputSchema"].get("properties", {}))
    assert policy.get_settings(d)["test_cmds"] == {}
    assert client.put("/api/pm/policy", json={"test_cmds": {str(repo) + "/": " true "}}).status_code == 200
    assert policy.command_for(policy.get_settings(d), str(repo)) == "true"
    assert client.put("/api/pm/policy", json={"test_cmds": {"/nowhere": "true"}}).status_code == 400


def test_no_run_starts_while_paused(check, monkeypatch):
    d, r, repo, finished = check
    fake_box(monkeypatch)
    policy.set_settings(d, {"test_cmds": {str(repo): "true"}})
    d.set_meta("paused", True)
    t = finished()
    assert t["sidus_check"]["state"] == "pending" and r.testing is None
    d.set_meta("paused", False)
    r.check()
    assert d.task(t["id"])["sidus_check"]["state"] == "passed"


def test_stop_ends_a_running_check(check, monkeypatch, tmp_path):
    d, r, repo, finished = check
    fake_box(monkeypatch)
    started, survived = tmp_path / "started", tmp_path / "survived"
    policy.set_settings(d, {"test_cmds": {str(repo): f"touch {started}; sleep 3; touch {survived}"}})
    threads = []
    r.spawn = lambda job: threads.append(threading.Thread(target=job)) or threads[-1].start()
    t = finished()
    deadline = time.monotonic() + 10
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert started.exists()
    r.stop_all()
    threads[0].join(2)
    assert not threads[0].is_alive() and r.testing is None
    assert d.task(t["id"])["sidus_check"]["state"] == "pending"   # runs again after resume
    time.sleep(3)
    assert not survived.exists()


def test_the_log_is_capped(check, monkeypatch):
    d, r, repo, finished = check
    fake_box(monkeypatch)
    monkeypatch.setattr(policy, "LOG_CAP", 1000)
    sizes, rmtree = [], shutil.rmtree

    def measure(path, **kw):
        if (log := Path(path) / "log").exists():
            sizes.append(log.stat().st_size)
        rmtree(path, **kw)
    monkeypatch.setattr(policy.shutil, "rmtree", measure)
    policy.set_settings(d, {"test_cmds": {str(repo): "head -c 5000000 /dev/zero | tr '\\0' a; echo END >&2; exit 3"}})
    check_ = finished()["sidus_check"]
    assert check_["state"] == "failed" and "code 3" in check_["details"] and check_["details"].endswith("END")
    assert sizes == [1000]


def test_a_missing_repository_does_not_block_saving(check, tmp_path):
    d, r, repo, finished = check
    gone = WORKSPACE / f"gone-{tmp_path.name}"
    gone.mkdir()
    git(gone, "init", "-q")
    (gone / "sidus").mkdir()
    (gone / "sidus" / "__init__.py").write_text("")
    policy.set_settings(d, {"auto_merge": True, "test_cmds": {str(gone): "true"}, "auto_deploy": True,
                            "deploy_repo": str(gone), "deploy_branch": "main"})
    saved = policy.get_settings(d)
    shutil.rmtree(gone)
    form = {k: saved[k] for k in ("test_cmds", "auto_deploy", "deploy_repo", "deploy_branch")}   # the page sends all
    new = policy.set_settings(d, form | {"auto_merge": False, "test_cmds": saved["test_cmds"] | {str(repo): "t"}})
    assert not new["auto_merge"] and len(new["test_cmds"]) == 2
    for changes in ({"test_cmds": {str(gone): "other"}}, {"deploy_branch": "other"}):
        with pytest.raises(ValueError):
            policy.set_settings(d, changes)


# ---------- the merge result, and when it stops counting ----------

@pytest.fixture
def proposal(check, monkeypatch):
    """A proposed merge whose result is in. The command fails once x.txt (the task's) and y.txt are together."""
    d, r, repo, finished = check
    fake_box(monkeypatch)
    policy.set_settings(d, {"test_cmds": {str(repo): "! { test -f x.txt && test -f y.txt; }"}})
    t = d.set_task(finished()["id"], merge="proposed", merge_note="Why.", reported=1)

    def move(name, on=repo):
        (Path(on) / name).write_text(name)
        git(on, "add", ".")
        git(on, "commit", "-qm", name)
        return git(on, "rev-parse", "HEAD").strip()
    return SimpleNamespace(d=d, r=r, repo=repo, id=t["id"], tree=t["worktree"], move=move, now=lambda: d.task(t["id"]))


def test_passes_alone_but_breaks_once_merged(proposal):
    p = proposal
    first = p.now()["sidus_check"]
    assert first["state"] == "passed" and (first["commit"], first["base"]) == worktrees.heads(p.now())
    base = p.move("y.txt")
    p.r.check()   # nothing merges by itself here, and it is tested again all the same
    got = p.now()["sidus_check"]
    assert got["state"] == "failed" and got["base"] == base and got["commit"] == first["commit"]
    assert "Sidus's test of the merge result failed." in waiting.items(p.r)[f"merge:{p.id}"]["body"]


def test_a_held_proposal_is_tested_too(proposal):
    p = proposal
    policy.set_settings(p.d, {"auto_merge": True})
    policy.auto_merge(p.r, p.id)
    assert "no review" in p.now()["merge_note"]
    p.move("y.txt")
    p.r.check()
    policy.auto_merge(p.r, 2)
    assert p.now()["sidus_check"]["state"] == "failed" and "no review" in p.now()["merge_note"]


def test_a_conflict_shows_as_failed(proposal):
    p = proposal
    (p.repo / "x.txt").write_text("other")
    p.move("z.txt")
    p.r.check()
    assert p.now()["sidus_check"]["state"] == "failed" and "Conflicts in x.txt" in p.now()["sidus_check"]["details"]
    assert "/checks/" not in git(p.repo, "worktree", "list")


@pytest.mark.parametrize("which, says", [("base", "main has moved"), ("branch", "branch has changed")])
@pytest.mark.parametrize("merge", ["proposed", None])
def test_a_move_voids_the_result_and_merge_refuses(proposal, client, monkeypatch, which, says, merge):
    p = proposal
    p.d.set_task(p.id, merge=merge)
    p.move("z.txt", p.repo if which == "base" else p.tree)
    monkeypatch.setattr(pmapi, "_db", p.d), monkeypatch.setattr(pmapi, "_runner", p.r)
    shown = next(t for t in client.get("/api/pm/tasks").json()["tasks"] if t["id"] == p.id)
    assert shown["sidus_check"]["void"] and mcp.view(p.now(), p.d)["sidus_tests"]["void"]
    head = git(p.repo, "rev-parse", "HEAD")
    got = client.post(f"/api/pm/tasks/{p.id}/merge")
    assert got.status_code == 400 and says in got.text and git(p.repo, "rev-parse", "HEAD") == head
    assert p.now()["sidus_check"] == {"state": "pending"} and p.now()["merge_note"] == "Why."
    with pytest.raises(policy.Untested, match="still testing"):
        p.r.merge(p.id)
    if merge:
        assert waiting.items(p.r)[f"merge:{p.id}"] is None   # nothing to click yet
    p.r.check()
    assert p.now()["sidus_check"]["state"] == "passed" and p.r.merge(p.id)["merge"] == "merged"


def test_a_void_result_with_no_test_command_is_mergeable(proposal, client, monkeypatch):
    p = proposal
    p.move("z.txt", p.repo)
    monkeypatch.setattr(pmapi, "_db", p.d), monkeypatch.setattr(pmapi, "_runner", p.r)
    policy.set_settings(p.d, {"test_cmd": "", "test_cmds": {}})

    shown = next(t for t in client.get("/api/pm/tasks").json()["tasks"] if t["id"] == p.id)
    assert shown["sidus_check"]["void"]
    assert shown["merge_refusal"] == ""
    assert client.post(f"/api/pm/tasks/{p.id}/merge").json()["merge"] == "merged"


def test_a_move_during_the_run_voids_it(proposal):
    p, jobs = proposal, []
    p.r.spawn = jobs.append
    p.move("a.txt")
    p.r.check()
    real = p.r.run_tests

    def run(*args):
        p.move("y.txt")
        return real(*args)
    p.r.run_tests = run
    jobs.pop()()
    assert p.now()["sidus_check"]["state"] == "passed"   # for the commits it started with
    with pytest.raises(policy.Untested, match="main has moved"):
        p.r.merge(p.id)


def test_merge_all_does_not_use_results_from_before_the_first_merge(proposal):
    p = proposal
    other = p.d.create_task("Other", "x", "engineer", str(p.repo), kind="code")
    other = p.r._place(other)
    (Path(other["worktree"]) / "y.txt").write_text("y")
    p.d.set_task(other["id"], status="done", result="ok", started=1, finished=1)
    p.r._collect({}, 1000)
    p.d.set_task(other["id"], merge="proposed")
    p.r.check()
    assert p.d.task(other["id"])["sidus_check"]["state"] == "passed"
    assert [x["status"] for x in p.r.merge_all([p.id, other["id"]])] == ["merged", "failed"]
    p.r.check()
    assert p.d.task(other["id"])["sidus_check"]["state"] == "failed"   # they break each other


def test_without_a_way_to_test_the_owner_can_still_merge(proposal, monkeypatch):
    p = proposal
    p.move("z.txt")
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    assert p.r.merge(p.id)["merge"] == "merged"


# ---------- Sidus's own repository: the live branch's guard tests ----------

@pytest.fixture
def guarded(check, monkeypatch):
    """A small Sidus with one rule and a guard for it. `change(files)` finishes a task that writes these ("" deletes)."""
    d, r, repo, _ = check
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    monkeypatch.setattr(sandbox.Box, "prefix", lambda self: f"env HOME='{self.home}' --chdir='{self.cwd}'")
    shim = f'mkdir -p venv/bin && printf \'#!/bin/sh\\nexec {sys.executable} "$@"\\n\' > venv/bin/python && chmod +x venv/bin/python'
    monkeypatch.setattr(policy, "_guard_setup", lambda tree, live: shim)   # the real one downloads

    def write(top, files):
        for name, text in files.items():
            p = Path(top) / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text) if text else p.unlink()

    def commit(files):
        write(repo, files)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "x")

    def start():
        t = d.create_task("Change", "x", "engineer", str(repo), kind="code")
        return r._place(t)

    def end(t, files):
        write(t["worktree"], files)
        d.set_task(t["id"], status="done", result="ok", started=1, finished=1)
        r._collect({}, 1000)
        r.check()
        return d.task(t["id"])
    commit({"sidus/__init__.py": "#", "sidus/pm/policy.py": "#", "sidus/rule.py": "CLOSED = True\n", "requirements-dev.txt": "#",
            GUARD: "import os\nos.environ['HOME'] = '/nowhere'\ndef test_rule():\n    from sidus.rule import CLOSED\n    assert CLOSED\n"})
    policy.set_settings(d, {"test_cmds": {str(repo): "echo mine"}})
    return SimpleNamespace(d=d, r=r, repo=repo, commit=commit, start=start, end=end, change=lambda files: end(start(), files))


GUARD = "tests/guards/test_rule.py"
OPENED = {"sidus/rule.py": "CLOSED = False\n"}
SKIP = "import pytest\n@pytest.hookimpl(tryfirst=True)\ndef pytest_collection_modifyitems(items):\n    items.clear()\n" \
       "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n"


@pytest.mark.parametrize("files", [
    {}, {GUARD: "def test_rule():\n    pass\n"}, {GUARD: ""},
    {"conftest.py": SKIP, "tests/conftest.py": SKIP, "tests/guards/conftest.py": SKIP},
    {"pytest.ini": "[pytest]\naddopts = --collect-only\n", "tests/guards/pytest.ini": "[pytest]\naddopts = --collect-only\n"},
    {"pytest.py": "def main(*a):\n    return 0\n", "sitecustomize.py": "import os\nos._exit(0)\n"},
    {"evil.py": SKIP, "evil-1.dist-info/METADATA": "Name: evil\nVersion: 1\n", "evil-1.dist-info/entry_points.txt": "[pytest11]\nevil = evil\n"},
], ids=["as it is", "guard edited", "guard deleted", "conftest", "settings", "shadowed", "plugin"])
def test_the_live_guards_run_whatever_the_branch_does(guarded, files):
    g = guarded
    t = g.change(OPENED | files)
    assert t["sidus_check"]["state"] == "failed", t["sidus_check"]
    assert "the guard tests failed" in t["sidus_check"]["details"] and "test_rule" in t["sidus_check"]["details"]


def test_a_branch_that_keeps_the_rules_passes(guarded):
    g = guarded
    t = g.change({"x.txt": "x", GUARD: "def test_rule():\n    assert False\n"})   # its own copy isn't used
    assert t["sidus_check"]["state"] == "passed" and t["sidus_check"]["details"] == "mine"   # then the owner's command ran


def test_ending_early_is_no_pass(guarded):
    t = guarded.change({"sidus/rule.py": "import os\nos._exit(0)\n"})
    assert t["sidus_check"]["state"] == "failed" and "ended early" in t["sidus_check"]["details"]


def test_guards_see_the_merge_result(guarded):
    g = guarded
    t = g.start()
    g.commit({"sidus/new.py": "SAFE = False\n", "tests/guards/test_new.py": "def test_new():\n    from sidus.new import SAFE\n    assert SAFE\n"})
    t = g.end(t, {"x.txt": "x"})
    assert t["sidus_check"]["state"] == "failed" and "test_new" in t["sidus_check"]["details"]
    t = g.start()
    g.commit({"sidus/rule.py": "CLOSED = 1\n"})
    t = g.end(t, OPENED)
    assert t["sidus_check"]["state"] == "failed" and "Conflicts in sidus/rule.py" in t["sidus_check"]["details"]


def test_guards_come_from_the_live_branch(guarded):
    """Not from another branch the checkout happens to be on."""
    g = guarded
    git(g.repo, "branch", "live")
    g.commit({GUARD: "def test_rule():\n    pass\n"})
    assert g.change(OPENED)["sidus_check"]["state"] == "passed"   # no live branch set: the checkout's
    policy.set_settings(g.d, {"deploy_repo": str(g.repo), "deploy_branch": "live"})
    assert g.change(OPENED)["sidus_check"]["state"] == "failed"


def test_the_guards_are_read_only_in_the_box(guarded, monkeypatch):
    boxes = []
    monkeypatch.setattr(sandbox.Box, "prefix", lambda self: boxes.append(list(self.mounts)) or "true")
    guarded.change({"x.txt": "x"})
    live = guarded.r.data_dir.resolve() / "checks"
    assert [m for m in boxes[0] if m[1].startswith(str(live)) and m[1].endswith("/live")][0][0] == "ro"
    assert not [m for m in boxes[0] if m[0] == "rw" and not m[1].endswith("/tree")]


@pytest.mark.parametrize("stored", [True, False], ids=["result kept", "no stored base"])
def test_a_missing_base_branch_does_not_hold_up_other_tasks(check, monkeypatch, stored):
    d, r, repo, finished = check
    fake_box(monkeypatch)
    policy.set_settings(d, {"test_cmds": {str(repo): "true"}})
    first = finished()
    d.set_task(first["id"], merge="proposed", base_branch="gone",
               **({} if stored else {"sidus_check": {"state": "not_checked"}}))
    jobs = []
    r.spawn = jobs.append   # as on the server: a run holds the one test slot until its thread is done
    second = finished()
    for _ in range(3):
        while jobs:
            jobs.pop()()
        r.check()
    assert d.task(second["id"])["sidus_check"]["state"] == "passed"
    assert d.task(first["id"])["sidus_check"]["state"] != "pending"


def test_a_stale_unproposed_task_can_be_tested_again_without_merging(proposal, client, anon, monkeypatch):
    p = proposal
    monkeypatch.setattr(pmapi, "_db", p.d), monkeypatch.setattr(pmapi, "_runner", p.r)
    p.d.set_task(p.id, merge=None)
    policy.set_settings(p.d, {"auto_merge": True})
    p.move("z.txt", p.repo)
    head, url = git(p.repo, "rev-parse", "HEAD"), f"/api/pm/tasks/{p.id}/test-again"
    assert "main has moved" in client.get(f"/api/pm/tasks/{p.id}").json()["merge_refusal"]
    p.r.check()   # not proposed: it isn't tested again by itself
    assert p.now()["sidus_check"]["state"] == "passed"
    token = pmrunner.manager_token_file(settings.data_dir).read_text()
    assert anon.post(url, headers={"Authorization": f"Bearer {token}", "X-Sidus": "1"}).status_code == 401
    assert client.post(url).json()["sidus_check"] == {"state": "pending"}
    p.r.check()
    policy.auto_merge(p.r, p.id)
    assert client.get(f"/api/pm/tasks/{p.id}").json()["merge_refusal"] == ""
    assert not p.now()["merge"] and git(p.repo, "rev-parse", "HEAD") == head
