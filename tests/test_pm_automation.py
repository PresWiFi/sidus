import subprocess
import time

import pytest

from sidus.pm import api as pmapi
from sidus.pm import automation, mcp
from sidus.pm import db as pmdb
from sidus.pm import runner as pmrunner
from conftest import WORKSPACE
from test_pm_runner import FakeTmux

NINE = time.mktime((2026, 3, 10, 9, 0, 0, 0, 0, -1))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    d = pmdb.DB(tmp_path / "pm.db")
    fake, notes, plans = FakeTmux(), [], {"claude": [], "codex": []}
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", claude_pct=lambda: 20.0, plans=lambda: plans,
                        notify=lambda t, b: notes.append((t, b)), new_session=fake.new_session, automate=True,
                        list_sessions=fake.list_sessions, send_text=fake.send_text, kill=fake.kill,
                        pm_cwd=str(WORKSPACE), timeout=lambda: None)
    return d, r, fake, notes, plans


def window(name, pct, resets, as_of, minutes=300):
    return {"name": name, "pct": pct, "resets": resets, "as_of": as_of, "minutes": minutes, "only": ""}


def test_daily_check(env):
    d, r, fake, notes, plans = env
    automation.set_settings(d, {"briefing": False})
    d.add_backlog("Fix the login bug")
    plans["claude"] = [window("Claude 5-hour", 20, NINE + 3600, NINE),
                       window("Claude weekly", 30, NINE + 86400, NINE, 10080)]
    r.tick(NINE)
    assert not fake.started and not fake.sent                     # off by default
    automation.set_settings(d, {"daily": True, "daily_time": "8"})
    r.tick(NINE - 7200)
    assert not fake.started                                       # not yet
    r.tick(NINE)
    assert fake.started[0][1]["name"] == "pm" and not fake.sent   # opens the chat, waits until idle
    fake.live["pm"]["claude"]["status"] = "idle"
    r.tick(NINE + 5)
    text = fake.sent[0][1]
    assert "at most 2" in text and "marketing" in text and "Fix the login bug" in text and "Hold Claude work if" in text
    r.tick(NINE + 10)
    assert len(fake.sent) == 1                                    # once a day
    plans["claude"][1]["pct"] = 70
    d.set_meta("plans", plans)
    assert "start nothing on a Claude worker" in automation.daily_text(d, d.backlog(), NINE)


def test_usage_alerts_once_per_crossing(env):
    d, r, fake, notes, plans = env
    automation.set_settings(d, {"briefing": False})
    reset = NINE + 3600
    five = window("Claude 5-hour", 79, reset, NINE)
    plans.update(claude=[five], codex=[window("ChatGPT weekly", 96, NINE + 86400, NINE, 10080)])
    r.tick(NINE)
    assert [n[0] for n in notes] == ["ChatGPT weekly usage at 96%"]
    for pct in (81, 85, 96, 99):
        five["pct"] = pct
        r.tick(NINE + 10)
        r.tick(NINE + 20)
    assert [n[0] for n in notes][1:] == ["Claude 5-hour usage at 81%", "Claude 5-hour usage at 96%"]
    five.update(pct=82, resets=reset + 5 * 3600, as_of=reset + 1)   # a new window
    r.tick(reset + 1)
    assert notes[-1][0] == "Claude 5-hour usage at 82%" and len(notes) == 4


def test_stale_usage_alert(env):
    d, r, fake, notes, plans = env
    automation.set_settings(d, {"briefing": False})
    w = window("Claude 5-hour", 10, None, NINE - 3 * 3600)
    plans["claude"] = [w]
    r.tick(NINE)
    r.tick(NINE + 5)
    assert [n[0] for n in notes] == ["Claude usage data is stale"]
    w["as_of"] = NINE
    r.tick(NINE + 10)
    r.tick(NINE + 3 * 3600)
    assert len(notes) == 2                                        # a new stale spell alerts again


def test_briefing(env):
    d, r, fake, notes, plans = env
    t = d.create_task("Broken thing", "x", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="failed", started=NINE - 7200, finished=NINE - 3600, collected=NINE, tokens=1234)
    o = d.create_task("Ask me", "x", "engineer", str(WORKSPACE))
    d.set_task(o["id"], status="needs_you")
    plans["claude"] = [window("Claude 5-hour", 42, NINE + 3600, NINE)]
    r.tick(NINE - 2 * 3600 - 60)
    assert [n[0] for n in notes] == ["A task is waiting on you"]  # no briefing before 07:00
    r.tick(NINE - 3600)
    r.tick(NINE - 3500)
    assert [n[0] for n in notes] == ["A task is waiting on you", "Morning briefing"]
    body = notes[1][1]
    for part in ("Open tasks (1)", "Needs you (1)", "Failed in the last 24 h (1)", "Broken thing",
                 "Claude 5-hour: 42%", "Procyon: 1,234 tokens"):
        assert part in body


