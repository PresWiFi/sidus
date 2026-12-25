import time

import pytest

from sidus.pm import api, automation, goals, mcp
from sidus.pm import db as pmdb

NOW = time.mktime((2027, 1, 10, 12, 0, 0, 0, 0, -1))


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


class R:
    def __init__(self, d):
        self.d, self.sent = d, []

    def notify(self, title, body):
        self.sent.append(title)


def test_deadline_notices_once_also_after_restart(d, tmp_path):
    t = d.create_task("x", "y", "reviewer", "/tmp", due="2027-01-10")
    d.add_backlog("late", due="2027-01-09")
    r = R(d)
    automation.deadlines(r, NOW)
    assert r.sent == []                                  # planning off
    automation.set_settings(d, {"planning": True})
    automation.deadlines(r, NOW)
    assert r.sent == ["Due within 24 h", "Overdue"]
    again = R(pmdb.DB(tmp_path / "pm.db"))
    automation.deadlines(again, NOW)
    assert again.sent == []
    automation.deadlines(again, NOW + 86400)
    automation.deadlines(again, NOW + 2 * 86400)
    assert again.sent == ["Overdue"]
    assert "2 overdue" in automation.deadline_line(d, NOW + 86400)
    assert d.task(t["id"])["status"] == "waiting"


def test_goal_tools_only_for_pm_chat_with_planning(d, tmp_path):
    pm = mcp.Server("manager", d, pm_chat=True, workspaces=[str(tmp_path)])
    t = d.create_task("x", "y", "reviewer", "/tmp")
    others = [mcp.Server("manager", d, manager="pm"), mcp.Server("worker", d, t["id"])]
    for off in (pm, *others):
        with pytest.raises(ValueError):
            off.call("goal_save", {"title": "g"})
    automation.set_settings(d, {"planning": True})
    for s in others:
        assert not {"goals", "goal_save", "milestone_save"} & {x["name"] for x in s.tools()}
    g = pm.call("goal_save", {"title": "g"})
    m = pm.call("milestone_save", {"goal": g["id"], "title": "m"})
    d.set_plan("tasks", t["id"], {"milestone": m["id"]})
    for bad in ({"status": "done"}, {"status": "done", "owner": True}):
        with pytest.raises(ValueError):
            pm.call("milestone_save", {"id": m["id"], **bad})
    assert not any("delete" in x["name"] for x in pm.tools())
    item = d.add_backlog("later", priority=1, due="2027-02-01")
    out = pm.call("delegate", {"title": "a", "goal": "b", "folder": str(tmp_path), "kind": "read", "why": "w",
                               "worker": "reviewer", "backlog": item["id"], "milestone": m["id"]})
    new = d.task(out["task"])
    assert (new["priority"], new["due"], new["milestone"]) == (1, "2027-02-01", m["id"]) and not d.backlog()
    goals.delete_goal(d, g["id"])
    assert d.task(t["id"])["milestone"] is None and not goals.goals(d)
    assert any(e["kind"] == "plan" for e in d.events())


def test_web_api_is_off_by_default(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_db", pmdb.DB(tmp_path / "web.db"))
    h = {"X-Sidus": "1"}
    client.post("/api/pm/backlog", json={"text": "idea"}, headers=h)
    assert client.get("/api/pm/goals").status_code == 404
    assert "priority" not in client.get("/api/pm/backlog").json()["backlog"][0]
    assert client.put("/api/pm/automation", json={"planning": True}, headers=h).status_code == 200
    g = client.post("/api/pm/goals", json={"title": "g"}, headers=h).json()
    m = client.post("/api/pm/milestones", json={"goal": g["id"], "title": "m"}, headers=h).json()
    r = client.patch("/api/pm/backlog/1", json={"milestone": m["id"], "priority": 1}, headers=h)
    assert r.json() == {"milestone": m["id"], "priority": 1, "due": None}
    assert client.patch(f"/api/pm/milestones/{m['id']}", json={"status": "done"}, headers=h).status_code == 200
    assert client.delete(f"/api/pm/goals/{g['id']}", headers=h).status_code == 200
    assert client.get("/api/pm/goals").json() == {"goals": []}


def test_long_note_does_not_hide_changes_in_the_log(d):
    g = goals.create_goal(d, "g")
    goals.update_goal(d, g["id"], note="n" * 10_000, status="done", due="2027-02-01", title="\U000e0001" * 199 + "t")
    text = d.events()[0]["text"]
    for part in ("note=(10000 characters)", "status='done'", "due='2027-02-01'", "title="):
        assert part in text


@pytest.mark.parametrize("status", ["done", "dropped"])
def test_milestones_of_closed_goals_have_no_deadlines(d, status):
    g = goals.create_goal(d, "g")
    goals.create_milestone(d, g["id"], "m", due="2027-01-09")
    automation.set_settings(d, {"planning": True})
    assert "1 overdue" in automation.deadline_line(d, NOW)
    goals.update_goal(d, g["id"], status=status)
    r = R(d)
    automation.deadlines(r, NOW)
    assert r.sent == [] and automation.deadline_line(d, NOW) == "Deadlines: none due"


@pytest.mark.parametrize("retry", ["failed", "cancelled", "done"])
def test_retry_does_not_hide_an_unmerged_branch_deadline(d, retry):
    t = d.create_task("x", "y", "reviewer", "/tmp", due="2027-01-09")
    d.set_task(t["id"], status="done", collected=1.0, branch="b", merge="proposed")
    new = d.create_task("x", "y", "reviewer", "/tmp", retry_of=t["id"])
    d.set_task(new["id"], status=retry)
    assert f"task #{t['id']} " in automation.deadline_line(d, NOW)


@pytest.mark.parametrize("bad", ["3", 1.5, True, [1]])
def test_project_id_is_type_checked(d, bad):
    with pytest.raises(ValueError):
        goals.create_goal(d, "g", project_id=bad)
    g = goals.create_goal(d, "g", project_id=None)
    with pytest.raises(ValueError):
        goals.update_goal(d, g["id"], project_id=bad)
