import json
from pathlib import Path

import pytest

from sidus.pm import db as pmdb
from sidus.pm import runner as pmrunner
from conftest import WORKSPACE


class FakeTmux:
    def __init__(self):
        self.live, self.started, self.sent, self.killed = {}, [], [], []
        self.pasted = []

    def new_session(self, cwd, **kw):
        self.started.append((cwd, kw))
        self.live[kw["name"]] = {"name": kw["name"], "claude": {"status": "busy"}, "agent": kw["agent"], "exit": None}
        return {"name": kw["name"], "claude_id": "c-" + kw["name"]}

    def list_sessions(self):
        return list(self.live.values())

    def send_text(self, name, text):
        self.sent.append((name, text))

    def paste(self, name, text):
        self.pasted.append((name, text))
        self.sent.append((name, text))

    def kill(self, name):
        self.killed.append(name)
        self.live.pop(name, None)


@pytest.fixture
def env(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    fake = FakeTmux()
    pct = {"v": 20.0}
    notes = []
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", claude_pct=lambda: pct["v"],
                        notify=lambda t, b: notes.append(t), new_session=fake.new_session,
                        list_sessions=fake.list_sessions, send_text=fake.send_text, kill=fake.kill,
                        timeout=lambda: 3600)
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
    assert mcp["args"][-1] == "worker" and d.task_by_token(Path(mcp["env"]["SIDUS_TOKEN_FILE"]).read_text())["id"] == a["id"]
    assert kw["extra_args"][-1].startswith("# Sirius")      # soul file appended to the system prompt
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
    d.update_agent("local-coder", {"enabled": True, "fallback": []})
    t = d.create_task("Edit", "e", "local-coder", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] == "failed" and "no model server" in d.task(t["id"])["result"]


def test_opencode_local_config(env, monkeypatch):
    d, r, fake, pct, notes = env
    from sidus.providers import ollama
    monkeypatch.setattr(ollama, "get", lambda sid: {"id": sid, "name": "ZOMBIE", "url": "http://zombie:11434", "kind": "ollama"})
    monkeypatch.setattr(ollama, "probe", lambda *a: {"ok": True, "models": [{"name": "qwen3.5:9b-32k"}]})
    d.update_agent("local-coder", {"enabled": True, "server": "z1"})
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
    assert json.loads(kw["extra_args"][1])["mcpServers"]["sidus"]["args"][-1] == "manager"
    assert kw["extra_args"][::2] == ["--mcp-config", "--allowedTools", "--append-system-prompt"]
    assert len(kw["extra_args"]) == 6 and "extra_env" not in kw      # the worker limits aren't the manager's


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
    d.update_agent("builder", {"adapter": "opencode", "auto": "auto", "enabled": True})
    t = d.create_task("A", "a", "builder", str(WORKSPACE))
    r.tick()
    tab = fake.live[f"task-{t['id']}"]
    tab.update(claude=None)
    r.tick(now=d.task(t["id"])["started"] + 30)
    assert d.task(t["id"])["status"] == "running"         # no exit code yet: still starting
    tab["exit"] = 0
    r.tick(now=d.task(t["id"])["started"] + 35)
    got = d.task(t["id"])
    assert got["status"] == "done" and "without calling finish" in got["result"] and "9 tests pass" in got["result"]


@pytest.mark.parametrize("agent,code", [("opencode", 1), ("claude", 0), ("claude", 1), ("claude", None)])
def test_worker_that_exits_early_failed(env, agent, code):
    d, r, fake, pct, notes = env
    r.capture = lambda name, lines: "Error: 429 rate limit exceeded"
    d.update_agent("builder", {"adapter": agent, "auto": "auto", "enabled": True})
    t = d.create_task("A", "a", "builder", str(WORKSPACE))
    r.tick()
    fake.live[f"task-{t['id']}"].update(claude=None, exit=code)
    r.tick(now=d.task(t["id"])["started"] + 100)
    assert d.task(t["id"])["status"] == "failed" and "429" in d.task(t["id"])["result"]


def test_cancel_closes_the_tab(env):
    d, r, fake, pct, notes = env
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    d.set_task(t["id"], status="cancelled")
    r.tick()
    assert fake.killed == [f"task-{t['id']}"] and d.task(t["id"])["status"] == "cancelled"


