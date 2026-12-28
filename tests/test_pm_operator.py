"""The operator: who can make one, who can give it tasks, how it runs and how it is stopped."""
import datetime as dt
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus.agents import cron
from sidus.config import settings
from sidus.pm import api as pmapi, db as pmdb, hires, routing, sandbox, scheduled, threads
from sidus.pm import runner as pmrunner
from sidus.pm.mcp import MANAGER_TOOLS, Server
from sidus.pm.runner import Runner
from test_pm_runner import FakeTmux

GOAL = dict(title="Install jq", goal="apt install jq", folder=str(WORKSPACE), criteria=["jq runs"], difficulty="normal",
            why="missing", operator=True)


@pytest.fixture
def env(tmp_path, monkeypatch):
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.setattr(sandbox, "host_problem", lambda: None)
    monkeypatch.setattr(sandbox, "enabled", lambda: True)   # conftest turns it off; an operator needs it on
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    claude = tmp_path / "claude"
    claude.mkdir()
    monkeypatch.setattr(settings, "claude_dir", claude)
    (claude / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "tok-1", "refreshToken": "REFRESH", "expiresAt": (time.time() + 9999) * 1000}}))
    fake, told = FakeTmux(), []
    r = Runner(d, tmp_path / "agents", tmp_path / "data", claude_pct=lambda: 99.0, new_session=fake.new_session,
               list_sessions=fake.list_sessions, send_text=fake.send_text, paste=fake.paste, kill=fake.kill,
               timeout=lambda: 3600, notify=lambda t, b: told.append((t, b)))
    return d, r, fake, told


def on(d):
    """Turned on, and set by the owner to start without asking."""
    return d.update_agent("operator", {"enabled": True, "auto": "auto"}, owner=True)


def polaris(d):
    return Server("manager", d, workspaces=[str(WORKSPACE)], pm_chat=True)


def worker(d, agent="engineer", **kw):
    t = d.create_task("Build", "Do it.", agent, str(WORKSPACE), **kw)
    return d.set_task(t["id"], status="running", session=f"task-{t['id']}", started=time.time(),
                      token=hashlib.sha256(b"worker").hexdigest())


def operator_tasks(d):
    return d.q("SELECT * FROM tasks WHERE operator=1 OR agent='operator'")


# ---------- off by default, asks by default ----------

def test_off_until_the_owner_turns_it_on(env, client):
    d, *_ = env
    a = d.agent("operator")
    assert a["operator"] and not a["enabled"] and not a["homelab"]
    assert [x["id"] for x in d.agents() if x["operator"]] == ["operator"]
    with pytest.raises(ValueError, match="No operator is turned on"):
        polaris(d).call("delegate", GOAL)
    with pytest.raises(ValueError, match="Only the owner"):
        d.update_agent("operator", {"enabled": True})
    assert client.patch("/api/pm/agents/operator", json={"enabled": True}).json()["enabled"] == 1


def test_manager_task_waits_for_the_owner_on_a_fresh_install(env):
    d, r, fake, told = env
    d.update_agent("operator", {"enabled": True}, owner=True)
    t = d.task(polaris(d).call("delegate", GOAL)["task"])
    r.tick()
    assert d.task(t["id"])["status"] != "running" and not d.task(t["id"])["approved"] and not fake.started


