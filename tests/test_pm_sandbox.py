from types import SimpleNamespace
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from sidus import store
from sidus.config import settings
from sidus.pm import adapters, db as pmdb, runner as pmrunner, sandbox, worktrees
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git, repo  # noqa: F401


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


def test_context_is_mounted_read_only(on, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_ok", True)
    ctx = tmp_path / "context"
    ctx.mkdir()
    monkeypatch.setattr(settings, "context_dir", str(ctx))
    d = pmdb.DB(tmp_path / "pm.db")
    t = d.create_task("T", "t", "engineer", "/usr")
    args = pmrunner.make_box(t, d.agent("engineer"), "/usr", tmp_path / "data").args()
    i = args.index(str(ctx))
    assert args[i - 1:i + 2] == ["--ro-bind", str(ctx), str(ctx)] and args.count(str(ctx)) == 2


def test_prompt_names_the_context_files(tmp_path, monkeypatch):
    for n in ("INDEX.md", "app.md"):
        (tmp_path / n).write_text("x")
    monkeypatch.setattr(settings, "context_dir", str(tmp_path))
    monkeypatch.setattr(store, "projects", lambda: [{"id": 1, "name": "App", "folder": "/srv/app", "context_file": ""}])
    line = pmrunner.context_line({"cwd": "/srv/app/sub"})
    assert str(tmp_path / "INDEX.md") in line and str(tmp_path / "app.md") in line
    assert "app.md" not in pmrunner.context_line({"cwd": "/srv/other"})


def test_values_stay_out_of_the_command(on, tmp_path):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    assert "SOME_KEY=${SOME_KEY}" in box.prefix(["SOME_KEY"]) and "--clearenv" not in box.prefix()


def test_values_reach_the_box_with_every_env(on, tmp_path, monkeypatch):
    """env -S with its text as the next argument does nothing in uutils 0.8.0, the env of Ubuntu 26.04."""
    monkeypatch.setattr(sandbox.Box, "args", lambda self: ["env"])
    text = sandbox.Box(tmp_path, "/", tmp_path).prefix(["GIVEN", "MISSING"])
    assert not {"-S", "--split-string"} & set(shlex.split(text))
    out = subprocess.run(["bash", "-c", text.removesuffix("--")], env={"PATH": os.environ["PATH"], "TERM": "t", "GIVEN": "a 'b' $c"},
                         capture_output=True, text=True, check=True).stdout.splitlines()
    assert "GIVEN=a 'b' $c" in out and "TERM=t" in out and "MISSING=" in out and "HOME=" + str(Path.home()) in out


def test_resource_limits_wrap_the_worker_command(on, tmp_path, monkeypatch):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None)
    calls = []
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0, stderr=""))
    assert sandbox.configure_limits(box, 1536, 150) is None
    assert "--user" not in calls[0] and "MemorySwapMax=0" in calls[0]
    command = box.limited_prefix(["KEY"])
    assert "systemd-run --scope --quiet '--description=Sidus worker'" in command
    # the probe and the launch use the same arguments
    assert shlex.split(command)[1:len(calls[0]) - 1] == calls[0][1:-1]
    assert len(calls) == 1 and "OOMPolicy=continue" in calls[0]
    assert "MemoryMax=1536M" in command and "MemorySwapMax=0" in command and "CPUQuota=150%" in command
    assert "KEY=${KEY}" in command and "bwrap" in command


def test_non_root_resource_limits_use_user_manager(on, tmp_path, monkeypatch):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None)
    calls = []
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0, stderr=""))
    assert sandbox.configure_limits(box, 512, 100) is None
    assert "--user" in calls[0] and "MemorySwapMax=0" in calls[0]
    assert "systemd-run --user --scope" in box.limited_prefix()


def test_unavailable_resource_limits_fall_back(on, tmp_path, monkeypatch, caplog):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    assert "not installed" in sandbox.configure_limits(box, 2048, 200)
    assert box.scope is None and box.limited_prefix() == box.prefix()
    assert "starting tasks without them" in caplog.text


def test_scope_without_oom_policy_where_systemd_refuses_it(on, tmp_path, monkeypatch):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/systemd-run")
    monkeypatch.setattr(sandbox.subprocess, "run", lambda args, **kw: SimpleNamespace(
        returncode=int("OOMPolicy=continue" in args), stderr="Unknown assignment"))
    assert sandbox.configure_limits(box, 512, 100) is None
    command = box.limited_prefix()
    assert "OOMPolicy" not in command and "MemoryMax=512M" in command and "Sidus worker" in command


