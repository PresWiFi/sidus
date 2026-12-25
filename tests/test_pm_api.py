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
    assert "edited" in pmapi.db().touched(pmapi.db().agent("local-coder"))   # a template undo keeps the worker


def test_task_flow_approve_cancel(client, monkeypatch):
    bad = client.post("/api/pm/tasks", json={"title": "t", "brief": "b", "agent": "reviewer", "cwd": "/etc"})
    assert bad.status_code == 400
    t = client.post("/api/pm/tasks", json={"title": "Review", "brief": "Look.", "agent": "reviewer",
                                           "cwd": str(WORKSPACE), "kind": "read"}).json()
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


def test_chat_marks_handoffs_and_reports(client, tmp_path, monkeypatch):
    import json
    from sidus.config import settings
    monkeypatch.setattr(settings, "claude_dir", tmp_path / "cl")
    proj = tmp_path / "cl" / "projects" / "-ws"
    proj.mkdir(parents=True)
    t = pmapi.db().create_task("Restock", "b", "reviewer", str(WORKSPACE))
    lines = [
        {"type": "user", "message": {"role": "user", "content": "Add restock"}, "timestamp": "2026-12-17T10:00:00Z"},
        {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": [
            {"type": "text", "text": "Handing it to Rigel."},
            {"type": "tool_use", "id": "tu1", "name": "mcp__sidus__delegate", "input": {"title": "Restock", "worker": "local-coder"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": json.dumps({"task": t["id"], "status": "handed off"})}]}},
        {"type": "user", "message": {"role": "user", "content": f'[Sidus] Task #{t["id"]} "Restock" is done (Rigel). Summary: ok'}},
    ]
    (proj / "abc.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    items = pmapi.chat_items("abc")
    assert [i["role"] for i in items] == ["user", "assistant", "handoff", "report"]
    assert items[2]["task"] == items[3]["task"] == t["id"]
    assert pmapi.chat_items("missing") == [] and pmapi.chat_items(None) == []
    monkeypatch.setattr(pmapi.tmux, "send_text", lambda *a, **k: (_ for _ in ()).throw(pmapi.tmux.TmuxError("no pm")))
    assert client.post("/api/pm/send", json={"text": "hi"}).status_code == 400
    assert client.post("/api/pm/send", json={"text": "  "}).status_code == 400


def test_uploads_folder(client):
    r = client.post("/api/chat/uploads").json()
    from pathlib import Path
    assert Path(r["dir"]).is_dir() and "/.sidus/uploads/" in r["dir"]
    up = client.post("/api/files/upload", params={"dir": r["dir"], "name": "shot.png"}, content=b"\x89PNG")
    assert up.status_code == 200 and up.json()["path"].endswith("shot.png")


def test_chat_history_and_new_chat(client, tmp_path):
    d = pmapi.db()
    note = tmp_path / "note.md"
    note.write_text("## Open\n- nothing\n")
    d.chat_seen("aaaa1111", 100)
    d.end_chat("aaaa1111", 200, str(note), "Fix the thing")
    d.chat_seen("bbbb2222", 300)
    chats = client.get("/api/pm/chats").json()["chats"]
    assert [c["claude_id"] for c in chats] == ["bbbb2222", "aaaa1111"]
    one = client.get("/api/pm/chats/aaaa1111").json()
    assert one["note"].startswith("## Open") and one["chat"]["title"] == "Fix the thing"
    assert client.get("/api/pm/chats/nope!").status_code == 404
    assert client.get("/api/pm/chats/cccc3333").status_code == 404
    assert client.post("/api/pm/new-chat").json()["ok"] and d.get_meta("rotate_now")
    d.set_meta("rotation", {"path": "x"})
    assert client.post("/api/pm/new-chat").status_code == 409


def test_usage_for_the_pm_skips_old_readings(monkeypatch):
    import time
    from datetime import datetime, timezone
    kv = {"last_usage": {"limits": [{"key": "five_hour", "utilization": 5.0}, {"key": "seven_day", "utilization": 72.0}],
                         "fetched_at": datetime.now(timezone.utc).isoformat()},
          "last_codex_usage": {"as_of": time.time(), "windows": [{"window_minutes": 10080, "used_percent": 3.0}]}}
    monkeypatch.setattr(pmapi, "kv_get", lambda k, d=None: kv.get(k, d))
    assert pmapi.usage() == {"claude_7d_pct": 72.0, "chatgpt_7d_pct": 3.0}
    kv["last_codex_usage"]["as_of"] = 0
    kv["last_usage"] = None
    assert pmapi.usage() == {}


def test_chat_poll_sends_only_changes(client, monkeypatch):
    out = {"session": "pm", "status": "idle", "rotation": False, "items": [{"role": "user", "text": "hi " * 2000}]}
    monkeypatch.setattr(pmapi, "pm_chat", lambda: dict(out))
    r = client.get("/api/pm/chat", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and len(r.json()["items"]) == 1
    same = client.get("/api/pm/chat", params={"rev": r.json()["rev"]}).json()
    assert same["unchanged"] and "items" not in same
    out["status"] = "busy"
    assert client.get("/api/pm/chat", params={"rev": r.json()["rev"]}).json()["items"]