def test_retry_links_and_carries_notes(env):
    d, r, fake, notes, plans = env
    a = d.create_task("A", "Do A.", "engineer", str(WORKSPACE), criteria=["works"])
    b = d.create_task("B", "Do B.", "engineer", str(WORKSPACE), after=[a["id"]])
    with pytest.raises(ValueError):
        r.retry(a["id"])                                          # still open
    d.set_task(a["id"], status="needs_you", result="Stuck on X.")
    new = r.retry(a["id"])
    assert new["retry_of"] == a["id"] and new["criteria"] == ["works"]
    assert new["brief"].startswith("Do A.") and "Stuck on X." in new["brief"]
    assert d.task(a["id"])["status"] == "cancelled" and d.task(b["id"])["after"] == [new["id"]]
    with pytest.raises(ValueError):
        r.retry(a["id"])                                          # already being retried
    d.set_task(new["id"], status="failed", result="Again.")
    third = r.retry(new["id"])
    assert third["brief"].count("## Earlier attempt") == 1 and "Again." in third["brief"]


def test_a_retry_keeps_propose_only(env):
    d, r, *_ = env
    d.update_agent("engineer", {"auto": "auto"})
    a = d.create_task("A", "Do A.", "engineer", str(WORKSPACE), proposed=True)
    d.set_task(a["id"], status="failed")
    new = r.retry(a["id"])
    r.tick()
    assert new["proposed"] and d.task(new["id"])["status"] == "needs_ok"

def test_retry_of_code_task_continues_its_branch(env, tmp_path):
    d, r, fake, notes, plans = env
    repo = WORKSPACE / f"retry-{tmp_path.name}"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=repo, check=True,  # noqa: E731
                                    capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("commit", "-qm", "start", "--allow-empty")
    a = d.create_task("Code", "Do it.", "engineer", str(repo), kind="code")
    r.tick()
    with open(d.task(a["id"])["worktree"] + "/half.txt", "w") as f:
        f.write("half\n")
    d.set_task(a["id"], status="failed", finished=time.time())
    fake.live.clear()
    r.tick()
    new = r.retry(a["id"])
    r.tick()
    old, new = d.task(a["id"]), d.task(new["id"])
    assert new["status"] == "running" and new["base"] == old["base"]
    assert open(new["worktree"] + "/half.txt").read() == "half\n"


def test_backlog_and_api(client, tmp_path, monkeypatch):
    d = pmdb.DB(tmp_path / "api.db")
    monkeypatch.setattr(pmapi, "_db", d)
    assert client.get("/api/pm/automation").json()["daily"] is False
    assert client.put("/api/pm/automation", json={"daily": True, "daily_time": "9:30"}).json()["daily_time"] == "09:30"
    assert client.put("/api/pm/automation", json={"daily_time": "25:00"}).status_code == 400
    item = client.post("/api/pm/backlog", json={"text": "One"}).json()
    s = mcp.Server("manager", d)
    s.call("backlog_add", {"text": "Two"})
    assert [x["text"] for x in s.call("backlog", {})["backlog"]] == ["One", "Two"]
    assert client.delete(f"/api/pm/backlog/{item['id']}").status_code == 200
    assert [x["text"] for x in client.get("/api/pm/backlog").json()["backlog"]] == ["Two"]
    t = d.create_task("T", "Goal", "engineer", str(WORKSPACE))
    client.post(f"/api/pm/tasks/{t['id']}/cancel")
    assert client.post(f"/api/pm/tasks/{t['id']}/retry").json()["retry_of"] == t["id"]
    assert client.post("/api/pm/tasks/999/retry").status_code == 404


def test_env_default_time(env, monkeypatch):
    monkeypatch.setenv("SIDUS_DAILY_HOUR", "6")
    assert automation.get_settings(env[0])["daily_time"] == "06:00"


def test_memory_is_turned_on_by_web_sign_in_only(client, anon):
    assert client.put("/api/pm/automation", json={"memory": True}).json()["memory"] is True
    token = client.post("/api/integrations", json={"name": "x"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}", "X-Sidus": "1"}
    assert anon.put("/api/pm/automation", json={"memory": False}, headers=headers).status_code == 403
    assert client.get("/api/pm/automation").json()["memory"] is True
    client.put("/api/pm/automation", json={"memory": False})
