"""Scheduled tasks: migration, script and agent runs, skips, caps, the failure pause and the agent's reply flow."""
import datetime as dt
import shutil
import subprocess
import time

import pytest

from sidus.notify import db as ndb
from sidus.agents import api as jobs
from sidus.agents import cron
from sidus.agents import db as adb
from sidus.config import settings
from sidus.pm import api as pm_api
from sidus.pm import runner as pmrunner
from sidus.pm import scheduled
from sidus.pm.mcp import Server

from conftest import WORKSPACE


class Tabs:
    def __init__(self):
        self.live, self.started = {}, []

    def new_session(self, cwd, **kw):
        self.started.append(kw)
        self.live[kw["name"]] = {"name": kw["name"], "claude": {"status": "busy"}}
        return {"name": kw["name"], "claude_id": None}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for t in ("runs", "events", "agents", "replies"):
        jobs.x(f"DELETE FROM {t}")
    d = pm_api.db()
    for t in ("tasks", "schedules", "events", "meta"):
        d.x(f"DELETE FROM {t}")
    d.set_meta("team_v2", True)
    lines: list = []
    monkeypatch.setattr(cron, "jobs", lambda max_age=0: cron.parse("\n".join(lines), "crontab"))
    started: list = []
    monkeypatch.setattr(cron, "start", lambda command, job_env=None, cwd=None, manual=True: started.append((command, manual)))
    tabs, notes, pct = Tabs(), [], {"v": 10.0}

    def plans():
        w = lambda name, m: {"name": name, "minutes": m, "pct": pct["v"], "resets": time.time() + 9000, "as_of": time.time(), "only": ""}
        return {"claude": [w("Claude 5-hour", 300), w("Claude weekly", 10080)], "codex": []}

    r = pmrunner.Runner(d, tmp_path / "souls", settings.data_dir, claude_pct=lambda: pct["v"], plans=plans,
                        notify=lambda *a: notes.append(a), new_session=tabs.new_session,
                        list_sessions=lambda: list(tabs.live.values()), send_text=lambda *a: None,
                        capture=lambda *a: "", kill=lambda name: tabs.live.pop(name, None), schedules=scheduled)
    d.x("UPDATE agents SET auto='auto', enabled=1 WHERE id='engineer'")
    yield type("E", (), {"d": d, "r": r, "tabs": tabs, "notes": notes, "pct": pct, "lines": lines, "started": started})
    for t in ("tasks", "schedules"):
        d.x(f"DELETE FROM {t}")


def make(env, mode="agent", **kw):
    fields = {"title": "Check shop", "owner": "engineer", "mode": mode, "schedule": "*/15 * * * *",
              "brief": "Look at the shop.", "command": "true", "cwd": str(WORKSPACE), **kw}
    return scheduled.create(env.d, "check-shop", fields)


def later(minutes=16):
    return time.time() + minutes * 60


def wrapper_run(name, status="ok", code=0, started=None, trigger="schedule"):
    jobs.x("INSERT OR IGNORE INTO agents (name, first_seen, last_seen) VALUES (?, 1, 1)", (name,))
    jobs.x("INSERT INTO runs (agent, started, ended, status, exit_code, trigger, command) VALUES (?, ?, ?, ?, ?, ?, 'x')",
           (name, started or time.time(), time.time(), status, code, trigger))


def test_migration_on_a_copy_of_agents_db(env, tmp_path):
    original = tmp_path / "agents.db"
    con = adb.connect(original)
    for name, cwd in (("personalizer", "/root/PaperShop"), ("gtm", "/root/LaunchLab")):
        con.execute("INSERT INTO agents (name, cwd, command, paused, first_seen, last_seen) VALUES (?, ?, 'python j.py', ?, 1, 1)",
                    (name, cwd, int(name == "gtm")))
        con.execute("INSERT INTO runs (agent, started, ended, status, exit_code) VALUES (?, ?, ?, 'ok', 0)", (name, time.time(), time.time()))
        adb.add_event(con, name, "Draft ready", reply=True)
    con.close()
    copy = tmp_path / "copy.db"
    shutil.copy(original, copy)
    src = adb.connect(copy)
    dump = lambda c: {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in ("agents", "runs", "events", "replies")}
    before = dump(src)
    for t, rows in before.items():
        for row in rows:
            jobs.x(f"INSERT INTO {t} VALUES ({','.join('?' * len(row))})", row)
    env.lines.append("*/15 * * * * cd /root/PaperShop && flock -n p.lock sidus-run personalizer -- python j.py")
    line = list(env.lines)
    env.r.tick(later())
    got = scheduled.templates(env.d)
    assert {n: (t["mode"], t["owner"], t["schedule"], t["suggested"]) for n, t in got.items()} == {
        "personalizer": ("script", "", "", "builder"), "gtm": ("script", "", "", "principal-engineer")}
    assert dump(jobs.con()) == before and env.lines == line and not env.started and not env.tabs.started
    # the owner answers once; a later sync never changes it
    scheduled.confirm(env.d, "personalizer", "builder")
    scheduled.confirm(env.d, "gtm", "")
    env.r.tick(later())
    got = scheduled.templates(env.d)
    assert (got["personalizer"]["owner"], got["gtm"]["owner"], got["gtm"]["suggested"]) == ("builder", "", "")
    assert dump(jobs.con()) == before and env.lines == line
    with pytest.raises(ValueError, match="crontab"):
        scheduled.update(env.d, "personalizer", {"schedule": "0 8 * * *"})
    with pytest.raises(ValueError, match="crontab"):
        scheduled.update(env.d, "personalizer", {"mode": "agent", "brief": "x", "cwd": str(WORKSPACE)})
    with pytest.raises(ValueError, match="scheduled tasks"):
        env.d.delete_agent("builder")