def test_limits_off_reaches_the_activity_log_once(on, tmp_path, monkeypatch):
    box = sandbox.Box(tmp_path, "/", tmp_path)
    monkeypatch.setattr(sandbox, "_limit_warning_shown", False)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    d = pmdb.DB(tmp_path / "pm.db")
    for _ in range(2):
        sandbox.configure_limits(box, 2048, 200, d)
    assert [e["text"] for e in d.events() if "resource limits" in e["text"]] == [
        "Worker resource limits unavailable; starting tasks without them: systemd-run is not installed."]


def test_homelab_only_for_those_allowed(on, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    own, key, full = tmp_path / ".ssh", tmp_path / "worker-ssh", tmp_path / "full-ssh"
    monkeypatch.setattr(settings, "homelab_ssh", key)
    monkeypatch.setattr(settings, "homelab_full_ssh", full)
    d = pmdb.DB(tmp_path / "pm.db")
    d.add_agent("homelab", {"nick": "Canopus", "homelab": True})
    for p in (own, full):
        p.mkdir()
        (p / "config").touch()

    def ssh(a, need=True, **fields):
        t = d.create_task("T", "t", a, "/usr", homelab=need and bool(d.agent(a)["homelab"]))
        if fields:
            t = d.set_task(t["id"], **fields)
        mounts = pmrunner.make_box(t, d.agent(a), "/usr", tmp_path / "data").mounts
        assert not any(o == str(own) for _, o, _ in mounts)       # never the owner's
        return [o for m, o, i in mounts if (m, i) == ("ro", str(own))]
    with pytest.raises(ValueError, match="need an SSH key"):      # no fallback to another key
        ssh("engineer")
    key.mkdir()
    (key / "config").touch()
    assert ssh("engineer") == ssh("principal-engineer") == ssh("homelab") == [str(key)]   # nobody is named: nobody has the full key
    assert not ssh("reviewer") and not ssh("refactorer")
    assert not ssh("engineer", need=False)                        # only for a task that asks for it
    monkeypatch.setattr(settings, "homelab_worker", "homelab")
    assert ssh("homelab") == [str(full)] and ssh("engineer") == [str(key)]
    with pytest.raises(ValueError, match="only takes homelab tasks"):
        ssh("homelab", need=False)
    with pytest.raises(ValueError, match="Another worker had this task"):
        ssh("homelab", attempts=[{"agent": "engineer", "why": "x"}])
    for wrong in (full, own):                                     # set to a folder with more rights
        monkeypatch.setattr(settings, "homelab_ssh", wrong)
        with pytest.raises(ValueError, match="folder of its own"):
            ssh("engineer")
    d.x("UPDATE agents SET adapter='codex' WHERE id='homelab'")
    with pytest.raises(ValueError, match="run on Claude Code"):
        ssh("homelab")
    d.x("UPDATE agents SET adapter='claude' WHERE id='homelab'")
    monkeypatch.setattr(settings, "homelab_full_ssh", own)        # nor the owner's keys for the full worker
    with pytest.raises(ValueError, match="never ~/.ssh"):
        ssh("homelab")
    monkeypatch.setattr(settings, "homelab_full_ssh", full)
    (full / "config").unlink()
    with pytest.raises(ValueError, match="need an SSH key"):
        ssh("homelab")
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    with pytest.raises(ValueError, match="need the worker sandbox"):
        ssh("homelab")


def test_homelab_keys_stay_hidden(on, tmp_path, monkeypatch):
    """Even from a worker whose folder contains them."""
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(settings, "homelab_ssh", tmp_path / "worker")
    monkeypatch.setattr(settings, "homelab_full_ssh", tmp_path / "full")
    d = pmdb.DB(tmp_path / "pm.db")
    box = pmrunner.make_box(d.create_task("T", "t", "engineer", str(tmp_path)), d.agent("engineer"), str(tmp_path), tmp_path / "data")
    folder = box.mounts.index(("ro", str(tmp_path), str(tmp_path)))
    for name in ("worker", "full"):
        assert box.mounts.index(("hide", "", str(tmp_path / name))) > folder     # later mounts win


def test_denials_reject_code_and_remove_homelab_key(on, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_ok", True)
    d = pmdb.DB(tmp_path / "pm.db")
    d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        d.create_task("Code", "Change it", "reviewer", str(tmp_path), kind="code")
    t = d.create_task("Lab", "Look it up", "engineer", str(tmp_path), homelab=True)
    d.update_agent("engineer", {"denied": ["homelab"]}, owner=True)
    box = pmrunner.make_box(t, d.agent("engineer"), str(tmp_path), tmp_path / "data")
    assert not any("ssh" in target.lower() for _, _, target in box.mounts)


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
    assert kw["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-1" and not any("credentials" in m[1] for m in kw["box"].mounts)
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
    login(-1, "tok-2")                                             # expired: renewal's job, the task isn't held
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick(now=d.task(t["id"])["login_until"] + 10)
    assert d.task(t["id"])["status"] == "running" and len(fake.started) == 2


def test_worker_restarts_when_its_token_is_replaced_early(on, env, login, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(r, "timeout", lambda: None)
    t = d.create_task("T", "t", "engineer", "/usr")
    r.tick()
    login(10, "tok-2")
    r.tick()
    assert len(fake.started) == 1 and not fake.killed               # busy: its command isn't killed
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick()
    assert len(fake.started) == 2 and fake.killed == [f"task-{t['id']}"]
    _, kw = fake.started[1]
    assert kw["resume"] == f"c-task-{t['id']}" and "sign-in ran out" in kw["prompt"]
    assert kw["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-2"
    assert d.task(t["id"])["login_hash"] != ""
    assert "REFRESH" not in str(kw["extra_env"])


def test_worker_holds_if_current_token_is_rejected(on, env, login, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(r, "timeout", lambda: None)
    t = d.create_task("T", "t", "engineer", "/usr")
    r.tick()
    login(10, "tok-1")
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    monkeypatch.setattr(r, "_says", lambda *args: "Claude Code: OAuth token revoked · Please run /login")
    r.tick(now=d.task(t["id"])["started"] + 11)
    task = d.task(t["id"])
    assert task["status"] == "needs_you" and "rejected the current sign-in" in task["result"]
    assert len(fake.started) == 1
    r.tick()
    assert len(fake.started) == 1


SIGN = "  ⎿ OAuth token revoked · Please run /login"


def signed_in(env, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(r, "timeout", lambda: None)
    t = d.create_task("T", "t", "engineer", "/usr")
    screen = {"v": ""}
    r.capture = lambda *args: screen["v"]
    r.tick()
    return d, r, fake, t["id"], fake.live[f"task-{t['id']}"], d.task(t["id"])["started"], screen


@pytest.mark.parametrize("hours", [0.01, -1])
@pytest.mark.parametrize("status", ["busy", "idle"])
def test_expiring_token_does_not_hold(on, env, login, monkeypatch, hours, status):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    login(hours)
    tab["claude"]["status"], screen["v"] = status, SIGN
    r.tick(now=start + 11)
    assert d.task(task)["status"] == "running" and len(fake.started) == 1


@pytest.mark.parametrize("rewritten_later", [True, False])
def test_held_task_restarts_with_the_new_token(on, env, login, monkeypatch, rewritten_later):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    tab["claude"]["status"], screen["v"] = "idle", SIGN
    if rewritten_later:                                             # revoked before the file is rewritten
        r.tick(now=start + 11)
        r.tick(now=start + 20)
        assert d.task(task)["status"] == "needs_you" and len(fake.started) == 1
    login(10, "tok-2")
    r.tick(now=start + 5000)
    assert d.task(task)["status"] == "running" and len(fake.started) == 2
    assert fake.started[1][1]["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-2"
    if rewritten_later:
        assert d.task(task)["paused_s"] == pytest.approx(4989)     # the hold isn't counted against its budget


def test_signed_out_task_restarts_after_sign_in(on, env, login, monkeypatch):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    (settings.claude_dir / ".credentials.json").unlink()
    tab["claude"]["status"], screen["v"] = "idle", SIGN
    r.tick(now=start + 11)
    assert d.task(task)["status"] == "needs_you"
    login(5)                                                        # even the same token
    r.tick(now=start + 20)
    assert d.task(task)["status"] == "running" and len(fake.started) == 2


def test_redrawn_login_line_does_not_hold_again(on, env, login, monkeypatch):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    login(10, "tok-2")
    tab["claude"]["status"], screen["v"] = "idle", SIGN
    r.tick(now=start + 100)
    tab = fake.live[f"task-{task}"]
    tab["claude"]["status"] = "idle"
    r.tick(now=start + 101)                                         # still drawing: only the old line so far
    assert d.task(task)["status"] == "running"
    screen["v"] = f"{SIGN}\n> {pmrunner.RENEWED}\n  Carrying on."
    r.tick(now=start + 120)
    assert d.task(task)["status"] == "running"
    screen["v"] += f"\n{SIGN}"                                      # a new one still counts
    r.tick(now=start + 130)
    assert d.task(task)["status"] == "needs_you"


def test_status_of_claude_in_a_box(on, tmp_path, monkeypatch):
    from sidus.pm.adapters import claude as mod
    (tmp_path / "claude-sessions").mkdir()
    s = {"name": "t", "claude_id": "x", "claude": None, "launch": {"box": str(tmp_path)}}

    class P:
        pid = 77
        def name(self): return "2.1.400"
        def exe(self): return "/root/.local/share/claude/versions/2.1.400"
    monkeypatch.setattr(mod, "processes", lambda pid, scan: [P()])
    claude = adapters.get("claude")
    claude.live(s, 1, {})
    assert s["claude"] is None
    (tmp_path / "claude-sessions" / "4.json").write_text(json.dumps({"pid": 4, "status": "busy", "sessionId": "x"}))
    claude.live(s, 1, {})
    assert s["claude"] == {"status": "busy", "name": None, "pid": 77}
    monkeypatch.setattr(mod, "processes", lambda pid, scan: [])
    s["claude"] = None
    claude.live(s, 1, {})
    assert s["claude"] is None                                     # the file outlives the process


def test_python_behind_a_linked_folder_is_mounted(tmp_path, monkeypatch):
    real = tmp_path / "cpython-3.12.16"
    (real / "bin").mkdir(parents=True)
    (real / "bin" / "python3.12").touch()
    alias = tmp_path / "cpython-3.12"
    alias.symlink_to(real)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(alias / "bin" / "python3.12")
    monkeypatch.setattr(sys, "executable", str(venv / "bin" / "python"))
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "base_prefix", str(real))
    assert sandbox._python() == [str(venv), str(real), str(alias)]


def test_review_in_a_linked_worktree(real, repo, tmp_path):
    """The project folder is itself a linked worktree: its history is in another checkout's .git."""
    project = repo.parent / "linked"
    git(repo, "worktree", "add", "-q", "-b", "dev", str(project))
    d = pmdb.DB(tmp_path / "pm.db")
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data")
    code = d.create_task("C", "c", "engineer", str(project), kind="code")
    code = d.set_task(code["id"], **worktrees.create(code, tmp_path / "data" / "worktrees"))
    (Path(code["worktree"]) / "app" / "a.txt").write_text("one\ntwo\n")
    worktrees.commit(code, "V", "s")
    # Delegated after the reviewed task (also from the main checkout), and without naming it.
    for cwd, after in ((project, [code["id"]]), (repo, [code["id"]]), (project, []), (project / "app", [])):
        t = r._place(d.create_task("R", "r", "reviewer", str(cwd), after=after))
        j = pmrunner.job(t, d.agent("reviewer"), d, r.base, r.data_dir)
        read = "cat a.txt app/a.txt" if after else f"git show {code['branch']}:app/a.txt"
        ref = "HEAD" if after else code["branch"]
        out = run(j.box, f"""{read}; git diff {code['base']} {ref}
            touch {repo}/.git/x || echo RO-GIT
            touch {repo}/.git/worktrees/linked/x || echo RO-ADMIN
            git update-ref refs/heads/x HEAD || echo RO-REF""")
        for word in ("one\ntwo\n", "+two", "RO-GIT", "RO-ADMIN", "RO-REF"):
            assert word in out, (cwd, after, word, out)
        assert (f"git diff {code['base']} HEAD" in j.prompt) == bool(after)
    assert not (repo / ".git" / "x").exists()


def test_review_mounts_in_a_linked_worktree(on, repo, tmp_path, monkeypatch):
    """The same, without bubblewrap: what gets mounted."""
    monkeypatch.setattr(sandbox, "_ok", True)
    project = repo.parent / "linked"
    git(repo, "worktree", "add", "-q", "-b", "dev", str(project))
    d = pmdb.DB(tmp_path / "pm.db")
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data")
    code = d.create_task("C", "c", "engineer", str(project), kind="code")
    code = d.set_task(code["id"], **worktrees.create(code, tmp_path / "data" / "worktrees"))
    (Path(code["worktree"]) / "app" / "a.txt").write_text("one\ntwo\n")
    worktrees.commit(code, "V", "s")
    common = str(repo / ".git")
    for cwd, after in ((project, [code["id"]]), (repo, [code["id"]]), (project, []), (project / "app", [])):
        t = r._place(d.create_task("R", "r", "reviewer", str(cwd), after=after))
        j = pmrunner.job(t, d.agent("reviewer"), d, r.base, r.data_dir)
        assert ("ro", common, common) in j.box.mounts
        if not after:   # from app/, git has to cross the folder's mount point to reach .git
            assert "GIT_DISCOVERY_ACROSS_FILESYSTEM=1" in j.box.prefix()
        assert not any(m == "rw" and (".git" in Path(i).parts) for m, _, i in j.box.mounts)
        assert (f"git diff {code['base']} HEAD" in j.prompt) == bool(after)
        if after:
            assert (Path(t["worktree"]) / "app" / "a.txt").read_text() == "one\ntwo\n"
        else:
            link = str(project / ".git")
            assert ("ro", link, link) in j.box.mounts


def test_full_homelab_worker_keeps_its_own_logs(on, tmp_path, monkeypatch):
    """Other workers can write the usual log and memory folder of a cwd, so the full worker must not read it."""
    from sidus.pm.adapters import claude
    monkeypatch.setattr(settings, "claude_dir", tmp_path / "claude")
    monkeypatch.setattr(settings, "homelab_worker", "homelab")
    monkeypatch.setattr(claude.ADAPTER, "_login", lambda: {"accessToken": "x"})

    def source(agent):
        box = sandbox.Box(home=tmp_path / agent, cwd="/srv/ws", state=tmp_path / f"state-{agent}")
        box.home.mkdir()
        claude.ADAPTER.furnish(SimpleNamespace(box=box, cwd="/srv/ws", agent={"id": agent}, task={}))
        return next(o for m, o, i in box.mounts if i.endswith("/.claude/projects/-srv-ws"))
    assert Path(source("engineer")).name == "sidus-engineer-srv-ws"
    assert Path(source("homelab")).name == "sidus-full-homelab-srv-ws"


@pytest.mark.parametrize("tab_gone", [False, True])
def test_restarted_old_task_gets_the_startup_grace(on, env, login, monkeypatch, tab_gone):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    login(10, "tok-2")
    tab["claude"]["status"] = "idle"
    later = start + 5000                                            # first started long ago
    r.tick(now=later)
    assert len(fake.started) == 2
    name = f"task-{task}"
    if tab_gone:
        tab = fake.live.pop(name)
    else:
        fake.live[name]["claude"] = None                            # the new CLI isn't up yet
    r.tick(now=later + 30)
    assert d.task(task)["status"] == "running"
    if not tab_gone:
        r.tick(now=later + pmrunner.STARTUP_GRACE + 1)              # it never came up
        assert d.task(task)["status"] == "failed"


def test_restarted_old_task_that_exits_fails(on, env, login, monkeypatch):
    d, r, fake, task, tab, start, screen = signed_in(env, monkeypatch)
    login(10, "tok-2")
    tab["claude"]["status"] = "idle"
    r.tick(now=start + 5000)
    fake.live[f"task-{task}"].update(claude=None, exit=1)
    r.tick(now=start + 5030)
    assert d.task(task)["status"] == "failed" and "error code 1" in d.task(task)["result"]


@pytest.mark.parametrize("boxed", [True, False])
def test_no_token_on_a_workers_command_line(on, env, monkeypatch, boxed):
    """The relay, started as the CLI would, signs in to Sidus; no command line holds the token."""
    d, r, *_ = env
    why = sandbox.problem() if boxed else None
    monkeypatch.setenv("SIDUS_SANDBOX", "on" if boxed else "off")
    monkeypatch.setattr(sandbox, "_ok", True)
    seen = []

    class Sidus(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            cmdlines = []
            for f in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    cmdlines.append(f.read_bytes().decode(errors="replace"))
                except OSError:
                    pass
            seen.append((self.headers["authorization"].split()[1], cmdlines))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"jsonrpc": "2.0", "id": 1, "result": {}}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Sidus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(pmrunner, "sidus_url", lambda: f"http://127.0.0.1:{server.server_port}")
    t = d.create_task("T", "t", "engineer", "/usr")
    job = pmrunner.job(t, d.agent("engineer"), d, r.base, r.data_dir)
    mcp = job.mcp
    path = mcp["env"]["SIDUS_TOKEN_FILE"]
    token = Path(path).read_text()
    assert os.stat(path).st_mode & 0o777 == 0o600
    for cli in ("claude", "codex", "opencode"):
        assert token not in json.dumps(adapters.get(cli).session(job))
    assert token not in (r.data_dir / "pm" / "opencode" / f"task-{t['id']}.json").read_text()
    if boxed:
        assert ("ro", path, path) in job.box.mounts
    if why:
        server.shutdown()
        server.server_close()
        pytest.skip(why)
    inner = shlex.join(["env", *(f"{k}={v}" for k, v in mcp["env"].items()), mcp["command"], *mcp["args"]])
    try:
        out = subprocess.run(["bash", "-c", f"{job.box.prefix()} {inner}" if boxed else inner], input='{"id": 1, "method": "ping"}\n',
                             capture_output=True, text=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert '"result"' in out.stdout, out.stderr
    sent, cmdlines = seen[0]
    assert sent == token and d.task_by_token(token)["id"] == t["id"]
    assert any("sidus.pm.mcp" in c for c in cmdlines) and not any(token in c for c in cmdlines)
    if boxed:   # a box has its own process list
        other = subprocess.Popen(["sleep", "31.579"])
        try:
            assert "31.579" not in run(job.box, "cat /proc/[0-9]*/cmdline")
        finally:
            other.kill()


def test_an_operators_token_file_is_in_its_home(tmp_path):
    (tmp_path / "link-target").write_text("keep")
    box = sandbox.Host(home=tmp_path, cwd=str(tmp_path), state=tmp_path)
    (tmp_path / ".sidus-token-7").symlink_to(tmp_path / "link-target")   # left by the worker
    path = pmrunner._token_file({"id": 7}, "tok", box, tmp_path / "data")
    assert path.parent == tmp_path and not path.is_symlink() and path.read_text() == "tok"
    assert (tmp_path / "link-target").read_text() == "keep"


def _furnished(tmp_path, monkeypatch, agent="engineer", conversation="", n=0):
    """The host folder mounted as a worker's Claude Code logs folder for /srv/ws."""
    from sidus.pm.adapters import claude
    monkeypatch.setattr(settings, "claude_dir", tmp_path / "claude")
    monkeypatch.setattr(claude.ADAPTER, "_login", lambda: {"accessToken": "x"})
    box = sandbox.Box(home=tmp_path / f"home-{agent}-{n}", cwd="/srv/ws", state=tmp_path / f"state-{agent}-{n}")
    box.home.mkdir()
    claude.ADAPTER.furnish(SimpleNamespace(box=box, cwd="/srv/ws", agent={"id": agent}, task={"conversation": conversation}))
    return Path(next(o for m, o, i in box.mounts if m == "rw" and i.endswith("/.claude/projects/-srv-ws")))


def test_no_worker_gets_the_owners_logs_and_memory(on, tmp_path, monkeypatch):
    owners = tmp_path / "claude" / "projects" / "-srv-ws"
    a, b = _furnished(tmp_path, monkeypatch), _furnished(tmp_path, monkeypatch, "reviewer")
    assert a != owners and b != owners and a != b
    assert a.name == "sidus-engineer-srv-ws" and a.parent == owners.parent


def test_a_running_tasks_transcript_moves_to_its_own_folder(on, tmp_path, monkeypatch):
    owners = tmp_path / "claude" / "projects" / "-srv-ws"
    (owners / "c1" / "subagents").mkdir(parents=True)
    (owners / "c1.jsonl").write_text("mine\n")
    (owners / "other.jsonl").write_text("owner\n")
    (owners / "linked.jsonl").symlink_to(owners / "other.jsonl")
    logs = _furnished(tmp_path, monkeypatch, conversation="c1")
    assert (logs / "c1.jsonl").read_text() == "mine\n" and (logs / "c1" / "subagents").is_dir()
    assert not (owners / "c1.jsonl").exists() and (owners / "other.jsonl").exists()
    _furnished(tmp_path, monkeypatch, conversation="linked", n=1)
    assert not (logs / "linked.jsonl").is_symlink() and (owners / "linked.jsonl").is_symlink()
