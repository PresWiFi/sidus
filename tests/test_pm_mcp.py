import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient

from conftest import WORKSPACE
from sidus.app import app
from sidus.config import settings
from sidus.pm import api as pmapi, db as pmdb, mcp, runner as pmrunner
from sidus.pm.mcp import Server


def call(srv, name, **args):
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return r["result"]


def value(r):
    assert not r["isError"], r
    return json.loads(r["content"][0]["text"])


TASK = dict(title="Fix it", goal="Fix the bug.", criteria=["Tests pass"], why="fits", kind="read")
HARD = dict(difficulty="hard", risk="unclear design")


def test_delegate_finish_collect(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    d.set_meta("claude_pct", 20.0)
    pm = Server("manager", d)
    names = [t["name"] for t in pm.handle({"id": 1, "method": "tools/list"})["result"]["tools"]]
    assert names == ["workers", "delegate", "status", "collect", "cancel", "propose_merge", "request_deploy", "host_status", "backlog", "backlog_add", "backlog_remove", "review_hire", "ask_member", "answer"]
    w = value(call(pm, "workers"))
    pe = next(x for x in w["workers"] if x["id"] == "principal-engineer")
    assert pe["needs_approval_now"] is False and pe["homelab"] == "look up" and w["claude_5h_pct"] == 20.0 and w["max_running"] == 4
    assert all(x["id"] != "local-coder" for x in w["workers"])  # disabled workers are hidden
    tid = value(call(pm, "delegate", **TASK, **HARD, worker="principal-engineer", folder=str(tmp_path), minutes=30, tokens=50000))["task"]
    t = d.task(tid)
    assert (t["criteria"], t["minutes"], t["token_budget"], t["kind"], t["manager"]) == (["Tests pass"], 30, 50000, "read", "pm")
    assert call(pm, "delegate", **TASK, worker="nobody", folder=str(tmp_path))["isError"]
    assert call(pm, "delegate", **TASK, worker="reviewer", folder="/nope")["isError"]
    assert "isn't allowed to change project code" in call(pm, "delegate", **{**TASK, "kind": "code"}, worker="reviewer",
                                               folder=str(tmp_path))["content"][0]["text"]
    worker = Server("worker", d, tid)
    assert [t["name"] for t in worker.tools()] == ["finish", "request_hire", "ask_member", "answer"]
    assert call(worker, "delegate", **TASK, worker="reviewer", folder=str(tmp_path))["isError"]   # no workers of its own
    assert call(worker, "finish", summary="too early")["isError"]
    d.set_task(tid, status="running", started=100.0)
    assert value(call(pm, "collect", id=tid))["ended"] is False
    assert "limit is 8,000" in call(worker, "finish", summary="x" * 8001)["content"][0]["text"]     # said, not cut off
    assert call(worker, "finish", summary="s", tests=[{"command": "pytest"}])["isError"]
    r = call(worker, "finish", summary="Fixed and tested.", tests=[{"command": "pytest", "passed": True, "details": "9 passed"}])
    assert not r["isError"] and call(worker, "finish", summary="again")["isError"]
    assert value(call(pm, "collect", id=tid))["ended"] is False       # Sidus hasn't gathered the changes yet
    d.set_task(tid, collected=200.0, finished=160.0)
    got = value(call(pm, "collect", id=tid))
    assert got["ended"] and got["summary"] == "Fixed and tested." and got["tests"][0]["details"] == "9 passed" and got["minutes"] == 1.0
    assert call(pm, "propose_merge", id=tid, why="x")["isError"]       # no branch


def test_status_shows_screen_and_limits(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    pm = Server("manager", d, output=lambda t: "Running tests", manager="my laptop")
    tid = value(call(pm, "delegate", **TASK, worker="reviewer", folder=str(tmp_path)))["task"]
    d.set_task(tid, status="running")
    s = value(call(pm, "status", id=tid))
    assert s == {"id": tid, "title": TASK["title"], "status": "running", "worker": "Vega", "result": None, "branch": None}
    d.set_task(tid, result="Found it.\nMore.")
    assert value(call(pm, "status", id=tid))["result"] == "Found it."
    s = value(call(pm, "status", id=tid, detail=True))
    assert s["screen"] == "Running tests" and s["goal"] == "Fix the bug." and d.task(tid)["manager"] == "my laptop"
    s = value(call(pm, "status"))
    assert [t["id"] for t in s["open"]] == [tid] and s["paused"] is False
    assert not call(pm, "cancel", id=tid)["isError"] and call(pm, "cancel", id=tid)["isError"]


# ---------- over HTTP ----------

@pytest.fixture
def http(tmp_path, monkeypatch, anon):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    return pmapi.db(), lambda token, msg=ask: anon.post("/api/pm/mcp", json=msg, headers={"Authorization": f"Bearer {token}"} if token else {})


def test_tokens_decide_who_is_calling(http, client):
    d, post = http
    path = pmrunner.manager_token_file(settings.data_dir)
    assert oct(path.stat().st_mode)[-3:] == "600" and pmrunner.manager_token_file(settings.data_dir).read_text() == path.read_text()
    tools = lambda r: [t["name"] for t in r.json()["result"]["tools"]]  # noqa: E731
    assert "delegate" in tools(post(path.read_text()))
    assert post("").status_code == 401 and post("wrong").status_code == 401
    t = d.create_task("A", "a", "reviewer", str(WORKSPACE))
    mcp = pmrunner.job(t, d.agent("reviewer"), d, WORKSPACE / "agents", settings.data_dir).mcp
    token = Path(mcp["env"]["SIDUS_TOKEN_FILE"]).read_text()
    assert tools(post(token)) == ["finish", "request_hire", "ask_member", "answer"]
    d.set_task(t["id"], status="running")
    fin = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "finish", "arguments": {"summary": "ok"}}}
    assert not post(token, fin).json()["result"]["isError"] and d.task(t["id"])["status"] == "done"
    assert post(token).status_code == 401                      # its task is over
    assert "token" not in client.get(f"/api/pm/tasks/{t['id']}").json()
    assert all("token" not in x for x in client.get("/api/pm/tasks").json()["tasks"])