def test_script_schedule_runs_the_command_without_a_model(env):
    make(env, "script", command="echo a && echo b")
    env.r.tick(time.time())
    assert not env.started                                   # not due yet
    env.r.tick(later())
    (command, manual), = env.started
    assert "sidus-run check-shop -- /bin/sh -c 'echo a && echo b'" in command and manual is False
    wrapper_run("check-shop", started=later(1))
    wrapper_run("check-shop", "failed", 2, started=later(2))
    env.r.tick(later(3))
    env.r.tick(later(3))
    rows = env.d.tasks(scripts="all")
    assert [(t["status"], t["tokens"], t["agent"], t["mode"]) for t in rows] == [
        ("failed", 0, "engineer", "script"), ("done", 0, "engineer", "script")]
    assert not env.tabs.started and env.d.tasks() == [] and len(env.d.tasks(scripts="latest")) == 1
    assert env.d.tree()[0][0]["id"] == rows[0]["id"] and len(env.d.tree()[0]) == 1
    with pytest.raises(ValueError):
        env.r.retry(rows[0]["id"])


def test_skip_while_the_last_run_is_going(env):
    make(env)
    env.r.tick(later())
    env.r.tick(later(32))
    assert len(env.d.tasks()) == 1
    assert any("skipped" in e["text"] for e in env.d.events())
    # a script run that is still going
    jobs.x("DELETE FROM runs")
    env.d.x("DELETE FROM tasks")
    scheduled.update(env.d, "check-shop", {"mode": "script", "command": "true"})
    jobs.x("INSERT INTO runs (agent, started, status, pid) VALUES ('check-shop', ?, 'running', ?)", (time.time(), __import__("os").getpid()))
    jobs.x("UPDATE runs SET started = ?", (time.time() + 1,))
    env.r.tick(later())
    assert not env.started


def test_agent_run_is_a_task_with_caps_and_report_and_replies(env):
    make(env)
    env.r.tick(later())
    t, = env.d.tasks()
    assert (t["status"], t["agent"], t["minutes"], t["token_budget"], t["scheduled"]) == ("running", "engineer", 20, 60000, "check-shop")
    assert "`report`" in env.tabs.started[0]["prompt"]
    s = Server("worker", env.d, t["id"])
    assert {x["name"] for x in s.tools()} == {"finish", "report", "replies", "request_hire", "ask_member", "answer"}
    s.call("report", {"text": "Which niche?", "reply": True})
    event = jobs.q("SELECT * FROM events")[0]
    assert event["agent"] == "check-shop" and event["run_id"] == t["run_id"]
    s.call("finish", {"summary": "Asked."})
    env.r.tick(later())
    assert jobs.q("SELECT status FROM runs")[0]["status"] == "ok"
    assert jobs.reply(event["id"], "Cats") == {"agent": "check-shop", "status": "started"}
    env.r.tick(later())
    t2 = env.d.tasks()[0]
    assert t2["id"] != t["id"] and t2["status"] == "running"
    assert Server("worker", env.d, t2["id"]).call("replies", {})["replies"][0]["text"] == "Cats"
    # the minutes cap stops it
    env.r.tick(t2["started"] + 21 * 60)
    assert env.d.task(t2["id"])["status"] == "failed"


def test_pause_after_three_failures(env):
    make(env)
    for i in range(3):
        env.r.tick(later(16 * (i + 1)))
        t = env.d.tasks()[0]
        env.d.set_task(t["id"], status="failed", finished=time.time(), result="boom")
        env.r.tick(later(16 * (i + 1)))
    assert jobs.q("SELECT paused FROM agents")[0]["paused"] == 1
    assert any("paused" in title for title, _ in env.notes)
    n = len(env.d.tasks())
    env.r.tick(later(200))
    assert len(env.d.tasks()) == n
    jobs.set_paused("check-shop", False)
    assert scheduled.get(env.d, "check-shop")["failures"] == 0


