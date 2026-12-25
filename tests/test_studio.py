import time

import pytest

from sidus import integrations, store, studio, tmux
from sidus.pm import api as pmapi
from conftest import WORKSPACE


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    from sidus.pm import db as pmdb
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))


def tab(name, agent="claude", status="busy", claude_id=None, label=None):
    return {"name": name, "agent": agent, "claude": {"status": status} if status else None,
            "claude_id": claude_id, "label": label, "created": int(time.time()) - 100}


def add(title, **fields):
    d = pmapi.db()
    t = d.create_task(title, "SECRET-GOAL", "reviewer", str(WORKSPACE), criteria=["SECRET-CRITERIA"])
    d.set_task(t["id"], **fields)
    return t["id"]


def test_needs_sign_in(anon):
    assert anon.get("/api/studio/state").status_code == 401


def test_closed_to_integration_tokens(anon):
    token = integrations.create("studio test")
    try:
        r = anon.get("/api/studio/state", headers={"Authorization": f"Bearer {token['token']}"})
        assert r.status_code == 403
    finally:
        store.delete_integration_token(token["id"])


def test_state(client, monkeypatch):
    now = time.time()
    add("Older", status="done", finished=now - 500, result="old")
    done = add("Latest", status="done", finished=now - 5, result="x" * 1000, tokens=4242, token="hash")
    running = add("Running", status="running", started=now, session="task-9")
    merge = add("Merge me", status="done", finished=now - 900, merge="proposed")
    tabs = [tab("task-9", status="waiting"), tab("free", agent="codex", status="idle", label="Scratch"),
            tab("pm"), tab("sh", agent=None, status=None), tab("oc", agent="opencode")]
    monkeypatch.setattr(tmux, "list_sessions", lambda: tabs)
    r = client.get("/api/studio/state")
    assert r.status_code == 200
    data = r.json()
    for secret in ("SECRET-", "4242", '"token', '"brief"', '"hash"'):
        assert secret not in r.text
    a = next(a for a in data["agents"] if a["id"] == "reviewer")
    assert [t["id"] for t in a["tasks"]] == [running, merge]
    assert a["tasks"][0]["waiting"] and a["tasks"][0]["session"] == "task-9"
    assert a["last"]["id"] == done and len(a["last"]["result"]) == studio.RESULT_MAX
    assert "sessions" not in data and "Scratch" not in r.text
    assert [a["tab"]["status"] for a in data["agents"] if a["is_pm"]] == ["busy"]
    assert [(n["kind"], n["id"]) for n in data["needs"]] == [("merge", merge)]


def test_disabled_agents_left_out(client, monkeypatch):
    monkeypatch.setattr(tmux, "list_sessions", lambda: [])
    pmapi.db().x("UPDATE agents SET enabled=0 WHERE id='reviewer'")
    assert "reviewer" not in [a["id"] for a in client.get("/api/studio/state").json()["agents"]]
