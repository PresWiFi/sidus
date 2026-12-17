import pytest

from sidus.pm import api as pmapi
from conftest import WORKSPACE


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    from sidus.pm import db as pmdb
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))


def test_needs_sign_in(anon):
    assert anon.get("/api/pm/agents").status_code == 401


def test_agents_edit_and_soul(client, tmp_path):
    r = client.get("/api/pm/agents").json()
    assert r["agents"][0]["nick"] == "Polaris"
    r = client.patch("/api/pm/agents/local-coder", json={"nick": "Bolt", "color": "#be185d"})
    assert r.status_code == 200 and r.json()["nick"] == "Bolt"
    assert client.patch("/api/pm/agents/local-coder", json={"color": "nope"}).status_code == 400
    assert client.patch("/api/pm/agents/ghost", json={"nick": "x"}).status_code == 404
    s = client.get("/api/pm/agents/local-coder/soul").json()
    assert s["text"].startswith("# Bolt") and not s["custom"]
    s = client.put("/api/pm/agents/local-coder/soul", json={"text": "# Bolt\nQuick and terse.\n"}).json()
    assert s["custom"] and (tmp_path / "agents" / "local-coder" / "SOUL.md").read_text() == "# Bolt\nQuick and terse.\n"
    assert client.delete("/api/pm/agents/local-coder/soul").json()["custom"] is False


def test_task_flow_approve_cancel(client, monkeypatch):
    bad = client.post("/api/pm/tasks", json={"title": "t", "brief": "b", "agent": "reviewer", "cwd": "/etc"})
    assert bad.status_code == 400
    t = client.post("/api/pm/tasks", json={"title": "Review", "brief": "Look.", "agent": "reviewer",
                                           "cwd": str(WORKSPACE)}).json()
    assert t["status"] == "waiting"
    assert client.post(f"/api/pm/tasks/{t['id']}/approve", json={}).status_code == 400  # not waiting for OK yet
    pmapi.db().set_task(t["id"], status="needs_ok")
    r = client.post(f"/api/pm/tasks/{t['id']}/approve", json={"agent": "principal-engineer"}).json()
    assert r["status"] == "queued" and r["agent"] == "principal-engineer" and r["approved"]
    assert client.post(f"/api/pm/tasks/{t['id']}/cancel").json()["status"] == "cancelled"
    assert client.post(f"/api/pm/tasks/{t['id']}/cancel").status_code == 400
    ev = client.get("/api/pm/activity").json()["events"]
    assert [e["kind"] for e in ev][:3] == ["task", "approval", "task"]


def test_claude_pct_freshness(monkeypatch):
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    u = {"limits": [{"key": "five_hour", "utilization": 22.0}], "fetched_at": now.isoformat()}
    monkeypatch.setattr(pmapi, "kv_get", lambda k, d=None: u)
    assert pmapi.claude_pct() == 22.0
    u["fetched_at"] = (now - timedelta(hours=1)).isoformat()
    assert pmapi.claude_pct() is None