def test_daily_check_hold_and_polaris(env):
    env.pct["v"] = 72.0
    make(env, owner="project-manager")
    env.r.tick(later())
    t, = env.d.tasks()
    assert t["status"] == "queued" and "70%" in t["held"] and not env.tabs.started
    env.pct["v"] = 20.0
    env.r.tick(later(18))
    assert env.d.task(t["id"])["status"] == "running"


def test_api(env, client):
    r = client.post("/api/agents/tasks", json={"title": "Morning Report", "owner": "engineer", "mode": "script",
                                               "schedule": "0 8 * * *", "command": "true"})
    assert r.status_code == 200, r.text
    assert client.post("/api/agents/tasks", json={"title": "Bad", "schedule": "nope"}).status_code == 409
    a, = client.get("/api/agents").json()["agents"]
    assert (a["name"], a["owner"], a["mode"], a["schedule"]["summary"]) == ("morning-report", "engineer", "script", "Every day at 08:00")
    assert client.post("/api/agents/a/morning-report/run").json()["how"] == "command"
    assert client.patch("/api/agents/tasks/morning-report", json={"owner": ""}).json()["owner"] == ""
    assert client.delete("/api/agents/a/morning-report").status_code == 200
    assert client.get("/api/agents").json()["agents"] == []


def test_denied_code_worker_cannot_own_agent_schedule(env, monkeypatch):
    env.d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    monkeypatch.setattr(scheduled.worktrees, "need_repo", lambda _: None)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        make(env, owner="reviewer", kind="code")


def test_retry_keeps_the_schedule(env):
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    env.d.set_task(old["id"], status="failed", finished=time.time(), result="boom")
    env.r.tick(later())
    env.pct["v"] = 72.0
    new = env.r.retry(old["id"])
    assert (new["scheduled"], new["mode"]) == ("check-shop", "agent") and new["run_id"] != old["run_id"]
    env.r.tick(later())
    assert "70%" in env.d.task(new["id"])["held"]
    assert {x["name"] for x in Server("worker", env.d, new["id"]).tools()} == {"finish", "report", "replies", "request_hire", "ask_member", "answer"}
    env.r.tick(later(40))
    assert len(env.d.tasks()) == 2                            # the retry counts as still running
    env.pct["v"] = 20.0
    env.r.tick(later(41))
    env.d.set_task(new["id"], status="failed", finished=time.time(), result="boom")
    env.r.tick(later(41))
    assert scheduled.get(env.d, "check-shop")["failures"] == 2


def test_retry_of_a_polaris_run(env):
    make(env, owner="project-manager")
    env.r.tick(later())
    old, = env.d.tasks()
    env.d.set_task(old["id"], status="failed", finished=time.time(), result="boom")
    env.r.tick(later())
    new = env.r.retry(old["id"])
    assert (new["agent"], new["scheduled"]) == ("project-manager", "check-shop")


@pytest.mark.parametrize("answer_before_tick", [False, True])
def test_blocked_run_is_reported_and_an_answer_continues_it(env, client, answer_before_tick):
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    worker = Server("worker", env.d, old["id"])
    if answer_before_tick:
        worker.call("report", {"text": "Which niche?", "reply": True})
    worker.call("finish", {"summary": "Which niche?", "status": "blocked"})
    if answer_before_tick:
        event = jobs.q("SELECT id FROM events")[0]["id"]
        assert jobs.reply(event, "Cats")["status"] == "continuing"
    env.r.tick(later())
    assert not env.notes   # the Agents page event is the one notification (test_pm_waiting.py)
    if not answer_before_tick:
        view = client.get("/api/agents").json()
        a, = view["agents"]
        assert a["running"] is None and a["last_run"]["status"] == "blocked" and not a["failing"]
        need, = view["needs"]
        assert need["text"] == "Which niche?" and need["reply"]
        env.r.tick(later(40))
        assert len(env.d.tasks()) == 1                        # nothing more until it is answered
        assert jobs.reply(need["id"], "Cats")["status"] == "continuing"
        env.r.tick(later(40))
    new = env.d.tasks()[0]
    assert new["id"] != old["id"] and new["scheduled"] == "check-shop" and env.d.task(old["id"])["status"] == "cancelled"
    env.r.tick(later(41))
    env.r.tick(later(42))
    assert env.d.task(new["id"])["status"] == "running"
    s = Server("worker", env.d, new["id"])
    assert s.call("replies", {})["replies"][0]["text"] == "Cats"
    s.call("finish", {"summary": "Done."})
    env.r.tick(later(43))
    assert not jobs.q("SELECT 1 FROM events WHERE reply=1 AND dismissed IS NULL")
    env.r.tick(later(90))
    assert env.d.tasks()[0]["id"] > new["id"]                 # later firings run again


