import json

import pytest

from sidus.pm import db as pmdb
from sidus.pm import runner as pmrunner
from conftest import WORKSPACE


class FakeTmux:
    def __init__(self):
        self.live, self.started, self.sent = {}, [], []

    def new_session(self, cwd, **kw):
        self.started.append((cwd, kw))
        self.live[kw["name"]] = {"name": kw["name"], "claude": {"status": "busy"}}
        return {"name": kw["name"], "claude_id": "c-" + kw["name"]}

    def list_sessions(self):
        return list(self.live.values())

    def send_text(self, name, text):
        self.sent.append((name, text))


@pytest.fixture
def env(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    fake = FakeTmux()
    pct = {"v": 20.0}
    notes = []
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", claude_pct=lambda: pct["v"],
                        notify=lambda t, b: notes.append(t), new_session=fake.new_session,
                        list_sessions=fake.list_sessions, send_text=fake.send_text)
    return d, r, fake, pct, notes


def test_pipeline_with_approval_and_report(env):
    d, r, fake, pct, notes = env
    a = d.create_task("Build it", "Do the thing.", "principal-engineer", str(WORKSPACE))
    b = d.create_task("Review it", "Check the thing.", "reviewer", str(WORKSPACE), after=[a["id"]])
    r.tick()
    assert d.task(a["id"])["status"] == "running"          # Sirius auto-starts under 60%
    assert d.task(b["id"])["status"] == "waiting"
    cwd, kw = fake.started[0]
    assert kw["name"] == f"task-{a['id']}" and kw["agent"] == "claude" and kw["permission_mode"] == "bypassPermissions"
    mcp = json.loads(kw["extra_args"][1])["mcpServers"]["sidus"]
    assert mcp["args"][-1] == "worker" and mcp["env"]["SIDUS_TASK_ID"] == str(a["id"])
    assert kw["extra_args"][3].startswith("# Sirius")       # soul file appended to the system prompt
    assert (r.base / "principal-engineer" / "SOUL.md").exists()
    assert d.get_meta("claude_pct") == 20.0
    d.set_task(a["id"], status="done", result="Built and tested.", finished=1)
    r.tick()
    assert d.task(b["id"])["status"] == "needs_ok" and notes == ["Vega needs your OK"]
    assert fake.sent == []                                  # no PM tab yet
    fake.live["pm"] = {"name": "pm", "claude": {"status": "busy"}}
    r.tick()
    assert fake.sent == []                                  # PM busy: wait
    fake.live["pm"]["claude"]["status"] = "idle"
    r.tick()
    assert fake.sent[0][0] == "pm" and f"Task #{a['id']} \"Build it\" is done (Sirius" in fake.sent[0][1]
    r.tick()
    assert len(fake.sent) == 1                              # reported once


def test_over_limit_principal_needs_ok(env):
    d, r, fake, pct, notes = env
    pct["v"] = 75.0
    t = d.create_task("Big change", "Refactor.", "principal-engineer", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] == "needs_ok" and not fake.started


def test_failed_dependency_and_closed_tab(env):
    d, r, fake, pct, notes = env
    a = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    b = d.create_task("B", "b", "principal-engineer", str(WORKSPACE), after=[a["id"]])
    r.tick()
    del fake.live[f"task-{a['id']}"]
    r.tick(now=d.task(a["id"])["started"] + 1000)
    assert d.task(a["id"])["status"] == "failed" and "tab closed" in d.task(a["id"])["result"]
    r.tick()
    assert d.task(b["id"])["status"] == "failed" and "didn't finish" in d.task(b["id"])["result"]


def test_one_task_at_a_time_per_worker(env):
    d, r, fake, pct, notes = env
    d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    d.create_task("B", "b", "principal-engineer", str(WORKSPACE))
    r.tick()
    assert [t["status"] for t in d.tasks()] == ["queued", "running"]


def test_local_worker_without_server_fails_cleanly(env):
    d, r, fake, pct, notes = env
    d.update_agent("local-coder", {"enabled": True, "runtime": "opencode"})
    t = d.create_task("Edit", "e", "local-coder", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] == "failed" and "no model server" in d.task(t["id"])["result"]


def test_opencode_local_config(env, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(pmrunner.local_servers, "get", lambda sid: {"id": sid, "name": "ZOMBIE", "url": "http://zombie:11434", "kind": "ollama"})
    d.update_agent("local-coder", {"enabled": True, "runtime": "opencode", "server": "z1"})
    t = d.create_task("Edit", "e", "local-coder", str(WORKSPACE))
    r.tick()
    kw = fake.started[0][1]
    assert kw["agent"] == "opencode" and kw["model"] == "local/qwen3.5:9b-32k" and kw["extra_args"] == ["--auto"]
    cfg = json.loads(open(kw["extra_env"]["OPENCODE_CONFIG"]).read())
    assert cfg["provider"]["local"]["options"]["baseURL"] == "http://zombie:11434/v1"
    assert cfg["mcp"]["sidus"]["command"][-1] == "worker" and cfg["instructions"][0].endswith("local-coder/SOUL.md")


def test_pm_session_kwargs(env):
    d, r, fake, pct, notes = env
    kw = pmrunner.pm_session_kwargs(d, r.base)
    assert kw["name"] == "pm" and kw["model"] == "sonnet"
    assert json.loads(kw["extra_args"][1])["mcpServers"]["sidus"]["args"][-1] == "pm"


def test_trust_prompt_marks_task_blocked(env):
    d, r, fake, pct, notes = env
    r.capture = lambda name, lines: "Quick safety check: Is this a project you created or one you trust?\n ❯ No, exit"
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    fake.live[f"task-{t['id']}"]["claude"] = None
    r.tick(now=d.task(t["id"])["started"] + 30)
    assert d.task(t["id"])["status"] == "needs_you" and "trust" in d.task(t["id"])["result"]
    assert notes == ["A task is waiting on you"]


def test_idle_worker_nudged_then_blocked(env):
    d, r, fake, pct, notes = env
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    name = f"task-{t['id']}"
    fake.live[name]["claude"] = {"status": "idle"}
    start = d.task(t["id"])["started"]
    r.tick(now=start + 30)
    assert fake.sent == []
    r.tick(now=start + 70)
    assert fake.sent[-1][0] == name and "finish" in fake.sent[-1][1]
    r.tick(now=start + 100)
    assert len(fake.sent) == 1                            # one reminder only
    r.tick(now=start + 70 + pmrunner.IDLE_GIVE_UP + 1)
    assert d.task(t["id"])["status"] == "needs_you"


def test_exited_worker_without_finish(env):
    d, r, fake, pct, notes = env
    r.capture = lambda name, lines: "Edited cli.py\nAll 9 tests pass.\n"
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    fake.live[f"task-{t['id']}"]["claude"] = None
    r.tick(now=d.task(t["id"])["started"] + 30)
    got = d.task(t["id"])
    assert got["status"] == "done" and "without calling finish" in got["result"] and "9 tests pass" in got["result"]