def test_cancel_while_the_tab_opens(env):
    d, r, fake, pct, notes = env
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))

    def slow(cwd, **kw):
        out = fake.new_session(cwd, **kw)
        d.set_task(t["id"], status="cancelled")
        return out
    r.new_session = slow
    r.tick()
    r.tick()
    assert d.task(t["id"])["status"] == "cancelled" and fake.killed == [f"task-{t['id']}"]


def test_task_out_of_time(env):
    d, r, fake, pct, notes = env
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    r.tick(now=d.task(t["id"])["started"] + 3500)
    assert d.task(t["id"])["status"] == "running"
    r.tick(now=d.task(t["id"])["started"] + 3700)
    assert d.task(t["id"])["status"] == "failed" and "60 minutes" in d.task(t["id"])["result"]
    assert fake.killed == [f"task-{t['id']}"]


def test_blocked_worker_back_at_work_keeps_its_place(env):
    d, r, fake, pct, notes = env
    a = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    d.set_task(a["id"], status="needs_you")
    b = d.create_task("B", "b", "principal-engineer", str(WORKSPACE))
    r.tick()
    assert d.task(b["id"])["status"] == "queued"
    fake.live[f"task-{a['id']}"]["claude"]["status"] = "idle"
    r.tick()
    assert d.task(b["id"])["status"] == "running"


def test_restore_after_reboot(env):
    d, r, fake, pct, notes = env
    d.chat_seen("pm-chat")
    for item in ({"claude_id": "pm-chat", "name": "hg-pm"}, {"claude_id": "other", "name": "pm"}):
        kw = r.restore_options(item)
        assert kw["name"] == "pm" and kw["resume"] == item["claude_id"] and "--mcp-config" in kw["extra_args"]
    t = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    item = {"claude_id": f"c-task-{t['id']}", "name": f"task-{t['id']}"}
    kw = r.restore_options(item)
    assert kw["name"] == f"task-{t['id']}" and kw["resume"] == item["claude_id"] and "restarted" in kw["prompt"]
    assert kw["permission_mode"] == "bypassPermissions" and "--mcp-config" in kw["extra_args"]
    d.set_task(t["id"], status="done")
    assert r.restore_options(item) is False
    assert r.restore_options({"claude_id": "mine", "name": "hg-x"}) is None


@pytest.fixture
def rot(tmp_path):
    """A runner whose PM chat 'c1' was last active at clock['last']; rotation hour 4."""
    d = pmdb.DB(tmp_path / "pm.db")
    fake = FakeTmux()
    clock = {"last": None}
    killed = []

    def kill(name):
        killed.append(name)
        fake.live.pop(name, None)

    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", new_session=fake.new_session,
                        list_sessions=fake.list_sessions, send_text=fake.send_text, kill=kill, pm_cwd=str(WORKSPACE),
                        activity=lambda cid: clock["last"], title=lambda cid: "Fix the thing", rotate_at=lambda: 4)
    fake.live["pm"] = {"name": "pm", "claude_id": "c1", "claude": {"status": "idle"}}
    return d, r, fake, clock, killed


def _at(day, hour, minute=0):
    import time
    return time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))


def test_daily_rotation_with_handoff_note(rot):
    d, r, fake, clock, killed = rot
    r.tick(now=_at(17, 15))                                   # first seen at 15:00 on the 17th
    clock["last"] = _at(17, 22)
    r.tick(now=_at(17, 23))                                   # same day: nothing
    r.tick(now=_at(18, 3, 59))                                # before 4:00: nothing
    assert fake.sent == [] and not killed
    r.tick(now=_at(18, 4, 5))                                 # after 4:00, quiet since 22:00
    assert "handoff note" in fake.sent[-1][1] and d.get_meta("rotation")
    note = __import__("pathlib").Path(d.get_meta("rotation")["path"])
    note.write_text("## Open\n- #3 restock: running\n")
    fake.live["pm"]["claude"]["status"] = "busy"
    r.tick(now=_at(18, 4, 6))
    assert not killed                                         # still writing
    fake.live["pm"]["claude"]["status"] = "idle"
    r.tick(now=_at(18, 4, 7))
    assert killed == ["pm"] and d.get_meta("rotation") is None
    c = d.chat("c1")
    assert c["ended"] and c["note"] == str(note) and c["title"] == "Fix the thing"
    cwd, kw = fake.started[-1]
    prompt = kw["extra_args"][-1]
    assert kw["name"] == "pm" and "restock: running" in prompt and "Handoff from your previous chat" in prompt
    assert "Edit(//" in kw["extra_args"][3] and "/handoffs/**)" in kw["extra_args"][3]


