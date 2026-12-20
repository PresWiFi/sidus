import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from conftest import WORKSPACE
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


def test_delegate_finish_collect(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.set_meta("claude_pct", 20.0)
    pm = Server("manager", d)
    names = [t["name"] for t in pm.handle({"id": 1, "method": "tools/list"})["result"]["tools"]]
    assert names == ["workers", "delegate", "status", "collect", "cancel", "propose_merge"]
    w = value(call(pm, "workers"))
    pe = next(x for x in w["workers"] if x["id"] == "principal-engineer")
    assert pe["needs_approval_now"] is False and pe["homelab"] and w["claude_5h_pct"] == 20.0 and w["max_running"] == 4
    assert all(x["id"] != "local-coder" for x in w["workers"])  # disabled workers are hidden
    tid = value(call(pm, "delegate", **TASK, worker="principal-engineer", folder=str(tmp_path), minutes=30, tokens=50000))["task"]
    t = d.task(tid)
    assert (t["criteria"], t["minutes"], t["token_budget"], t["kind"], t["manager"]) == (["Tests pass"], 30, 50000, "read", "pm")
    assert call(pm, "delegate", **TASK, worker="nobody", folder=str(tmp_path))["isError"]
    assert call(pm, "delegate", **TASK, worker="reviewer", folder="/nope")["isError"]
    assert "isn't in a git repository" in call(pm, "delegate", **{**TASK, "kind": "code"}, worker="reviewer",
                                               folder=str(tmp_path))["content"][0]["text"]
    worker = Server("worker", d, tid)
    assert [t["name"] for t in worker.tools()] == ["finish"]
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


def test_pick_by_role_and_platform(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    pm = Server("manager", d)
    give = lambda **kw: call(pm, "delegate", **TASK, folder=str(tmp_path), **kw)  # noqa: E731
    assert value(give(role="engineer"))["worker"] == "principal-engineer"      # both fit and cost the same: first on the team
    assert value(give(role="engineer"))["worker"] == "engineer"                # now the less busy one
    assert value(give(platform="codex"))["worker"] == "refactorer"
    d.update_agent("tester", {"enabled": True})
    d.update_agent("builder", {"enabled": True})
    assert value(give(platform="OpenRouter"))["worker"] == "tester"            # free before paid
    assert give(role="astronaut")["isError"] and give()["isError"]


def test_status_shows_screen_and_limits(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    pm = Server("manager", d, output=lambda t: "Running tests", manager="my laptop")
    tid = value(call(pm, "delegate", **TASK, worker="reviewer", folder=str(tmp_path)))["task"]
    d.set_task(tid, status="running")
    s = value(call(pm, "status", id=tid))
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
    token = pmrunner.job(t, d.agent("reviewer"), d, WORKSPACE / "agents", settings.data_dir).mcp["env"]["SIDUS_TOKEN"]
    assert tools(post(token)) == ["finish"]
    d.set_task(t["id"], status="running")
    fin = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "finish", "arguments": {"summary": "ok"}}}
    assert not post(token, fin).json()["result"]["isError"] and d.task(t["id"])["status"] == "done"
    assert post(token).status_code == 401                      # its task is over
    assert "token" not in client.get(f"/api/pm/tasks/{t['id']}").json()
    assert all("token" not in x for x in client.get("/api/pm/tasks").json()["tasks"])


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
