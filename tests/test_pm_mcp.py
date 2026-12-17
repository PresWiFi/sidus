import json
import os
import subprocess
import sys

from sidus.pm import db as pmdb
from sidus.pm.mcp import Server


def call(srv, name, **args):
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return r["result"]


def test_pm_delegate_then_worker_finish(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.set_meta("claude_pct", 20.0)
    pm = Server("pm", d)
    assert [t["name"] for t in pm.handle({"id": 1, "method": "tools/list"})["result"]["tools"]][:2] == ["workers", "delegate"]
    w = json.loads(call(pm, "workers")["content"][0]["text"])
    pe = next(x for x in w["workers"] if x["id"] == "principal-engineer")
    assert pe["needs_approval_now"] is False and w["claude_5h_pct"] == 20.0
    assert all(x["id"] != "local-coder" for x in w["workers"])  # disabled workers are hidden
    r = call(pm, "delegate", title="Fix it", brief="Fix the bug.", worker="principal-engineer", cwd=str(tmp_path))
    tid = json.loads(r["content"][0]["text"])["task"]
    assert call(pm, "delegate", title="x", brief="y", worker="nobody", cwd=str(tmp_path))["isError"]
    worker = Server("worker", d, tid)
    assert call(worker, "finish", summary="too early")["isError"]  # not running yet
    d.set_task(tid, status="running")
    r = call(worker, "finish", summary="Fixed and tested.", status="done")
    assert not r["isError"] and d.task(tid)["status"] == "done" and d.task(tid)["result"] == "Fixed and tested."
    assert call(worker, "finish", summary="again")["isError"]
    assert call(pm, "delegate", title="x", brief="y", worker="reviewer", cwd="/nope")["isError"]


def test_stdio_roundtrip(tmp_path):
    env = dict(os.environ, SIDUS_PM_DB=str(tmp_path / "pm.db"))
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    out = subprocess.run([sys.executable, "-m", "sidus.pm.mcp", "worker"], input="\n".join(map(json.dumps, msgs)) + "\n",
                         capture_output=True, text=True, env=env, timeout=20)
    lines = [json.loads(l) for l in out.stdout.splitlines()]
    assert [l["id"] for l in lines] == [1, 2]
    assert lines[1]["result"]["tools"][0]["name"] == "finish"