def test_rotation_waits_for_quiet_and_reports(rot):
    d, r, fake, clock, killed = rot
    r.tick(now=_at(17, 15))
    clock["last"] = _at(18, 3, 50)
    r.tick(now=_at(18, 4, 5))                                 # active 15 min ago: wait
    assert fake.sent == []
    t = d.create_task("A", "a", "reviewer", str(WORKSPACE))
    d.set_task(t["id"], status="done", result="ok", started=1, finished=1)
    r.send_text = lambda *a: None                             # the report goes out on this tick...
    r.tick(now=_at(18, 5))
    assert d.task(t["id"])["reported"] and fake.sent == [] and not d.get_meta("rotation")
    r.send_text = fake.send_text
    r.tick(now=_at(18, 5, 1))                                 # ...the handoff on a later one
    assert d.get_meta("rotation")


def test_manual_new_chat_and_timeout(rot):
    d, r, fake, clock, killed = rot
    clock["last"] = _at(17, 15)
    r.tick(now=_at(17, 15))
    d.set_meta("rotate_now", True)
    r.tick(now=_at(17, 15, 1))                                # same day, but asked for
    assert d.get_meta("rotation") and d.get_meta("rotate_now") is None
    r.tick(now=_at(17, 15, 5))
    assert not killed                                         # no note yet, within the timeout
    r.tick(now=_at(17, 15, 12))                               # 11 minutes: give up on the note
    assert killed == ["pm"] and d.chat("c1")["note"] is None and fake.started


def test_empty_chat_restarts_without_note(rot):
    d, r, fake, clock, killed = rot
    r.tick(now=_at(17, 15))
    d.set_meta("rotate_now", True)
    r.tick(now=_at(17, 16))                                   # nothing said in it: no handoff prompt
    assert fake.sent == [] and killed == ["pm"]


def test_priority_only_orders_the_queue(env):
    d, r, fake, pct, notes = env
    d.set_meta("max_running", 1)
    low, undated, dated = (d.create_task("t", "t", "principal-engineer", str(WORKSPACE), priority=p, due=due)["id"]
                           for p, due in ((3, "2027-01-01"), (1, None), (1, "2027-03-01")))
    started = lambda: [kw["name"] for _, kw in fake.started]  # noqa: E731
    d.set_meta("automation", {"planning": True})
    for i in (dated, undated, low):
        r.tick()
        assert started()[-1] == f"task-{i}"
        d.set_task(i, status="done", finished=1.0, collected=1.0)
    pct["v"] = 75.0                      # over the limit: top priority still needs the owner's OK
    urgent = d.create_task("u", "u", "principal-engineer", str(WORKSPACE), priority=1, due="2020-01-01")
    r.tick()
    assert d.task(urgent["id"])["status"] == "needs_ok" and len(fake.started) == 3


def test_finished_task_tabs_close_and_nothing_else(env):
    d, r, fake, pct, notes = env
    later = 100_000
    tabs = {}

    def task(name, status="done", collected=2000, **tab):
        t = d.create_task(name, "x", "principal-engineer", str(WORKSPACE))
        d.set_task(t["id"], status=status, session=name, started=1000, finished=2000, collected=collected, reported=2000)
        tabs[name] = {"name": name, "created": 1000, "activity": 2000, "attached": 0, "claude": {"status": "idle"},
                      "exit": None, **tab}

    task("done")
    task("failed", status="failed")
    task("asking", status="needs_you")
    task("viewed", attached=1)
    task("working", claude={"status": "busy"})
    task("used", activity=later - 60)
    task("reused", created=3000)          # a later tab that took the finished one's name
    task("older", created=500)
    task("uncollected", collected=None)
    tabs["pm"] = {"name": "pm", "created": 1000, "activity": 0, "attached": 0, "claude": None}
    tabs["hg-mine"] = {**tabs["pm"], "name": "hg-mine"}

    r._close_finished(dict(tabs), 2000 + pmrunner.TAB_KEEP - 1)
    assert fake.killed == []
    r._close_finished(dict(tabs), later)
    assert sorted(fake.killed) == ["done", "failed"]
