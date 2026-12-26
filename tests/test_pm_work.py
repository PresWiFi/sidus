"""Work: which project a task or backlog item belongs to, the board's project filter, and upgrading a database."""
import sqlite3

import pytest

from sidus import store
from sidus.pm import api, automation, board, goals, mcp
from sidus.pm import db as pmdb


def test_old_database_gains_the_backlog_project(tmp_path):
    path = tmp_path / "pm.db"
    d = pmdb.DB(path)
    d.add_backlog("keep me", priority=1)
    d.create_task("t", "b", "engineer", "/tmp")
    d.con.close()
    with sqlite3.connect(path) as con:
        con.execute("ALTER TABLE backlog DROP COLUMN project_id")
    d = pmdb.DB(path)
    [item] = d.backlog()
    assert (item["text"], item["priority"], item["project_id"]) == ("keep me", 1, None)
    assert [t["title"] for t in d.tasks()] == ["t"]


def test_project_comes_from_the_goal_else_the_folder(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    projects = [{"id": 1, "folder": "/w"}, {"id": 2, "folder": "/w/app"}, {"id": 3, "folder": ""}]
    of = board.resolver(d, projects)
    assert of({"cwd": "/w/app/src"}) == 2 and of({"cwd": "/w/apple"}) == 1 and of({"cwd": "/x"}) is None
    g = goals.create_goal(d, "g", project_id=3)
    m = goals.create_milestone(d, g["id"], "m")["id"]
    of = board.resolver(d, projects)
    assert of({"cwd": "/w/app", "milestone": m}) == 3
    assert of({"project_id": 99}) is None


def test_board_and_backlog_by_project(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_db", pmdb.DB(tmp_path / "web.db"))
    p = store.add_project(name="Work test")
    try:
        mine = client.post("/api/pm/backlog", json={"text": "mine", "project_id": p["id"]}).json()
        client.post("/api/pm/backlog", json={"text": "loose"})
        assert client.post("/api/pm/backlog", json={"text": "x", "project_id": 10**6}).status_code == 400
        assert [x["project"] for x in client.get("/api/pm/backlog").json()["backlog"]] == [p["id"], None]
        automation.set_settings(api.db(), {"planning": True})
        titles = lambda q: [c["title"] for c in client.get(f"/api/pm/board{q}").json()["cards"]]  # noqa: E731
        assert titles(f"?project={p['id']}") == ["mine"] and titles("?project=none") == ["loose"]
        assert len(titles("")) == 2
        assert client.get("/api/pm/board?project=abc").status_code == 400
        assert client.patch(f"/api/pm/backlog/{mine['id']}", json={"project_id": None}).status_code == 200
        assert titles(f"?project={p['id']}") == []
    finally:
        store.delete_project(p["id"])


def test_handing_out_a_backlog_item_keeps_its_project(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp.routing, "unfit", lambda *a: None)
    d = pmdb.DB(tmp_path / "pm.db")
    automation.set_settings(d, {"planning": True})
    pm = mcp.Server("manager", d, pm_chat=True, workspaces=[str(tmp_path)])
    p = store.add_project(name="Handout test")
    other = store.add_project(name="Goal project")
    try:
        with pytest.raises(ValueError, match="Handout test"):
            pm.call("backlog_add", {"text": "x", "project": "nope"})
        pm.call("backlog_add", {"text": "mine", "project": "handout TEST"})
        pm.call("backlog_add", {"text": "planned", "project": p["name"]})
        pm.call("backlog_add", {"text": "loose"})
        items = pm.call("backlog", {})["backlog"]
        assert [x["project"] for x in items] == [p["name"], p["name"], None]
        m = goals.create_milestone(d, goals.create_goal(d, "g", project_id=other["id"])["id"], "m")["id"]

        def hand_out(item, **extra):
            out = pm.call("delegate", {"title": "a", "goal": "b", "folder": str(tmp_path), "kind": "read", "why": "w",
                                       "worker": "reviewer", "backlog": item["id"], **extra})
            return d.task(out["task"])

        of = board.resolver(d, store.projects())
        assert of(hand_out(items[0])) == p["id"]
        assert board.resolver(d, store.projects())(hand_out(items[1], milestone=m)) == other["id"]
    finally:
        store.delete_project(p["id"])
        store.delete_project(other["id"])
