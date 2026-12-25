"""The project manager's chat in its sandbox: what is mounted, that it never starts without it, and who can turn it on."""
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from sidus import asks, chat, context, safe_open, tmux
from sidus.config import settings
from sidus.pm import adapters, api as pmapi, login, manager_box, policy, runner as pmrunner, sandbox, scheduled, worktrees
from sidus.pm.mcp import Server
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def place(env, tmp_path, monkeypatch):
    """A home folder with logins, a workspace with a project and secrets, and Sidus's data. The setting is on."""
    d, r, fake, pct, notes = env
    home, ws, data = tmp_path / "home", tmp_path / "ws", Path(d.path).parent
    for p in (home / ".ssh", home / ".config" / "gh", home / ".codex", home / ".claude", home / ".cache" / "ms-playwright",
              home / "lab", home / "lab-full", ws / "context", ws / "memory" / "deep", ws / "app" / "conf", data / "asks",
              ws / "agents" / "engineer", data / "worktrees" / "task-1"):
        p.mkdir(parents=True)
        (p / "f.txt").write_text(f"in {p.name}")
    for p in (home / "lab", home / "lab-full"):
        (p / "config").write_text("Host cc")
    for p in ("CLAUDE.md", "AGENTS.md", "agents/engineer/SOUL.md", "app/code.py", "app/.env.example"):
        (ws / p).write_text("plain")
    for p in ("app/.env", "app/conf/prod.env", "app/upload.jks", "context/.env"):
        (ws / p).write_text("SECRET")
    git(ws / "app", "init", "-q", "-b", "main")
    git(ws / "context", "init", "-q")
    git(ws / "memory" / "deep", "init", "-q")
    (home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "tok-1", "refreshToken": "REFRESH", "expiresAt": (time.time() + 5 * 3600) * 1000}}))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("SIDUS_SANDBOX", "off")   # the workers' switch says nothing about this one
    for k, v in {"workspaces": [str(ws)], "context_dir": str(ws / "context"), "claude_dir": home / ".claude", "data_dir": data,
                 "codex_home": home / ".codex", "homelab_ssh": home / "lab", "homelab_full_ssh": home / "lab-full",
                 "claude_cmd": "/usr/bin/true"}.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(sandbox, "_ok", True)
    r.base, r.pm_cwd = ws / "agents", str(ws)
    monkeypatch.setattr(pmapi, "db", lambda: d)
    monkeypatch.setattr(pmapi, "runner", lambda: r)
    monkeypatch.setattr(pmapi, "agents_dir", lambda: r.base)
    policy.set_settings(d, {"manager_sandbox": True})
    return d, r, fake, notes, home, ws, data


def sees(box, path) -> str:
    """read | write | hidden | absent: what the last mount over a path makes of it."""
    out = "absent"
    for mode, _, dst in [*[("ro", p, p) for p in box.extra_read()], *box.mounts]:
        if manager_box._inside(str(path), dst):
            out = {"ro": "read", "rw": "write", "hide": "hidden"}[mode]
            if mode == "ro" and _.endswith("/hidden"):
                out = "hidden"
    return out