def test_only_an_answer_to_the_block_resumes_it(env, client):
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    jobs.adb.add_reply(jobs.con(), "check-shop", "Also check prices")   # sent while it works, never read
    Server("worker", env.d, old["id"]).call("finish", {"summary": "Which niche?", "status": "blocked"})
    env.r.tick(later())
    env.r.tick(later(40))
    assert [t["id"] for t in env.d.tasks()] == [old["id"]]
    need, = client.get("/api/agents").json()["needs"]                  # the question is still there
    jobs.reply(need["id"], "Cats")
    env.r.tick(later(41))
    assert env.d.tasks()[0]["id"] > old["id"] and env.d.task(old["id"])["status"] == "cancelled"


def test_a_message_after_the_block_but_before_the_tick_resumes_it(env):
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    Server("worker", env.d, old["id"]).call("finish", {"summary": "Which niche?", "status": "blocked"})
    jobs.adb.add_reply(jobs.con(), "check-shop", "Cats")
    env.r.tick(later())
    env.r.tick(later())
    assert env.d.task(old["id"])["status"] == "cancelled"


@pytest.mark.parametrize("all_of_them", [False, True])
def test_dismissed_question_still_shows_as_blocked(env, client, all_of_them):
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    Server("worker", env.d, old["id"]).call("finish", {"summary": "Which niche?", "status": "blocked"})
    env.r.tick(later())
    event = jobs.q("SELECT id FROM events")[0]["id"]
    jobs.dismiss(None if all_of_them else event)
    view = client.get("/api/agents").json()
    assert not view["needs"] and view["agents"][0]["state"] == "blocked"


def test_a_blocked_run_is_one_notification_with_a_link(env, tmp_path):
    from sidus.notify.service import Notifier
    phone = lambda: Notifier(tmp_path / "phone", relay="", feeds="")  # noqa: E731
    phone().agents_tick()                                  # from here on
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    Server("worker", env.d, old["id"]).call("finish", {"summary": "Which niche?", "status": "blocked"})
    env.r.tick(later())
    env.r.tick(later(120))
    phone().agents_tick()
    phone().agents_tick()
    note, = phone().q(ndb.recent)
    assert note["title"] == "check-shop: Which niche?" and note["link"].endswith("/#/agents") and not env.notes
    assert [n["id"] for n in phone().q(ndb.tg_unsent, note["id"])] == [note["id"]]   # also after a later pairing


def test_blocking_again_after_an_answer_in_the_tab_notifies_once_more(env, client, tmp_path):
    from sidus.notify.service import Notifier
    phone = lambda: Notifier(tmp_path / "phone", relay="", feeds="")  # noqa: E731
    phone().agents_tick()
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    worker = Server("worker", env.d, old["id"])

    def block(question):
        worker.call("finish", {"summary": question, "status": "blocked"})
        for minutes in (16, 17):
            env.r.tick(later(minutes))
            phone().agents_tick()

    block("Which niche?")
    assert [n["title"] for n in phone().q(ndb.recent)] == ["check-shop: Which niche?"]
    env.d.set_task(old["id"], status="running")   # answered in the tab, it works again
    env.r.tick(later(18))
    block("Which price?")
    assert sorted(n["title"] for n in phone().q(ndb.recent)) == ["check-shop: Which niche?", "check-shop: Which price?"]
    need, = client.get("/api/agents").json()["needs"]
    assert need["text"] == "Which price?"


def test_a_block_keeps_the_agents_own_question_open(env, client, tmp_path):
    from sidus.notify.service import Notifier
    phone = lambda: Notifier(tmp_path / "phone", relay="", feeds="")  # noqa: E731
    phone().agents_tick()
    make(env)
    env.r.tick(later())
    old, = env.d.tasks()
    worker = Server("worker", env.d, old["id"])
    worker.call("report", {"text": "Which supplier?", "reply": True})

    def block(question, minutes):
        worker.call("finish", {"summary": question, "status": "blocked"})
        for m in (minutes, minutes + 1):
            env.r.tick(later(m))
            phone().agents_tick()
        assert sorted(n["text"] for n in client.get("/api/agents").json()["needs"]) == sorted(["Which supplier?", question])
        notes = phone().q(ndb.recent)
        assert [n["state"] for n in notes if n["title"] == "check-shop: Which supplier?"] == ["open"]
        assert [n["title"] for n in notes].count(f"check-shop: {question}") == 1

    block("Which niche?", 16)
    env.d.set_task(old["id"], status="running")   # answered in the tab, it works again
    env.r.tick(later(18))
    block("Which price?", 19)