def test_worker_and_manager_tokens_cannot_change_denials(http, client, anon):
    d, post = http
    manager = pmrunner.manager_token_file(settings.data_dir).read_text()
    t = d.create_task("A", "a", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="running", token=hashlib.sha256(b"worker-token").hexdigest())
    for token in (manager, "worker-token"):
        r = anon.patch("/api/pm/agents/engineer", json={"denied": ["code"]},
                       headers={"Authorization": f"Bearer {token}", "X-Sidus": "1"})
        assert r.status_code == 401
    assert d.agent("engineer")["denied"] == []


def test_stdio_side_forwards_and_waits(tmp_path):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.headers["Authorization"], self.headers["X-Sidus-Manager"], msg))
            ended = sum(m["method"] == "tools/call" for *_, m in seen) > 1
            text = json.dumps({"ended": ended}, indent=1)
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [{"type": "text", "text": text}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    (tmp_path / "token").write_text("abc\n")
    env = dict(os.environ, SIDUS_URL=f"http://127.0.0.1:{srv.server_port}", SIDUS_TOKEN_FILE=str(tmp_path / "token"), SIDUS_MANAGER="pm")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}, {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "collect", "arguments": {"id": 1, "wait": 20}}}]
    r = subprocess.run([sys.executable, "-m", "sidus.pm.mcp", "manager"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                       text=True, capture_output=True, env=env, timeout=40, cwd=Path(__file__).parents[1])
    srv.shutdown()
    out = [json.loads(line) for line in r.stdout.splitlines()]
    assert [m["id"] for m in out] == [1, 2] and '"ended": true' in out[1]["result"]["content"][0]["text"]
    assert seen[0][:2] == ("Bearer abc", "pm") and len(seen) == 3          # asked again until it had ended


def test_stdio_side_without_sidus(monkeypatch):
    monkeypatch.setattr(mcp, "OUTAGE", 0)
    monkeypatch.setenv("SIDUS_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("SIDUS_TOKEN", "x")
    assert "Can't reach Sidus" in mcp.forward({"id": 5, "method": "ping"})["error"]["message"]


def _sidus(port, fail=0):
    """A stand-in server. It drops the first `fail` requests without answering."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(msg)
            if len(seen) <= fail:
                self.close_connection = True
                return
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def test_relay_survives_restart_failed_request_and_kill(monkeypatch, tmp_path):
    srv, seen = _sidus(0)
    port = srv.server_port
    monkeypatch.setattr(pmrunner, "sidus_url", lambda: f"http://127.0.0.1:{port}")
    spec = pmrunner._mcp_server("worker", SIDUS_TOKEN="x")
    assert not any("sidus" in a for a in [spec["command"], *spec["args"]])
    p = subprocess.Popen([spec["command"], *spec["args"]], env={**os.environ, **spec["env"]}, cwd=tmp_path, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def ask(i, method="ping", **params):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    try:
        assert ask(1)["result"] == {}
        srv.shutdown()
        srv.server_close()
        again = []   # Sidus comes back while finish() is being sent, and drops the first try
        timer = threading.Timer(1, lambda: again.extend(_sidus(port, fail=1)))
        timer.start()
        assert ask(2, "tools/call", name="finish", arguments={})["result"] == {}
        timer.join()
        srv, seen = again
        assert len(seen) == 2
        # A request that may have got through and isn't safe to repeat: an error, and the relay stays up.
        srv.shutdown()
        srv.server_close()
        srv, seen = _sidus(port, fail=1)
        assert "Can't reach Sidus" in ask(3, "tools/call", name="delegate")["error"]["message"] and len(seen) == 1
        [child] = psutil.Process(p.pid).children()
        child.kill()
        child.wait(10)
        assert ask(4)["result"] == {}
        p.stdin.close()
        assert p.wait(15) == 0
    finally:
        p.kill()
        srv.shutdown()


def test_agents_cannot_merge_all(http, client):
    d, post = http
    manager = pmrunner.manager_token_file(settings.data_dir).read_text()
    t = d.create_task("A", "a", "reviewer", str(WORKSPACE))
    d.set_task(t["id"], status="running", token=hashlib.sha256(b"worker-token").hexdigest())
    anon = TestClient(app, headers={"X-Sidus": "1"})
    for token in (manager, "worker-token"):
        assert post(token).status_code == 200                               # a real token, but not for this
        h = {"Authorization": f"Bearer {token}"}
        assert anon.post("/api/pm/merge-all", json={"ids": []}, headers=h).status_code == 401
        assert anon.get("/api/pm/merge-all", headers=h).status_code == 401
        names = [x["name"] for x in post(token).json()["result"]["tools"]]
        assert [n for n in names if "merge" in n] in ([], ["propose_merge"])
        for name in ("merge_all", "merge-all", "merge"):
            r = post(token, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}).json()
            assert "error" in r or r["result"].get("isError")
    client.headers.pop("X-Sidus")
    assert client.post("/api/pm/merge-all", json={"ids": []}).status_code == 403
    client.headers["X-Sidus"] = "1"
    assert client.post("/api/pm/merge-all", json={"ids": []}).json() == {"results": []}