def test_each_mount(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setenv("SIDUS_SANDBOX_READ", str(home / "lab-full"))   # meant for workers
    box, login_env = manager_box.make(d, r.base)
    inner = box.inner_home
    logs = f"{inner}/.claude/projects/{re.sub('[^A-Za-z0-9]', '-', os.path.realpath(ws))}"
    expected = {
        "read": [ws / "app/code.py", ws / "app/.git/config", ws / "app/.env.example", ws / "CLAUDE.md", ws / "AGENTS.md",
                 ws / "agents/engineer/SOUL.md", ws / "agents/project-manager/SOUL.md", ws / "context/.git/config",
                 ws / "memory/deep/.git/HEAD", data / "worktrees/task-1/f.txt", data / "pm-token", home / ".ssh/config",
                 home / ".cache/ms-playwright/f.txt"],
        "write": [ws / "context/f.txt", ws / "memory/new.md", ws / "agents/project-manager/handoffs/x.md", data / "asks/pm/x.json",
                  f"{logs}/{SID}.jsonl", f"{logs}/memory/MEMORY.md"],
        "hidden": [ws / "app/.env", ws / "app/conf/prod.env", ws / "app/upload.jks", ws / "context/.env"],
        "absent": [data / "pm.db", data / "sidus.db", data / "manager-token", data / "asks/x.json", data / "pm/x", data / "prompts",
                   home / ".codex/auth.json", home / ".config/gh/hosts.yml", home / ".claude/.credentials.json",
                   home / ".claude/projects/other/x.jsonl", home / "lab/config", home / "lab-full/config", "/mnt/x",
                   "/run/systemd/private", "/etc/systemd", f"/tmp/tmux-{os.getuid()}/default", settings.tmux_socket],
    }
    for want, paths in expected.items():
        for p in paths:
            assert sees(box, p) == want, p
    assert [m[:2] for m in box.mounts if m[2] == str(home / ".ssh")] == [("ro", str(home / "lab"))]    # the restricted key
    assert login_env == {"CLAUDE_CODE_OAUTH_TOKEN": "tok-1"}
    assert box.home == data / "manager-home" and "REFRESH" not in (box.home / ".claude.json").read_text()
    args = box.args()
    assert args[args.index("--bind") + 1:][:2] == [str(box.home), str(home)] and "tok-1" not in box.prefix(login_env)
    assert "--unshare-net" not in args and str(home / "lab-full") not in args


def test_logins_inside_a_workspace_are_covered(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    for name, at in (("codex_home", ws / "codex"), ("homelab_full_ssh", ws / "full"), ("tmux_socket", ws / "tmux.sock")):
        at.mkdir() if name != "tmux_socket" else at.touch()
        monkeypatch.setattr(settings, name, at if name != "tmux_socket" else str(at))
    box, _ = manager_box.make(d, r.base)
    assert [sees(box, ws / p) for p in ("codex/auth.json", "full/config", "tmux.sock")] == ["hidden"] * 3


def test_rules_kept_in_the_context_folder_stay_read_only(place):
    d, r, fake, notes, home, ws, data = place
    (ws / "CLAUDE.md").unlink()
    (ws / "context" / "rules.md").write_text("rules")
    (ws / "CLAUDE.md").symlink_to(ws / "context" / "rules.md")
    box, _ = manager_box.make(d, r.base)
    assert sees(box, ws / "context/rules.md") == "read" and sees(box, ws / "context/f.txt") == "write"


def test_the_owner_adds_names_and_paths_to_hide(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    (ws / "app" / "tokens.txt").write_text("SECRET")
    monkeypatch.setenv("SIDUS_MANAGER_HIDE", f"tokens.*:{ws}/app/conf")
    box, _ = manager_box.make(d, r.base)
    assert sees(box, ws / "app/tokens.txt") == sees(box, ws / "app/conf/f.txt") == "hidden"


def test_links_left_in_its_home_are_removed(place):
    d, r, fake, notes, home, ws, data = place
    mh = data / "manager-home"
    (mh / ".claude").mkdir(parents=True)
    (mh / ".ssh").symlink_to(home / "lab-full")
    (mh / ".claude" / "projects").symlink_to("/etc")
    manager_box.make(d, r.base)
    assert not (mh / ".ssh").is_symlink() and not (mh / ".claude" / "projects").is_symlink() and (home / "lab-full").is_dir()


def _no_bwrap(monkeypatch, home, ws):
    monkeypatch.setattr(sandbox, "_ok", False)
    monkeypatch.setenv("SIDUS_BWRAP", "/no/such/bwrap")


def _home_is_workspace(monkeypatch, home, ws):
    monkeypatch.setattr(settings, "workspaces", [str(home)])


def _full_key(monkeypatch, home, ws):
    monkeypatch.setattr(settings, "homelab_ssh", settings.homelab_full_ssh)


def _wide_context(monkeypatch, home, ws):
    monkeypatch.setattr(settings, "context_dir", str(ws))


def _signed_out(monkeypatch, home, ws):
    (home / ".claude" / ".credentials.json").unlink()


@pytest.mark.parametrize("broken, why", [(_no_bwrap, "needs bubblewrap"), (_home_is_workspace, "holds your home folder"),
                                         (_full_key, "folder of its own"), (_wide_context, "writable"),
                                         (_signed_out, "isn't signed in")])
def test_every_way_to_start_fails_closed(place, client, monkeypatch, broken, why):
    d, r, fake, notes, home, ws, data = place
    d.chat_seen(SID)
    broken(monkeypatch, home, ws)
    started = []
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: [])
    monkeypatch.setattr(tmux, "new_session", lambda *a, **kw: started.append(kw))
    monkeypatch.setattr(pmapi, "_last_activity", lambda cid: 1.0)
    x = client.post("/api/pm/session")                                               # opening the chat
    assert x.status_code == 400 and why in x.json()["detail"]
    r._restart({"claude_id": SID, "path": ""}, 1.0, False)                           # the daily new chat
    assert why in d.events()[0]["text"] and "Warning: Polaris's chat didn't start" in notes
    assert r.restore_options({"name": "pm", "claude_id": SID}) is False              # after a reboot
    assert "Warning: Polaris's chat wasn't restored" in notes
    with pytest.raises(ValueError, match=why):                                       # Sessions list, and a message to it
        pmapi.resume_options(SID)
    assert not started and not fake.started


def test_it_cant_be_turned_on_where_it_cant_start(place, client, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    policy.set_settings(d, {"manager_sandbox": False})
    _no_bwrap(monkeypatch, home, ws)
    x = client.put("/api/pm/policy", json={"manager_sandbox": True})
    assert x.status_code == 400 and "apt install bubblewrap" in x.json()["detail"] and not manager_box.wanted(d)


@pytest.mark.parametrize("name", ["manager_sandbox", "merge_sidus", "deploy_direct", "task_limits", "network_limits",
                                  "pm_approves", "pm_hires", "pm_team", "release_agent"])
def test_only_the_web_sign_in_changes_the_settings(place, anon, client, name, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setenv("SIDUS_SANDBOX", "on")   # network_limits needs it
    monkeypatch.setattr(sandbox, "_net_ok", True)
    policy.set_settings(d, {"manager_sandbox": False})
    for file in (pmrunner.manager_token_file(data), pmrunner.pm_token_file(data)):
        bearer = {"X-Sidus": "1", "Authorization": f"Bearer {file.read_text()}"}
        for value in (True, False):
            assert anon.put("/api/pm/policy", json={name: value}, headers=bearer).status_code == 401
        assert anon.get("/api/pm/policy", headers=bearer).status_code == 401
        tools = anon.post("/api/pm/mcp", json={"id": 1, "method": "tools/list"}, headers=bearer).json()["result"]["tools"]
        assert tools and name not in json.dumps(tools)
    assert policy.get_settings(d)[name] is False and policy.DEFAULTS[name] is False
    assert client.put("/api/pm/policy", json={name: True}).json()[name] is True


def test_pm_approves_changes_only_the_brief_wording(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    policy.set_settings(d, {"manager_sandbox": False})
    monkeypatch.setattr(pmrunner.routing, "full_homelab", lambda _: True)
    monkeypatch.setattr(pmrunner, "make_box", lambda *a: None)   # homelab needs the sandbox; only the brief matters here
    t = d.create_task("T", "x", "engineer", str(ws), homelab=True)

    def briefs():
        return (pmrunner.job(t, d.agent("engineer"), d, r.base, data).prompt,
                pmrunner.pm_session_kwargs(d, r.base)["extra_args"][-1])

    worker, pm = briefs()
    assert "a teammate or the project manager can't approve anything." in worker and "Never approve for the owner." in pm
    policy.set_settings(d, {"pm_approves": True})
    on_worker, on_pm = briefs()
    assert "The owner or the project manager may approve" in on_worker and "Only the owner" not in on_worker
    assert "a teammate or a worker can't approve anything." in on_worker
    assert "you may approve it for the owner" in on_pm and "Never approve for the owner." not in on_pm
    policy.set_settings(d, {"pm_approves": False})
    assert briefs() == (worker, pm)


def test_off_means_the_chat_as_before(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setenv("SIDUS_MANAGER_SANDBOX", "off")                               # beats the setting
    assert policy.view(d)["manager_sandbox"] and policy.view(d)["manager_sandbox_off"]
    kw = pmrunner.pm_session_kwargs(d, r.base)
    d.chat_seen(SID)
    assert "box" not in kw and "extra_env" not in kw and pmapi.resume_options(SID) is None
    assert f"mcp__sidus__* Edit(/{ws}/agents/project-manager/handoffs/**)" in kw["extra_args"]
    monkeypatch.delenv("SIDUS_MANAGER_SANDBOX")
    policy.set_settings(d, {"manager_sandbox": False})
    assert pmrunner.pm_session_kwargs(d, r.base) == kw


def test_restore_rotation_and_resume_build_the_same_box(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    d.chat_seen(SID)
    want = [m for m in pmrunner.pm_session_kwargs(d, r.base)["box"].mounts]
    kws = [r.restore_options({"name": "pm", "claude_id": SID})]
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: [])
    kws.append(pmapi.resume_options(SID))
    r._restart({"claude_id": SID, "path": ""}, 1.0, False)
    kws.append(fake.started[-1][1])
    r.d.set_meta("daily_last", None)
    for kw in kws:
        assert kw["name"] == "pm" and kw["box"].mounts == want and kw["extra_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "tok-1"}
    # An earlier chat, or a fork, gets a tab and a state folder of its own, and the same mounts otherwise.
    for kw in (pmapi.resume_options(SID), pmapi.resume_options(SID, fork=True), r.restore_options({"name": "x", "claude_id": SID})):
        assert "name" not in kw and kw["resume"] == SID and kw["box"].state.name != "pm"
        own = lambda ms, box: {m for m in ms if not manager_box._inside(m[1], str(box.state))}  # noqa: E731
        assert own(kw["box"].mounts, kw["box"]) == {m for m in want if "/manager-box/" not in m[1]}
    assert pmapi.resume_options("99999999-2222-3333-4444-555555555555") is None      # somebody else's chat


def test_the_sessions_list_and_a_message_use_the_box(place, client, monkeypatch):
    from types import SimpleNamespace
    from sidus import app as appmod
    d, r, fake, notes, home, ws, data = place
    d.chat_seen(SID)
    s = SimpleNamespace(cwd=str(ws), agent="claude", custom_title="", ai_title="")
    started = []
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: [])
    monkeypatch.setattr(tmux, "new_session", lambda cwd, **kw: started.append((cwd, kw)) or {"name": "pm"})
    monkeypatch.setattr(appmod, "_find", lambda sid: s)
    monkeypatch.setattr(chat, "_find", lambda sid: s)
    assert client.post(f"/api/sessions/{SID}/resume", json={}).status_code == 200
    assert client.post("/api/chat/send", json={"sid": SID, "text": "go on"}).status_code == 200
    assert [(c, kw["resume"], kw["box"].cwd) for c, kw in started] == [(str(ws), SID, str(ws))] * 2
    assert started[1][1]["prompt"] == "go on"


# ---------- restarting the chat ----------

def tab(fake, box="", status="idle"):
    fake.live["pm"] = {"name": "pm", "claude_id": SID, "claude": {"status": status}, "agent": "claude", "exit": None,
                       "launch": {"box": box} if box else {}}


def test_it_restarts_when_idle_after_the_setting_or_the_code_changed(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    now = time.time()
    monkeypatch.setattr(r, "activity", lambda cid: now - 60)
    tab(fake, status="busy")
    r.tick(now)
    assert not fake.started                                                          # not in the middle of a reply
    tab(fake)
    r.tick(now)
    kw = fake.started[0][1]
    assert fake.killed == ["pm"] and kw["resume"] == SID and kw["box"] and "prompt" not in kw
    tab(fake, str(kw["box"].state))
    r.tick(now)
    assert len(fake.started) == 1
    monkeypatch.setattr(manager_box, "_code", lambda: [1, 2])                        # a deploy swapped sidus/
    r.tick(now)
    assert len(fake.started) == 2 and fake.started[1][1]["resume"] == SID
    tab(fake, str(kw["box"].state))
    monkeypatch.setenv("SIDUS_MANAGER_SANDBOX", "off")
    r.tick(now)
    assert len(fake.started) == 3 and "box" not in fake.started[2][1]


def test_it_restarts_with_a_renewed_sign_in(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setattr(r, "activity", lambda cid: 1.0)
    state = str(manager_box.make(d, r.base)[0].state)
    until = manager_box.login_until({"launch": {"box": state}})
    tab(fake, state)
    r.tick(until - 60)
    assert not fake.started                                                          # nothing newer to give it
    creds = home / ".claude" / ".credentials.json"
    creds.write_text(creds.read_text().replace("tok-1", "tok-2").replace(str(json.loads(creds.read_text())["claudeAiOauth"]["expiresAt"]),
                                                                       str((until + 9 * 3600) * 1000)))
    r.tick(until + 5)
    kw = fake.started[0][1]
    assert kw["extra_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "tok-2"} and "ran out" in kw["prompt"]


def test_a_chat_that_works_isnt_closed_for_one_that_cant_start(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setattr(r, "activity", lambda cid: 1.0)
    tab(fake)
    _no_bwrap(monkeypatch, home, ws)
    r.tick()
    r.tick()
    assert not fake.killed and not fake.started and notes.count("Warning: Polaris's chat can't restart") == 1


def test_the_sign_in_is_renewed_for_it_alone(place):
    d, r, fake, notes, home, ws, data = place
    jobs = []
    r.spawn = jobs.append
    until = adapters.get("claude").sign_in()["expiresAt"] / 1000
    login.tick(r, until - 60)
    assert len(jobs) == 1                                                            # though SIDUS_SANDBOX is off
    policy.set_settings(d, {"manager_sandbox": False})
    r.sign_in = login.State()
    login.tick(r, until - 60)
    assert len(jobs) == 1


# ---------- the tab ----------

def test_no_shell_follows_the_box(place):
    d, r, fake, notes, home, ws, data = place
    box, names = manager_box.make(d, r.base)
    command = tmux.claude_command(["--model", "x"], "hello; touch /x", box, names)
    script = (box.state / "start.sh").read_text()
    assert command == f"exec bash {shlex.quote(str(box.state / 'start.sh'))}"
    assert "SHELL:-" not in script and "tok-1" not in script and script.count("bwrap") == 1
    assert script.splitlines()[-1] == "read -r _" and str(data / "asks" / "pm") in script
    assert subprocess.run(["bash", "-n", str(box.state / "start.sh")]).returncode == 0
    assert not manager_box._inside(str(box.state / "start.sh"), str(data / "asks" / "pm")) and sees(box, box.state / "start.sh") == "absent"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux isn't installed")
def test_a_box_that_fails_shows_why_and_leaves_no_shell(place, tmp_path, monkeypatch):
    """In a real tmux, with a stand-in for bwrap that fails."""
    d, r, fake, notes, home, ws, data = place
    bad = tmp_path / "bwrap"
    bad.write_text("#!/bin/sh\necho 'bwrap: no permissions' >&2\nexit 1\n")
    bad.chmod(0o755)
    monkeypatch.setenv("SIDUS_BWRAP", str(bad))
    monkeypatch.setattr(settings, "tmux_socket", str(tmp_path / "t.sock"))
    marker = tmp_path / "ran-outside"

    def pm():
        return next((s for s in tmux.list_sessions() if s["name"] == "pm"), None)

    def until(fn):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if v := fn():
                return v
            time.sleep(0.05)
        raise AssertionError("timed out")
    try:
        tmux.new_session(str(ws), **pmrunner.pm_session_kwargs(d, r.base))
        until(lambda: manager_box.ended(pm()))
        x = pmapi.pm_chat()
        assert x["status"] == "exited" and x["sandboxed"] and "no permissions" in x["question"]
        with pytest.raises(ValueError, match="isn't running"):
            chat.deliver(pm(), "hello")
        tmux.send_text("pm", f"touch {marker}")                                      # typed into what is left
        until(lambda: not pm())
        assert not marker.exists()
    finally:
        tmux.run("kill-server", check=False)


# ---------- questions from the sandbox ----------

@pytest.fixture
def boxed_asks(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    f = asks.boxed_folder()
    f.mkdir(parents=True, exist_ok=True)
    tabs = [{"name": "pm", "claude_id": SID, "launch": {"box": str(data / "pm" / "manager-box" / "pm")}},
            {"name": "hg-x", "claude_id": "other", "launch": {}}]
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: tabs)
    held = []

    def put(name="a" * 32, lock=True, **more):
        a = {"id": name, "pid": 4, "created": 1.0, "session": SID, "event": "PreToolUse", "tool": "AskUserQuestion",
             "input": {"questions": [{"question": "Colour?"}]}, "suggestions": [], "cwd": "/", **more}
        fh = open(f / f"{name}.json", "w")
        json.dump(a, fh)
        fh.flush()
        if lock:
            fcntl.flock(fh, fcntl.LOCK_EX)
            held.append(fh)
        else:
            fh.close()
        return fh
    yield f, put
    for fh in held:
        fh.close()


def test_a_boxed_hook_round_trip(boxed_asks):
    """The real hook. Its pid is made useless, as another pid namespace would."""
    f, _ = boxed_asks
    p = subprocess.Popen([sys.executable, str(asks.HOOK), str(f)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdin.write(json.dumps({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "session_id": SID,
                              "tool_input": {"questions": [{"question": "Colour?"}]}}))
    p.stdin.close()
    end = time.monotonic() + 10
    while not (a := asks.pending().get(SID)) and time.monotonic() < end:
        time.sleep(0.05)
    assert a[0]["kind"] == "question" and a[0]["boxed"]
    asks.answer_question(a[0], {"Colour?": "Blue"})
    assert '"Blue"' in p.stdout.read() and p.wait(10) == 0 and asks.pending() == {} and not list(f.iterdir())


def test_a_dead_boxed_hook_is_dropped(boxed_asks):
    f, put = boxed_asks
    put(lock=False)
    assert asks.pending() == {} and not list(f.iterdir())


def test_the_box_cant_ask_in_another_chat(boxed_asks):
    f, put = boxed_asks
    put(session="other")
    assert list(asks.pending()) == [SID]
    assert not (asks.folder() / f"{'a' * 32}.json").exists()


def test_planted_files_are_refused(boxed_asks, tmp_path):
    f, put = boxed_asks
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"id": "b" * 32, "session": SID}))
    (f / f"{'b' * 32}.json").symlink_to(secret)
    os.mkfifo(f / f"{'c' * 32}.json")                                                # opening it must not wait
    put("d" * 32, id="e" * 32)
    put("f" * 32, created="soon")
    put("9" * 32, input={"questions": ["x"]})
    assert asks.pending() == {} and secret.exists()
    put()
    a = asks.pending()[SID][0]
    victim = tmp_path / "victim"
    victim.write_text("safe")
    for name in (f"{a['id']}.answer-tmp", f"{a['id']}.answer"):
        if name.endswith("tmp"):
            (f / name).symlink_to(victim)
    asks.to_terminal(a)
    assert victim.read_text() == "safe" and (f / f"{a['id']}.answer").read_text() == asks.TERMINAL


def test_a_boxed_question_shows_as_waiting(boxed_asks, monkeypatch):
    f, put = boxed_asks
    put()
    claude = adapters.get("claude")
    monkeypatch.setattr(type(claude), "_live_in_box", staticmethod(lambda s, pid, state, scan: s.update(claude={"status": "busy"})))
    s = {"claude_id": SID, "claude": None, "launch": {"box": "/d/pm/manager-box/pm"}}
    claude.live(s, 1, {})
    assert s["claude"]["status"] == "waiting" and s["asking"]


def test_a_folder_a_pipe_or_junk_in_asks_breaks_nothing(boxed_asks):
    f, put = boxed_asks
    (f / "x.json").mkdir()
    (f / f"{'b' * 32}.json").mkdir()
    os.mkfifo(f / f"{'c' * 32}.json")
    put("d" * 32, created=float("inf"))                    # the chat page couldn't be sent this
    put("e" * 32, tool="\ud800")
    deep = put("f" * 32)
    deep.seek(0)
    deep.write("[" * 200_000)
    deep.flush()
    assert asks.pending() == {}
    put()
    assert [a["id"] for a in asks.pending()[SID]] == ["a" * 32]


def test_a_pipe_for_claudes_config_or_status_doesnt_block(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    (data / "manager-home").mkdir()
    conf = data / "manager-home" / ".claude.json"
    os.mkfifo(conf)
    done = []

    def go():
        box, _ = manager_box.make(d, r.base)
        status = box.state / "claude-sessions"
        proc = type("P", (), {"pid": 1, "name": lambda self: "claude"})()
        monkeypatch.setattr("sidus.pm.adapters.claude.processes", lambda pid, scan: [proc])
        (status / "gone.json").symlink_to("nowhere")
        adapters.get("claude")._live_in_box({}, 1, box.state, {})
        (status / "gone.json").unlink()
        os.mkfifo(status / "1.json")
        adapters.get("claude")._live_in_box({}, 1, box.state, {})
        done.append(True)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(20)
    assert done and conf.is_file() and json.loads(conf.read_text())["hasCompletedOnboarding"]


# ---------- git on what it can write ----------

def plant(folder: Path, ran: Path) -> None:
    """A repository whose checkout runs a command."""
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q", "-b", "main")
    (folder / ".gitattributes").write_text("* filter=x\n")
    (folder / "f").write_text("x\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "x")
    git(folder, "config", "filter.x.smudge", f"touch {ran}; cat")


def test_everything_the_box_can_write_is_off_limits_for_git(place):
    d, r, fake, notes, home, ws, data = place
    box, _ = manager_box.make(d, r.base)
    for path in [str(box.home), *(src for mode, src, _ in box.mounts if mode == "rw")]:
        with pytest.raises(worktrees.GitError, match="doesn't run git"):
            worktrees.trusted(path)


@pytest.mark.parametrize("where", ["context/evil", "memory/evil", "agents/project-manager/handoffs/evil"])
def test_a_planted_repository_never_runs_its_filter(place, tmp_path, where):
    d, r, fake, notes, home, ws, data = place
    ran, evil = tmp_path / "ran", ws / where
    plant(evil, ran)
    git(evil, "worktree", "add", "-q", "--detach", str(tmp_path / "proof"))
    assert ran.exists()                                    # the trap works
    ran.unlink()
    (evil / "sub").mkdir()
    (ws / "context" / "link").symlink_to(evil)
    pm = Server("manager", d)
    for folder in (evil, evil / "sub", ws / "context" / "link"):
        with pytest.raises(ValueError, match="doesn't run git"):
            pm.t_delegate("T", "g", str(folder), why="w", worker="engineer")
        with pytest.raises(ValueError, match="doesn't run git"):
            pmapi.create_task("T", "b", "engineer", str(folder), [], kind="code")
        with pytest.raises(ValueError, match="doesn't run git"):
            scheduled._clean(d, {"name": "s", "title": "", "grp": "", "owner": "engineer", "mode": "agent", "schedule": "",
                                 "brief": "b", "command": "", "cwd": str(folder), "kind": "code", "minutes": 0, "token_budget": 0})
        assert worktrees.repo_of(str(folder)) is None
    with pytest.raises(worktrees.GitError):
        worktrees.export(str(evil), "HEAD", "f", tmp_path / "out")

    # Made before the folder was a repository, or before this check: a first run, a retry, and one after another task.
    old = d.create_task("Old", "b", "engineer", str(evil), kind="code")
    d.set_task(old["id"], status="done", collected=1, branch="main", repo=str(evil), base="main", merge="proposed")
    first = d.create_task("First", "b", "engineer", str(evil), kind="code")
    again = {**d.create_task("Again", "b", "engineer", str(evil), kind="code"), "retry_of": old["id"]}
    after = d.create_task("After", "b", "engineer", str(evil), [old["id"]], kind="code")
    for t in (first, again, after):
        with pytest.raises(worktrees.GitError):
            r._place(t)
    look = d.create_task("Look", "b", "engineer", str(evil), [old["id"]], kind="read")
    assert not r._place(look)["worktree"]                  # a read task works in the folder, without its history
    with pytest.raises(worktrees.GitError):
        worktrees.merge(d.task(old["id"]))
    assert not ran.exists()


def test_a_scheduled_run_on_a_planted_repository_fails(place, tmp_path):
    d, r, fake, notes, home, ws, data = place
    ran, evil = tmp_path / "ran", ws / "context" / "later"
    d.update_agent("engineer", {"enabled": True, "auto": "auto"})
    evil.mkdir()
    out = scheduled._run(d, {"name": "nightly", "title": "Nightly", "brief": "b", "owner": "engineer", "cwd": str(evil),
                             "mode": "agent", "kind": "code", "minutes": 5, "token_budget": 5000}, manual=True)
    plant(evil, ran)                                       # after the schedule was saved
    d.set_task(out["task"], status="queued")
    r._start_queued({}, time.time())
    t = d.task(out["task"])
    assert t["status"] == "failed" and "doesn't run git" in t["result"] and not ran.exists() and not fake.started


def test_a_repository_that_leads_into_a_planted_one_is_refused(place, tmp_path):
    d, r, fake, notes, home, ws, data = place
    evil = ws / "context" / "evil"
    plant(evil, tmp_path / "ran")
    (ws / "file").mkdir()
    (ws / "file" / ".git").write_text(f"gitdir: {evil}/.git\n")
    (ws / "link").mkdir()
    (ws / "link" / ".git").symlink_to(evil / ".git")
    (ws / "common" / ".git").mkdir(parents=True)
    (ws / "common" / ".git" / "commondir").write_text("../../context/evil/.git\n")
    git(evil, "worktree", "add", "-q", "--detach", str(ws / "linked"))
    shutil.copytree(ws / "app" / ".git", ws / "conf" / ".git")
    (ws / "conf" / ".git" / "config").unlink()
    (ws / "conf" / ".git" / "config").symlink_to(evil / ".git" / "config")
    for name in ("file", "link", "common", "linked", "conf"):
        (ws / name / "sub").mkdir()
        for folder in (ws / name, ws / name / "sub"):
            with pytest.raises(worktrees.GitError, match="doesn't run git"):
                worktrees.need_repo(str(folder))
    with pytest.raises(worktrees.GitError):
        worktrees.git("status", cwd=ws / "app", env={"GIT_DIR": str(evil / ".git")})
    assert worktrees.repo_of(str(ws / "app")).top == os.path.realpath(ws / "app")


# ---------- files it can write, opened by Sidus ----------

def test_links_out_of_the_notes_and_context_are_refused(place, client):
    d, r, fake, notes, home, ws, data = place
    folder = pmrunner.handoff_dir(r.base, d.pm())
    folder.mkdir(parents=True, exist_ok=True)
    secret = data / "manager-secret"
    secret.write_text("SECRET")
    (folder / "2026-12-23-0400.md").symlink_to(secret)
    assert pmrunner.read_note(folder / "2026-12-23-0400.md") is None
    assert "SECRET" not in pmrunner.pm_session_kwargs(d, r.base)["extra_args"][-1]
    d.chat_seen(SID)
    d.end_chat(SID, 2.0, str(folder / "2026-12-23-0400.md"), None)
    assert client.get(f"/api/pm/chats/{SID}").json()["note"] is None
    os.mkfifo(folder / "2026-12-23-0500.md")
    assert pmrunner.read_note(folder / "2026-12-23-0500.md") is None
    (folder / "2026-12-23-0600.md").write_text("Task 7 is open")
    assert "Task 7 is open" in pmrunner.pm_session_kwargs(d, r.base)["extra_args"][-1]

    out, inside = ws / "context" / "out.md", ws / "context" / "in.md"
    out.symlink_to(secret)
    (ws / "context" / "real.md").write_text("fine")
    inside.symlink_to(ws / "context" / "real.md")
    assert client.get("/api/context/file", params={"name": "out.md"}).status_code == 403
    assert client.put("/api/context/file", params={"name": "out.md"}, json={"text": "x", "base_hash": ""}).status_code == 403
    assert client.get("/api/context/file", params={"name": "in.md"}).json()["text"] == "fine"
    with pytest.raises(PermissionError):
        safe_open.open_in(ws / "context", out)
    with pytest.raises(Exception, match="outside|Outside"):   # swapped after its name was checked
        context._read(str(out))
    assert secret.read_text() == "SECRET"


def test_a_deeply_nested_ask_doesnt_break_the_chat(boxed_asks, client):
    f, put = boxed_asks
    deep = {}
    for _ in range(2000):
        deep = {"a": deep}
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(20_000)   # so that writing it works here
    try:
        put("b" * 32, input=deep)
        put("c" * 32, suggestions=[0] * 20_000)   # too many values
    finally:
        sys.setrecursionlimit(limit)
    put()
    r = client.get("/api/pm/chat")
    assert r.status_code == 200 and [a["id"] for a in r.json()["asks"]] == ["a" * 32]
    assert [a["id"] for a in asks.pending()[SID]] == ["a" * 32]


# ---------- in a real bubblewrap ----------

def test_the_real_box(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setattr(sandbox, "_ok", False)
    if why := sandbox.broken():
        pytest.skip(why)
    manager = pmrunner.manager_token_file(data)
    box, names = manager_box.make(d, r.base)
    script = f"""
        cat {ws}/app/code.py && echo READ-PROJECT; echo x > {ws}/app/code.py || echo RO-PROJECT
        git -C {ws}/app status >/dev/null && echo READ-GIT; touch {ws}/app/.git/x || echo RO-GIT
        echo x > {ws}/context/new.md && echo RW-CONTEXT; touch {ws}/context/.git/x || echo RO-CONTEXT-GIT
        echo x > {ws}/memory/new.md && echo RW-MEMORY; touch {ws}/memory/deep/.git/x || echo RO-MEMORY-GIT
        echo x > {ws}/agents/project-manager/handoffs/n.md && echo RW-NOTES
        echo x > {ws}/agents/engineer/SOUL.md || echo RO-SOUL; echo x > {ws}/CLAUDE.md || echo RO-RULES
        cat {ws}/app/.env {ws}/app/upload.jks {ws}/context/.env
        cat {data}/pm-token >/dev/null && echo READ-TOKEN; echo x > {data}/pm-token || echo RO-TOKEN
        cat {manager} {data}/pm.db || echo NO-DATA; ls {data}/asks; touch {data}/asks/pm/x && echo RW-ASKS
        cat {data}/worktrees/task-1/f.txt && echo READ-TREES; touch {data}/worktrees/x || echo RO-TREES
        cat ~/.ssh/config && echo READ-KEY; ls ~/.codex ~/.config || echo NO-LOGINS; echo x > ~/mine && echo RW-HOME
        ls /mnt /run/systemd || echo NO-HOST; echo token=$CLAUDE_CODE_OAUTH_TOKEN"""
    p = subprocess.run(["bash", "-c", f"{box.prefix(names)} bash -c {shlex.quote(script)}"], capture_output=True, text=True,
                       timeout=30, env={**os.environ, "TERM": "xterm", **names})
    out = p.stdout
    for word in re.findall(r"echo ((?:READ|RO|RW|NO)-[A-Z-]+)", script):
        assert word in out, (word, out, p.stderr)
    assert "SECRET" not in out and "token=tok-1" in out and (data / "manager-home" / "mine").exists()
