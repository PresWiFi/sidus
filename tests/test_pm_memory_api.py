"""The Memory page's owner routes."""
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sidus.app import app
from sidus.pm import api, memory
from sidus.pm import db as pmdb
from sidus.pm.memory import OWNER


@pytest.fixture
def d(tmp_path, monkeypatch):
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(api, "_db", d)
    return d


def add(d, text="note", source="a"):
    return memory.add(d, text, author="x", channel="agent", source_id=source)


def ids(rows):
    return [r["id"] for r in rows]


def test_filters_and_pages_on_the_server(client, d):
    old = add(d, "old note", "old")
    decision = add(d, "decided", "decision/1")
    blank = add(d, "blank", "")
    new = [add(d, "new note", "new") for _ in range(205)]
    out = client.get("/api/pm/memory").json()
    assert ids(out["records"]) == new[::-1][:100] and out["more"]
    assert ids(out["timeline"]) == [decision] and not out["timeline_more"]
    assert {s["source_id"] for s in out["sources"]} == {"old", "decision/1", "", "new"}
    out = client.get("/api/pm/memory", params={"source": "old"}).json()
    assert ids(out["records"]) == [old] and not out["more"]
    assert ids(client.get("/api/pm/memory", params={"source": ""}).json()["records"]) == [blank]
    out = client.get("/api/pm/memory", params={"before": new[0]}).json()
    assert ids(out["records"]) == [blank, decision, old] and not out["more"]
    second = add(d, "decided again", "decision/2")
    out = client.get("/api/pm/memory", params={"limit": 1}).json()
    assert ids(out["timeline"]) == [second] and out["timeline_more"]
    out = client.get("/api/pm/memory", params={"limit": 1, "timeline_before": second}).json()
    assert ids(out["timeline"]) == [decision]
    assert ids(client.get("/api/pm/memory/search", params={"q": "note", "source": "old"}).json()["records"]) == [old]
    assert client.get("/api/pm/memory", params={"limit": 201}).status_code == 400


def test_access_log(client, d):
    assert client.get("/api/pm/memory").json()["access_log"] == []
    d.x("INSERT INTO mem_reads(who,query,at) VALUES('engineer','backups',1)")
    client.get("/api/pm/memory/search?q=x")   # the owner's own searches aren't logged
    assert client.get("/api/pm/memory").json()["access_log"] == [{"who": "engineer", "query": "backups", "at": 1}]


def test_state_and_graph(client, d):
    record = add(d)
    url = f"/api/pm/memory/{record}/state"
    assert client.patch(url, json={"state": "confirmed"}).json()["state"] == "confirmed"
    item = client.get("/api/pm/memory").json()["records"][0]["item"]
    assert ids(client.get(f"/api/pm/memory/graph/{item}").json()["nodes"]) == [item]
    assert client.patch(url, json={"state": "superseded"}).status_code == 400
    assert client.patch("/api/pm/memory/999/state", json={"state": "redacted"}).status_code == 404
    assert client.patch(url, json={"state": "redacted"}).json()["text"] is None
    assert client.get("/api/pm/memory/search?q=note").json()["records"] == []
    assert client.patch(url, json={"state": "confirmed"}).status_code == 400


def test_redaction_runs_off_the_event_loop_and_can_be_retried(client, d, monkeypatch):
    record = add(d)
    real, threads = memory.redact, []

    def busy(*a, **kw):
        threads.append(threading.current_thread())
        real(*a, **kw)
        raise RuntimeError("redaction is not complete.")

    monkeypatch.setattr(memory, "redact", busy)
    url = f"/api/pm/memory/{record}/state"
    r = client.patch(url, json={"state": "redacted"})
    assert (r.status_code, r.json()["detail"]) == (503, "redaction is not complete.")
    assert memory.get(d, OWNER, record)["state"] == "redacted"
    assert threads[0].name.startswith("asyncio_")   # to_thread's pool
    monkeypatch.setattr(memory, "redact", real)
    assert client.patch(url, json={"state": "redacted"}).status_code == 200


ROUTES = [("GET", "/api/pm/memory"), ("GET", "/api/pm/memory/search?q=note"), ("GET", "/api/pm/memory/graph/1"),
          ("PATCH", "/api/pm/memory/1/state")]


@pytest.mark.parametrize("method, url", ROUTES)
def test_only_the_owner_gets_in(anon, client, d, method, url):
    add(d)
    body = {"state": "withdrawn"} if method == "PATCH" else None
    task = d.create_task("T", "x", "engineer", "/tmp")
    d.set_task(task["id"], status="running", token="0" * 64)
    token = client.post("/api/integrations", json={"name": "memory-test"}).json()["token"]
    worker = TestClient(app, headers={"Authorization": "Bearer worker-token", "X-Sidus": "1"})
    integration = TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Sidus": "1"})
    assert anon.request(method, url, json=body).status_code == 401
    assert worker.request(method, url, json=body).status_code == 401
    assert integration.request(method, url, json=body).status_code == 403
    assert memory.get(d, OWNER, 1)["state"] == "unconfirmed"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_page_script_parses():
    js = Path(__file__).parents[1] / "sidus/static/memory.js"
    subprocess.run(["node", "--check", str(js)], check=True)
