import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from sidus import store, tmux
from sidus.pm import api as pm_api
from sidus.projects import suggest

SID = "aaaaaaaa-1111-2222-3333-444444444444"


@pytest.fixture(autouse=True)
def clean():
    yield
    for p in store.projects():
        store.delete_project(p["id"])
    store._db.execute("DELETE FROM session_projects")
    store._db.commit()


@pytest.fixture
def commands(monkeypatch):
    """tmux calls made, without tmux."""
    calls = []
    monkeypatch.setattr(tmux, "run", lambda *a, **k: calls.append(a) or "")
    return calls


def make(client, **kw):
    r = client.post("/api/projects", json={"name": "Alpha", **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_crud(client, anon, workspace, tmp_path):
    assert anon.get("/api/projects").status_code == 401
    p = make(client, instructions="Be brief.", folder=str(workspace), color="#112233")
    assert client.patch(f"/api/projects/{p['id']}", json={"name": "Beta"}).json()["instructions"] == "Be brief."
    assert client.patch(f"/api/projects/{p['id']}", json={"folder": ""}).json()["folder"] == ""
    assert [x["name"] for x in client.get("/api/projects").json()["projects"]] == ["Beta"]
    for bad, code in (({"name": " "}, 400), ({}, 400), ({"name": "x", "folder": str(tmp_path)}, 403),
                      ({"name": "x", "folder": str(workspace / "no")}, 400), ({"name": "x", "color": "red"}, 400),
                      ({"name": "x", "instructions": "a" * 8001}, 400)):
        assert client.post("/api/projects", json=bad).status_code == code, bad
    assert client.delete(f"/api/projects/{p['id']}").status_code == 200
    assert client.delete(f"/api/projects/{p['id']}").status_code == 404
    assert make(client)["id"] != p["id"]


def test_move_and_delete(client, commands):
    p = make(client)
    url = f"/api/sessions/{SID}/project"
    assert client.patch(url, json={"project_id": 999}).status_code == 404
    assert client.patch(url, json={"project_id": p["id"]}).status_code == 200
    assert client.get("/api/projects").json()["projects"][0]["chats"] == 1
    client.patch(url, json={"project_id": None})
    store.inherit_project(SID, p["id"])   # a tab still remembering the project doesn't undo the move
    assert store.project_of(SID) is None
    client.patch(url, json={"project_id": p["id"]})
    client.delete(f"/api/projects/{p['id']}")
    assert store.session_projects() == {}
    store.inherit_project(SID, p["id"])
    assert store.project_of(SID) is None


def test_suggest():
    ps = [{"id": 1, "name": "AI", "folder": "/w"}, {"id": 2, "name": "Homelab", "folder": "/w/lab"}]
    assert suggest(ps, "/w/lab/x", "") == 2
    assert suggest(ps, "/w/labs", "") == 1
    assert suggest(ps, "/elsewhere", "fix the homelab DNS") == 2
    assert suggest(ps, None, "email the team") is None


def test_new_chat_gets_folder_and_instructions(client, commands, workspace):
    p = make(client, instructions="Answer in French.", folder=str(workspace))
    r = client.post("/api/tmux/new", json={"project_id": p["id"], "prompt": "hi"})
    assert r.status_code == 200, r.text
    start = next(c for c in commands if c[0] == "new-session")
    assert start[start.index("-c") + 1] == os.path.realpath(workspace)
    words = shlex.split(start[-1].split("; tmux")[0])
    assert words.count("--append-system-prompt") == 1
    assert "Answer in French." in words[words.index("--append-system-prompt") + 1]
    cid = r.json()["claude_id"]
    assert store.project_of(cid) == p["id"]

    commands.clear()   # resumed and forked chats stay in it
    tmux.new_session(str(workspace), resume=cid)
    assert "Answer in French." in next(c for c in commands if c[0] == "new-session")[-1]
    assert client.post("/api/tmux/new", json={"project_id": 999, "cwd": str(workspace)}).status_code == 400


def test_prompts_are_merged():
    args = ["--append-system-prompt", "one", "--x", "--append-system-prompt=two"]
    assert tmux._one_system_prompt(args) == ["--x", "--append-system-prompt", "one\n\ntwo"]


def test_session_list(client, monkeypatch, workspace):
    p = make(client, folder=str(workspace))
    tab = {"name": "hg-x", "claude_id": SID, "label": "x", "cwd": str(workspace), "created": 1, "activity": 1,
           "agent": "claude", "launch": {}, "claude": None, "project_id": None}
    monkeypatch.setattr(tmux, "list_sessions", lambda *a, **k: [dict(tab)])
    data = client.get("/api/sessions").json()
    row = next(s for s in data["sessions"] if s["id"] == SID)
    assert data["projects"][0]["id"] == p["id"]
    assert (row["project_id"], row["suggest_project"]) == (None, p["id"])
    assert store.project_of(SID) is None   # suggested, not moved


def test_pm_new_chat_project(client):
    p = make(client)
    d = pm_api.db()
    try:
        assert client.post("/api/pm/new-chat", json={"project_id": 999}).status_code == 400
        assert client.post("/api/pm/new-chat", json={"project_id": p["id"]}).status_code == 200
        assert d.get_meta("next_project") == p["id"]
    finally:
        d.set_meta("next_project", None)
        d.set_meta("rotate_now", None)


def test_old_database_is_migrated(tmp_path):
    db = sqlite3.connect(tmp_path / "hangar.db")
    db.executescript("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL); INSERT INTO kv VALUES ('a', '1');")
    db.commit()
    db.close()
    code = "from sidus import store; assert store.kv_get('a') == 1; assert store.add_project('p')['id'] == 1"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parent.parent,
                   env={**os.environ, "SIDUS_DATA_DIR": str(tmp_path)})
