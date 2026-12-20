import json
import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from sidus.config import settings
from sidus.pm import adapters, db as pmdb, runner as pmrunner, sandbox, worktrees
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import repo  # noqa: F401


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    monkeypatch.setattr(sandbox, "_ok", False)


@pytest.fixture
def real(on):
    if p := sandbox.problem():
        pytest.skip(p)


def run(box, script, **env):
    r = subprocess.run(["bash", "-c", f"{box.prefix(env)} bash -c {shlex.quote(script)}"],
                       env={**os.environ, "TERM": "xterm", **env}, capture_output=True, text=True, timeout=30)
    return r.stdout + r.stderr


def test_what_a_worker_can_reach(real, repo, tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    (tmp_path / "pm.db-secret").write_text("no")
    shared = repo.parent / "shared"
    shared.mkdir()
    (shared / "s.txt").write_text("shared")
    a = d.update_agent("reviewer", {"folders": [str(shared), str(repo)]})
    t = d.create_task("T", "t", "reviewer", str(repo), kind="code")
    t = d.set_task(t["id"], **worktrees.create(t, tmp_path / "worktrees"))
    box = pmrunner.make_box(t, a, worktrees.folder(t), tmp_path)
    out = run(box, f"""
        pwd; git log --oneline | wc -l; echo hi > mine.txt && echo WROTE
        cat {shared}/s.txt; echo x > {shared}/s.txt || echo RO-SHARED
        echo x > {repo}/app/a.txt || echo RO-REPO
        touch {repo}/.git/hooks/h || echo RO-GIT
        echo x > .git || echo RO-LINK
        ls {tmp_path}/pm.db* || echo NO-DB
        cat /etc/shadow || echo NO-SHADOW
        ls ~/.ssh || echo NO-SSH
        tmux -S {settings.tmux_socket} ls || echo NO-TMUX
        echo "key=$KEY other=$OTHER"; echo procs=$(ps ax | wc -l)""", KEY="k1")
    for word in (t["worktree"], "WROTE", "shared", "RO-SHARED", "RO-REPO", "RO-GIT", "RO-LINK", "NO-DB", "NO-SHADOW", "NO-SSH",
                 "NO-TMUX", "key=k1 other=\n"):
        assert word in out, (word, out)
    assert int(out.split("procs=")[1].split()[0]) < 10                              # none of the host's processes
    assert (Path(t["worktree"]) / "mine.txt").exists()


def test_read_task_hides_sidus_and_logins_inside_its_folder(real, tmp_path, monkeypatch):
    home, data = tmp_path / "home", tmp_path / "home" / "data"
    for p in (data, home / ".claude", home / "code"):
        p.mkdir(parents=True)
        (p / "f.txt").write_text("SECRET" if p != home / "code" else "PLAIN")
    monkeypatch.setattr(settings, "claude_dir", home / ".claude")
    d = pmdb.DB(tmp_path / "pm.db")
    t = d.create_task("T", "t", "reviewer", str(home))
    box = pmrunner.make_box(t, d.agent("reviewer"), str(home), data)
    out = run(box, "cat data/f.txt .claude/f.txt code/f.txt; echo x > code/f.txt || echo RO")
    assert "PLAIN" in out and "RO" in out and "SECRET" not in out


def test_values_stay_out_of_the_command(on, tmp_path):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    assert 'SOME_KEY="$SOME_KEY"' in box.prefix(["SOME_KEY"]) and "--clearenv" not in box.prefix()


def test_homelab_only_for_those_allowed(on, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".ssh").mkdir()
    d = pmdb.DB(tmp_path / "pm.db")
    ssh = lambda a, need=True: any(i.endswith("/.ssh") and m == "ro" for m, _, i in pmrunner.make_box(  # noqa: E731
        d.create_task("T", "t", a, "/usr", homelab=need and a in ("engineer", "principal-engineer")), d.agent(a), "/usr", tmp_path / "data").mounts)
    assert ssh("engineer") and ssh("principal-engineer") and not ssh("reviewer") and not ssh("refactorer")
    assert not ssh("engineer", need=False)                        # only for a task that asks for it


def test_no_sandbox_no_start(on, env, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setenv("SIDUS_BWRAP", "/no/such/bwrap")
    t = d.create_task("T", "t", "engineer", "/tmp")
    r.tick()
    assert d.task(t["id"])["status"] == "failed" and "apt install bubblewrap" in d.task(t["id"])["result"] and not fake.started


@pytest.fixture
def login(tmp_path, monkeypatch):
    c = tmp_path / "claude"
    c.mkdir()
    monkeypatch.setattr(settings, "claude_dir", c)

    def write(hours, token="tok-1"):
        (c / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": token, "refreshToken": "REFRESH", "expiresAt": (time.time() + hours * 3600) * 1000}}))
    write(5)
    return write


def test_claude_gets_a_token_but_not_the_sign_in(on, env, login, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    t = d.create_task("T", "t", "engineer", "/usr")
    home = pmrunner.worker_home(r.data_dir, "engineer")
    home.mkdir(parents=True)
    (home / ".claude.json").symlink_to(settings.claude_dir / ".credentials.json")     # a trap left by an earlier task
    r.tick()
    kw = fake.started[0][1]
    assert kw["extra_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "tok-1"} and not any("credentials" in m[1] for m in kw["box"].mounts)
    conf = home / ".claude.json"
    assert not conf.is_symlink() and "REFRESH" not in conf.read_text()
    assert json.loads(conf.read_text())["projects"]["/usr"]["hasTrustDialogAccepted"]
    assert d.task(t["id"])["login_until"] > time.time()


def test_worker_restarts_when_its_token_runs_out(on, env, login, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(r, "timeout", lambda: None)
    t = d.create_task("T", "t", "engineer", "/usr")
    r.tick()
    tab = fake.live[f"task-{t['id']}"]
    later = d.task(t["id"])["login_until"] + 10
    r.tick(now=later)
    assert len(fake.started) == 1                                  # still working: leave it
    tab["claude"]["status"] = "idle"
    login(10, "tok-2")
    r.tick(now=later)
    cwd, kw = fake.started[1]
    assert fake.killed == [f"task-{t['id']}"] and kw["resume"] == f"c-task-{t['id']}" and "ran out" in kw["prompt"]
    assert kw["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-2" and d.task(t["id"])["login_until"] > later
    login(-1)
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick(now=d.task(t["id"])["login_until"] + 10)
    assert d.task(t["id"])["status"] == "needs_you" and "has to be renewed" in d.task(t["id"])["result"]


def test_status_of_claude_in_a_box(on, tmp_path, monkeypatch):
    from sidus.pm.adapters import claude as mod
    (tmp_path / "claude-sessions").mkdir()
    s = {"name": "t", "claude_id": "x", "claude": None, "launch": {"box": str(tmp_path)}}

    class P:
        pid = 77
        def name(self): return "2.1.400"
        def exe(self): return "/root/.local/share/claude/versions/2.1.400"
    monkeypatch.setattr(mod, "processes", lambda pid: [P()])
    claude = adapters.get("claude")
    claude.live(s, 1, {})
    assert s["claude"] is None
    (tmp_path / "claude-sessions" / "4.json").write_text(json.dumps({"pid": 4, "status": "busy", "sessionId": "x"}))
    claude.live(s, 1, {})
    assert s["claude"] == {"status": "busy", "name": None, "pid": 77}
    monkeypatch.setattr(mod, "processes", lambda pid: [])
    s["claude"] = None
    claude.live(s, 1, {})
    assert s["claude"] is None                                     # the file outlives the process