def test_manager_task_starts_without_approval_once_the_owner_allows_it(env):
    d, r, fake, told = env
    on(d)
    out = polaris(d).call("delegate", GOAL)
    t = d.task(out["task"])
    assert (t["agent"], t["operator"], t["kind"]) == ("operator", 1, "read")
    r.tick()                                                       # Claude usage at 99% makes no difference
    t = d.task(t["id"])
    assert t["status"] == "running" and not t["approved"] and not told
    cwd, kw = fake.started[0]
    assert isinstance(kw["box"], sandbox.Host) and cwd == str(pmrunner.worker_home(r.data_dir, "operator").resolve())
    assert kw["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-1"
    assert "as root" in kw["prompt"] and "Teammates" not in kw["prompt"]
    assert "Change only this machine" in kw["extra_args"][-1]


def test_owner_task_through_the_api(env, client):
    d, *_ = env
    body = dict(title="T", brief="b", agent="operator", cwd=str(WORKSPACE), operator=True)
    assert "turned off" in client.post("/api/pm/tasks", json=body).json()["detail"]
    on(d)
    assert client.post("/api/pm/tasks", json=body).json()["operator"] == 1


def test_added_once_to_an_existing_team(tmp_path):
    path = tmp_path / "pm.db"
    pmdb.DB(path).con.close()
    con = sqlite3.connect(path)
    con.execute("DELETE FROM agents WHERE id='operator'")
    con.execute("ALTER TABLE agents DROP COLUMN operator")
    con.execute("ALTER TABLE tasks DROP COLUMN operator")
    con.commit()
    con.close()
    d = pmdb.DB(path)
    a = d.agent("operator")
    assert a["operator"] and not a["enabled"] and a["auto"] == "ask" and sum(x["operator"] for x in d.agents()) == 1
    d.delete_agent("operator")
    assert not pmdb.DB(path).agent("operator")                     # removed stays removed


# ---------- who can't give it tasks ----------

def test_other_managers_cannot(env):
    """The name in the header is only a claim: the manager token doesn't get operator tasks, whoever it says it is."""
    d, *_ = env
    on(d)
    known = pmrunner.manager_token_file(settings.data_dir).read_text()
    pm = pmrunner.pm_token_file(settings.data_dir).read_text()
    assert known != pm
    for who in ("pm", "my laptop"):
        with pytest.raises(ValueError, match="project manager's own chat"):
            pmapi.mcp_server(known, who).call("delegate", GOAL)
    assert not operator_tasks(d)
    assert pmapi.mcp_server(pm, "x").call("delegate", GOAL)["worker"] == "operator"
    mcp = json.loads(pmrunner.pm_session_kwargs(d, settings.data_dir)["extra_args"][1])["mcpServers"]["sidus"]
    assert mcp["env"]["SIDUS_TOKEN_FILE"].endswith("pm-token")


def test_worker_cannot(env, anon):
    d, *_ = env
    on(d)
    for t in (worker(d), worker(d, "project-manager", allow_pm=True)):
        s = Server("worker", d, t["id"], workspaces=[str(WORKSPACE)])
        with pytest.raises(ValueError, match="Unknown tool"):
            s.call("delegate", GOAL)
        with pytest.raises(ValueError, match="only takes operator tasks"):
            s.call("ask_member", {"to": "Antares", "question": "Install jq?"})
        with pytest.raises(ValueError, match="only takes operator tasks"):
            s.call("ask_member", {"to": "operator", "question": "Install jq?", "difficulty": "easy"})
    tokens = ["worker", *(f(settings.data_dir).read_text() for f in (pmrunner.manager_token_file, pmrunner.pm_token_file))]
    for token in tokens:                                           # tokens are for the tools, not for the owner's routes
        h = {"Authorization": f"Bearer {token}", "X-Sidus": "1"}
        assert anon.post("/api/pm/tasks", json=dict(title="T", brief="b", agent="operator", cwd=str(WORKSPACE), operator=True),
                         headers=h).status_code == 401
        assert anon.patch("/api/pm/agents/engineer", json={"operator": True}, headers=h).status_code == 401
        assert anon.patch("/api/pm/agents/operator", json={"enabled": True}, headers=h).status_code == 401
        assert anon.post("/api/agents/tasks", json={"title": "x", "owner": "operator"}, headers=h).status_code == 401
    assert not operator_tasks(d)


def test_threads_reviews_and_schedules_cannot(env):
    d, *_ = env
    on(d)
    for more in (dict(manager="thread"), dict(thread=1), dict(manager="schedule"), dict(manager="my laptop"), dict(review_of=1)):
        with pytest.raises(ValueError, match="Only the project manager or the owner"):
            d.create_task("T", "b", "operator", str(WORKSPACE), operator=True, **more)
        with pytest.raises(ValueError, match="only takes operator tasks"):
            d.create_task("T", "b", "operator", str(WORKSPACE), **more)
    with pytest.raises(ValueError, match="only takes operator tasks"):
        threads.ask(d, "project-manager", None, "Antares", "Install jq?", folder=str(WORKSPACE))
    assert not operator_tasks(d)


def test_no_schedule_for_it(env, monkeypatch):
    d, r, fake, _ = env
    on(d)
    monkeypatch.setattr(cron, "jobs", lambda max_age=0: [])
    fields = dict(title="Nightly", schedule="* * * * *", brief="b", command="true", cwd=str(WORKSPACE))
    for mode in ("agent", "script"):
        with pytest.raises(ValueError, match="can't own scheduled tasks"):
            scheduled.create(d, "op-nightly", dict(fields, mode=mode, owner="operator"))
    scheduled.create(d, "op-nightly", dict(fields, mode="agent", owner="engineer"))
    with pytest.raises(ValueError, match="can't own scheduled tasks"):
        scheduled.update(d, "op-nightly", {"owner": "operator"})
    d.x("UPDATE schedules SET owner='operator' WHERE name='op-nightly'")          # a template that got there anyway
    with pytest.raises(ValueError, match="only takes operator tasks"):
        scheduled.run(d, scheduled.get(d, "op-nightly"))
    scheduled.tick(d, (dt.datetime.now() + dt.timedelta(minutes=5)).timestamp())
    assert not operator_tasks(d) and not fake.started


# ---------- who can't get the ability ----------

def test_hire_cannot_be_an_operator(env, client, monkeypatch):
    d, *_ = env
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    Server("worker", d, worker(d)["id"], workspaces=[str(WORKSPACE)]).call("request_hire", dict(
        role="Operator", why="w", workload="w", suggested_model_tier="plan", operator=True))
    out = polaris(d).call("review_hire", {"id": 1, "verdict": "forward", "notes": "ok", "proposed_config": {"operator": True}})
    assert "Ignored: operator" in out
    assert "Can't set operator" in client.post("/api/pm/hires/1/approve", json={"edits": {"operator": True}}).json()["detail"]
    assert client.post("/api/pm/hires/1/approve", json={"enable_now": True}).status_code == 200
    made = d.agent(hires.get(d, 1)["agent"])
    assert made["id"] == "operator-2" and not made["operator"]
    with pytest.raises(ValueError, match="isn't an operator"):
        d.create_task("T", "b", made["id"], made["folders"][0], operator=True)


def test_only_the_owner_grants_it(env, client):
    d, *_ = env
    for f in (lambda: d.update_agent("engineer", {"operator": True}), lambda: d.add_agent("nova", {"operator": True})):
        with pytest.raises(ValueError, match="Only the owner"):
            f()
    assert not any("operator" in json.dumps(t["inputSchema"]) for t in MANAGER_TOOLS if t["name"] != "delegate")
    patch = lambda agent, **kw: client.patch(f"/api/pm/agents/{agent}", json=kw)  # noqa: E731
    assert "homelab" in patch("engineer", operator=True).json()["detail"]
    assert "Claude Code" in patch("refactorer", operator=True).json()["detail"]
    assert "project manager" in patch("project-manager", operator=True).json()["detail"]
    assert "homelab" in patch("operator", homelab=True).json()["detail"]
    a = patch("engineer", operator=True, homelab=False).json()
    assert a["operator"] and a["fallback"] == []
    worker(d, "reviewer")
    assert "open tasks" in patch("reviewer", operator=True).json()["detail"]


# ---------- only its own work, and nobody else does that ----------

def test_only_operator_tasks_and_no_successor(env, client):
    d, r, fake, _ = env
    on(d)
    spec = {"cwd": str(WORKSPACE), "difficulty": "normal", "private": None}
    assert routing.unfit(d.agent("operator"), spec) == "only takes operator tasks"
    assert routing.unfit(d.agent("engineer"), dict(spec, operator=True)) == "isn't an operator"
    with pytest.raises(ValueError):
        polaris(d).call("delegate", dict(GOAL, worker="engineer"))
    with pytest.raises(ValueError):
        polaris(d).call("delegate", dict(GOAL, operator=False, kind="read", worker="operator"))
    t = d.create_task("T", "b", "operator", str(WORKSPACE), operator=True)
    d.x("UPDATE agents SET fallback='[\"engineer\"]' WHERE id='operator'")
    d.x("UPDATE agents SET fallback='[\"operator\"]' WHERE id='engineer'")
    assert routing.successor(d, t, time.time()) is None
    assert routing.successor(d, d.create_task("T", "b", "engineer", str(WORKSPACE)), time.time()) is None
    d.set_task(t["id"], status="needs_ok")
    r1 = client.post(f"/api/pm/tasks/{t['id']}/approve", json={"agent": "engineer"})
    assert r1.status_code == 400 and "isn't an operator" in r1.json()["detail"]
    assert {x["name"] for x in Server("worker", d, t["id"]).tools()} == {"finish"}


def test_checked_again_when_it_starts(env):
    d, r, fake, _ = env
    on(d)
    t = polaris(d).call("delegate", GOAL)["task"]
    d.x("UPDATE agents SET operator=0 WHERE id='operator'")
    r.tick()
    assert d.task(t)["status"] == "failed" and not fake.started
    d.x("UPDATE agents SET operator=1, enabled=0 WHERE id='operator'")
    t = d.set_task(t, status="running")
    assert r.restore_options({"name": "x", "claude_id": "c"}) is None
    d.set_task(t["id"], conversation="c")
    assert r.restore_options({"name": "x", "claude_id": "c"}) is False             # turned off before a reboot


def test_no_start_without_the_covers(env, monkeypatch):
    d, r, fake, told = env
    on(d)
    monkeypatch.setattr(sandbox, "host_problem", lambda: "can't hide")
    t = polaris(d).call("delegate", GOAL)["task"]
    r.tick()
    assert "can't hide" in d.task(t)["result"] and not fake.started
    r.tick()
    assert [x[0] for x in told] == ["Operator task failed"]


def test_no_start_with_the_sandbox_off(env, monkeypatch):
    d, r, fake, _ = env
    on(d)
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    t = polaris(d).call("delegate", GOAL)["task"]
    r.tick()
    assert d.task(t)["status"] == "failed" and "sandbox is off" in d.task(t)["result"] and not fake.started


# ---------- stopping and hearing about it ----------

def test_tab_closed_once_finished(env):
    d, r, fake, _ = env
    on(d)
    t = polaris(d).call("delegate", GOAL)["task"]
    r.tick()
    Server("worker", d, t).call("finish", {"summary": "Done."})
    r.tick()
    assert f"task-{t}" in fake.live                                 # a moment to end its turn
    fake.live[f"task-{t}"]["claude"]["status"] = "idle"
    r.tick()
    assert fake.killed == [f"task-{t}"] and not fake.live and d.task(t)["collected"]


@pytest.mark.parametrize("how", ["stop all", "turn off"])
def test_leftover_and_running_tabs_closed(env, client, monkeypatch, how):
    d, r, fake, _ = env
    monkeypatch.setattr(pmapi, "_runner", r)
    on(d)
    done, running = (polaris(d).call("delegate", GOAL)["task"] for _ in range(2))
    d.update_agent("operator", {"max_tasks": 2}, owner=True)
    r.tick()
    d.set_task(done, status="done", finished=time.time(), collected=time.time())   # its tab was left open
    assert len(fake.live) == 2
    if how == "stop all":
        client.post("/api/pm/stop-all")
    else:
        assert client.patch("/api/pm/agents/operator", json={"enabled": False}).status_code == 200
    assert not fake.live and sorted(fake.killed) == sorted([f"task-{done}", f"task-{running}"])
    assert (d.task(done)["status"], d.task(running)["status"]) == ("done", "cancelled")


def test_stop_all_cancels_a_running_one(env, client, monkeypatch):
    d, r, fake, told = env
    monkeypatch.setattr(pmapi, "_runner", r)
    on(d)
    t = polaris(d).call("delegate", GOAL)["task"]
    waits = polaris(d).call("delegate", GOAL)["task"]
    r.tick()
    assert d.task(t)["status"] == "running" and f"task-{t}" in fake.live
    assert client.post("/api/pm/stop-all").json() == {"stopped": 2}
    assert d.task(t)["status"] == d.task(waits)["status"] == "cancelled"
    assert fake.killed == [f"task-{t}"] and not fake.live
    polaris(d).call("delegate", GOAL)
    r.tick()
    assert len(fake.started) == 1                                  # nothing new until the owner resumes
    assert [x[0] for x in told] == ["Operator task cancelled"]     # not for the one that never ran


def test_owner_sees_and_hears_the_result(env, client):
    d, r, fake, told = env
    on(d)
    t = polaris(d).call("delegate", GOAL)["task"]
    r.tick()
    assert d.q("SELECT home FROM call_sources WHERE task=?", (t,))[0]["home"].endswith("worker-homes/operator")
    s = Server("worker", d, t)
    s.call("finish", {"summary": "Installed jq 1.7."})
    fake.live[f"task-{t}"]["claude"]["status"] = "idle"
    r.tick()
    r.tick()
    assert len(told) == 1 and told[0][0] == "Operator task done" and "Installed jq 1.7." in told[0][1]
    seen = client.get(f"/api/pm/tasks/{t}").json()
    assert (seen["brief"], seen["result"], seen["operator"]) == ("apt install jq", "Installed jq 1.7.", 1)
    assert client.get(f"/api/pm/tasks/{t}/calls").json()["recorded"]
    d.set_task(t, status="failed")
    again = client.post(f"/api/pm/tasks/{t}/retry")
    assert pmapi.runner().d is d and again.json()["operator"] == 1


# ---------- what is covered ----------

def test_covers_logins_and_data(env, tmp_path, monkeypatch):
    d, r, *_ = env
    home = tmp_path / "home"
    for p in (".ssh", ".config/gh"):
        (home / p).mkdir(parents=True)
    (home / ".git-credentials").touch()
    monkeypatch.setattr(pmrunner.Path, "home", lambda: home)
    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    for k in ("GH_CONFIG_DIR", "XDG_CONFIG_HOME"):   # either moves gh's folder out of the fake home; CI sets the latter
        monkeypatch.delenv(k, raising=False)
    for k in ("homelab_ssh", "homelab_full_ssh"):   # not the real ones on the machine running the tests
        monkeypatch.setattr(pmrunner.settings, k, home / k)
    on(d)
    box = pmrunner.operator_box({"id": 1}, d.agent("operator"), r.data_dir)
    data = r.data_dir.resolve()
    assert [m[2] for m in box.mounts] == [str(home / ".ssh"), str(home / ".config/gh"), str(home / ".git-credentials"), str(data)]
    text = box.prefix(["CLAUDE_CODE_OAUTH_TOKEN"])
    assert text.startswith("env -i ") and "GH_TOKEN" not in text and "ghp_secret" not in text
    assert f"HOME={box.home}" in text and text.endswith(" --")
    assert box.script().index("exec 9<") < box.script().index(f"mount -t tmpfs -o size=1m,mode=700 tmpfs {data}")


def test_covers_for_real(tmp_path, monkeypatch):
    """Needs root with mount rights; skipped elsewhere, such as in a worker's sandbox."""
    if p := sandbox.host_problem():
        pytest.skip(p)
    home, data = tmp_path / "home", tmp_path / "home" / "data"
    for p in (home / ".ssh", data, home / "logs"):
        p.mkdir(parents=True)
    (home / ".ssh" / "id").write_text("KEY")
    (home / ".git-credentials").write_text("CRED")
    (data / "pm.db").write_text("DB")
    monkeypatch.setattr(pmrunner.Path, "home", lambda: home)
    monkeypatch.setattr(sandbox, "enabled", lambda: True)   # conftest turns it off
    box = pmrunner.operator_box({"id": 1}, {"id": "operator", "nick": "A", "operator": 1, "enabled": 1}, data)
    box.rw(home / "logs", f"{box.inner_home}/logs")
    script = f"""cat {home}/.ssh/id {home}/.git-credentials {data}/pm.db; echo x > {data}/pm.db || echo RO
        echo log > ~/logs/a; echo mine > ~/mine; echo sys > {tmp_path}/system; echo "$1" """
    r = subprocess.run(["bash", "-c", f"{box.prefix()} bash -c {shlex.quote(script)} x 'a b'"], capture_output=True, text=True,
                       env={**os.environ, "TERM": "xterm"}, timeout=30)
    assert r.stdout == "RO\na b\n", r.stderr
    assert ((home / "logs" / "a").read_text(), (box.home / "mine").read_text(), (tmp_path / "system").read_text()) \
        == ("log\n", "mine\n", "sys\n")
    assert (data / "pm.db").read_text() == "DB" and str(tmp_path) not in Path("/proc/mounts").read_text()
