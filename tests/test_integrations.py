"""Integration tokens: read-only, only on the listed routes, hashed, revocable (integrations.py)."""
import json
import re
import time

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from conftest import WORKSPACE
from sidus import auth, integrations, store
from sidus.app import app
from sidus.pm import api as pmapi, db as pmdb

READ = {("GET", "/api/v1/sessions"), ("GET", "/api/v1/attention"), ("GET", "/api/v1/machines"), ("GET", "/api/v1/tasks")}
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
SECRET = "sk-ant-oat01-" + "Zq9" * 12


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    yield
    for t in store.integration_tokens():
        store.delete_integration_token(t["id"])


@pytest.fixture
def token(client):
    r = client.post("/api/integrations", json={"name": "Dashboard"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def bearer(token, **headers):
    return TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Sidus": "1", **headers}, follow_redirects=False)


def flat(routes):
    """Every route, including those inside routers FastAPI keeps nested."""
    for r in routes:
        inner = getattr(getattr(r, "original_router", None), "routes", None)
        yield from flat(inner) if inner else [r]


def test_every_route_and_websocket_rejects_the_token(token):
    c, http, sockets, opened = bearer(token), 0, 0, set()
    # As the signed-in owner too: the token must not ride along with a cookie.
    both = bearer(token)
    both.cookies.set(auth.COOKIE, auth.make_token())
    for r in flat(app.routes):
        assert isinstance(r, (Route, WebSocketRoute, Mount)), f"Unknown kind of route, teach this test about it: {r!r}"
        path = re.sub(r"\{[^}]*\}", "1", r.path)
        if isinstance(r, WebSocketRoute):
            sockets += 1
            for x in (c, both):
                with pytest.raises(WebSocketDisconnect) as e, x.websocket_connect(path):
                    pass
                assert e.value.code == 4403
            continue
        if isinstance(r, Mount):
            path += "/app.js"
        for m in METHODS:
            http += 1
            if (m, path) in READ:
                assert c.request(m, path).status_code == 200
                opened.add((m, path))
                continue
            for x in (c, both):
                got = x.request(m, path)
                assert got.status_code == 403, f"{m} {path}: {got.status_code}"
                if m != "HEAD":
                    assert got.json()["detail"] == "Integration tokens can't use this route"
    assert opened == READ == integrations.READ_ROUTES
    assert sockets >= 1 and http > 100 * len(METHODS)
    paths = {r.path for r in flat(app.routes)}
    assert {"/api/pm/mcp", "/api/tmux/{name}/send", "/api/login", "/api/integrations", "/"} <= paths


def test_a_route_added_later_is_closed(token):
    before = list(app.router.routes)
    app.add_api_route("/api/v1/later", lambda: {"ok": True})
    app.add_api_route("/open", lambda: {"ok": True})

    @app.websocket("/ws/later")
    async def later(ws):
        await ws.accept()
    try:
        c = bearer(token)
        assert c.get("/api/v1/later").status_code == c.get("/open").status_code == 403
        with pytest.raises(WebSocketDisconnect), c.websocket_connect("/ws/later"):
            pass
    finally:
        app.router.routes[:] = before


@pytest.mark.parametrize("path", ["/api/v1/sessions/", "/api/v1/sessions/x", "/api/v1//sessions", "//api/v1/sessions",
                                  "/api/v1/../sessions", "/API/v1/sessions", "/api/v1/sessions%2f..", "/nope"])
def test_only_exact_paths(token, path):
    assert bearer(token).get("http://testserver" + path).status_code == 403


def test_token_works_only_as_a_bearer_header(anon, token):
    path = "/api/v1/sessions"
    assert anon.get(path).status_code == 401
    assert anon.get(path, params={"token": token, "access_token": token}).status_code == 401
    for h in ({"Authorization": token}, {"Authorization": f"Basic {token}"}, {"Authorization": f"Bearer x {token}"},
              {"X-Api-Key": token}, {"Cookie": f"{auth.COOKIE}={token}"}):
        assert anon.get(path, headers=h).status_code == 401, h
    assert anon.get(path, headers=[("Authorization", "Bearer x"), ("Authorization", f"Bearer {token}")]).status_code == 401
    assert bearer(integrations.PREFIX + "wrong").get(path).status_code == 401


def test_stored_hashed_and_shown_once(client, token):
    dump = "\n".join(store._db.iterdump())
    assert token not in dump and token.removeprefix(integrations.PREFIX) not in dump
    assert integrations._hash(token) in dump
    r = client.get("/api/integrations")
    assert token not in r.text and integrations._hash(token) not in r.text
    assert [(t["name"], t["scope"]) for t in r.json()["tokens"]] == [("Dashboard", "read")]


def test_revoking_works_on_the_next_request(client, token):
    other = client.post("/api/integrations", json={"name": "Other"}).json()
    c = bearer(token)
    assert c.get("/api/v1/tasks").status_code == 200
    mine = client.get("/api/integrations").json()["tokens"][0]
    assert mine["last_used"]
    assert client.delete(f"/api/integrations/{mine['id']}").status_code == 200
    assert c.get("/api/v1/tasks").status_code == 401
    assert bearer(other["token"]).get("/api/v1/tasks").status_code == 200
    assert client.delete(f"/api/integrations/{mine['id']}").status_code == 404


def test_only_the_owner_manages_tokens(anon, client):
    assert anon.get("/api/integrations").status_code == 401
    assert anon.post("/api/integrations", json={"name": "x"}).status_code == 401
    assert client.post("/api/integrations", json={"name": "x"}, headers={"X-Sidus": ""}).status_code == 403
    for name in ("", "   ", "x" * 61):
        assert client.post("/api/integrations", json={"name": name}).status_code == 400
    for i in range(integrations.MAX_TOKENS):
        assert client.post("/api/integrations", json={"name": f"t{i}"}).status_code == 200
    assert client.post("/api/integrations", json={"name": "more"}).status_code == 400
    assert integrations.create("hook", "hook")["id"]     # hook tokens aren't listed here, so they have their own limit
    client.delete(f"/api/integrations/{client.get('/api/integrations').json()['tokens'][0]['id']}")
    assert client.post("/api/integrations", json={"name": "more"}).status_code == 200


# ---------- what the answers hold ----------

FIELDS = {
    "sessions": {"id", "title", "agent", "state", "folder", "started", "updated", "archived"},
    "attention": {"kind", "id", "title", "since", "link"},
    "machines": {"id", "name", "sidus_version", "open_sessions", "working", "waiting"},
    "tasks": {"id", "title", "status", "kind", "agent", "agent_name", "agent_role", "after", "merge", "verdict",
              "review_of", "retry_of", "session_id", "created", "started", "finished", "tokens", "cost_usd"},
}


@pytest.fixture
def busy(monkeypatch, tmp_path):
    """Sidus with something in every list, and a marker or a secret in every field that must not get out."""
    now = time.time()
    log = {"id": "sid-1", "title": "LEAK first prompt", "named": False, "first_prompt": "LEAK", "last_prompt": "LEAK",
           "cwd": "/LEAK/shop", "git_branch": "LEAK", "updated": now, "started": now - 60, "agent": "claude"}
    old = {**log, "id": "sid-2", "title": f"Fix login {SECRET}", "named": True, "updated": now - 500}
    tab = {"name": "LEAK-tmux", "created": int(now) - 60, "activity": int(now), "claude_id": "sid-1", "label": None,
           "cwd": "/LEAK/shop", "claude": {"status": "waiting", "pid": 1, "name": "LEAK"}, "command": "LEAK", "agent": "claude",
           "launch": {"agent": "claude", "ollama": {"server": "LEAK", "model": "LEAK"}}}
    new = {**tab, "name": "LEAK-2", "claude_id": None, "label": "Build", "claude": {"status": "busy"}}
    monkeypatch.setattr(integrations.index, "list", lambda: [log, old])
    monkeypatch.setattr(integrations.codex_index, "list", lambda: [])
    monkeypatch.setattr(integrations.tmux, "list_sessions", lambda *a, **k: [tab, new])
    monkeypatch.setattr(integrations.tmux, "capture", lambda *a, **k: "LEAK screen")
    d = pmapi.db()

    def task(title, **f):
        t = d.create_task(title, "LEAK brief", "engineer", str(WORKSPACE), kind="read", criteria=["LEAK"])
        return d.set_task(t["id"], session="LEAK", result="LEAK", token="LEAK", worktree="/LEAK", branch="LEAK", **f)
    task("Approve me", status="needs_ok")
    task(f"Stuck, password={SECRET}", status="needs_you")
    task("Merge me", status="done", merge="proposed", merge_note="LEAK", conversation="sid-2")
    task("A run", status="needs_you", scheduled="nightly")
    d.x("INSERT INTO hire_requests (requester, task, role, why, workload, tier, status, config, created) "
        "VALUES ('engineer', 1, 'Tester', 'LEAK', 'LEAK', 'plan', 'owner', ?, ?)",
        (json.dumps({"tier": "plan", "month_tokens": 1, "model": "LEAK"}), now))
    from sidus.pm import threads
    th = d.x("INSERT INTO threads (opener, subject, status, created, updated) VALUES ('engineer', 'Which port?', 'open', ?, ?)",
             (now, now))
    d.x("INSERT INTO thread_messages (thread, sender, recipient, kind, text, ts, state) "
        "VALUES (?, 'engineer', 'owner', 'question', 'LEAK', ?, 'pending')", (th, now))
    assert threads.listing(d)[0]["needs_you"]
    jobs = integrations.jobs
    db_file = tmp_path / "agents.db"
    con = jobs.adb.connect(db_file, shared=True)
    monkeypatch.setattr(jobs, "DB_PATH", db_file)
    monkeypatch.setattr(jobs, "_con", con)
    jobs.adb.add_event(con, "nightly", "LEAK", "attention", reply=True)
    con.execute("INSERT INTO runs (agent, started, ended, status) VALUES ('backup', ?, ?, 'failed')", (now - 9, now - 5))
    con.commit()


def test_answers_hold_only_the_documented_fields_and_no_secrets(busy, token):
    c = bearer(token)
    got = {}
    for key, fields in FIELDS.items():
        r = c.get(f"/api/v1/{key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert "LEAK" not in r.text and SECRET not in r.text and token not in r.text and str(WORKSPACE) not in r.text
        got[key] = r.json()[key]
        assert got[key] and all(set(x) == fields for x in got[key]), key
    assert [(s["id"], s["state"], s["title"], s["folder"]) for s in sorted(got["sessions"], key=lambda s: s["state"])] == [
        ("sid-2", "stopped", "Fix login [hidden]", "shop"), ("sid-1", "waiting", None, "shop"), (None, "working", "Build", "shop")]
    assert sorted(a["kind"] for a in got["attention"]) == sorted(
        ["session", "task_approval", "task_blocked", "merge", "hire", "question", "job", "job_failing"])
    assert (got["machines"][0]["open_sessions"], got["machines"][0]["waiting"]) == (2, 1)
    assert next(t for t in got["tasks"] if t["merge"])["session_id"] == "sid-2"


def test_task_filter_and_limits(busy, token):
    c = bearer(token)
    assert {t["status"] for t in c.get("/api/v1/tasks?status=open").json()["tasks"]} == {"needs_ok", "needs_you"}
    assert c.get("/api/v1/tasks?status=nope").status_code == 400
    assert len(c.get("/api/v1/tasks?limit=1").json()["tasks"]) == 1
    assert len(c.get("/api/v1/sessions?limit=1").json()["sessions"]) == 1


QUESTION = "Which port does the hidden-question server listen on?"


def test_question_text_is_in_no_answer(token, monkeypatch):
    from sidus.pm import adapters, threads
    d = pmapi.db()
    tid = threads._open(d, "engineer", QUESTION, None)
    d.x("INSERT INTO thread_messages (thread, sender, recipient, kind, text, ts, state) "
        "VALUES (?, 'engineer', 'owner', 'question', ?, ?, 'pending')", (tid, QUESTION, time.time()))

    def answer(status):
        t = d.create_task(f"Answer Ada: {QUESTION}", "brief", "engineer", str(WORKSPACE), kind="read", thread=tid)
        return d.set_task(t["id"], status=status, conversation=f"conv-{t['id']}")
    running, asks, stuck = answer("running"), answer("needs_ok"), answer("needs_you")
    old = answer("failed")     # its retry cleared the conversation: only the tab's label says which task it was
    d.set_task(old["id"], conversation=None)
    label = lambda t: adapters.base.label(t, {"nick": "Ada"})
    log = lambda sid, title: {"id": sid, "title": title[:40], "full_title": title, "named": True, "cwd": "/w",
                              "updated": time.time(), "started": 0, "agent": "claude"}
    monkeypatch.setattr(integrations.index, "list", lambda: [
        log(running["conversation"], QUESTION), log("conv-old", label(old)), log("renamed", label(running))])
    monkeypatch.setattr(integrations.codex_index, "list", lambda: [])
    monkeypatch.setattr(integrations.tmux, "list_sessions", lambda *a, **k: [
        {"name": f"task-{asks['id']}", "claude_id": None, "label": QUESTION, "cwd": "/w", "created": 0, "activity": 0,
         "claude": {"status": "waiting"}}])
    c = bearer(token)
    for _, path in sorted(READ):
        assert "hidden-question" not in c.get(path).text, path
    kinds = {a["kind"] for a in c.get("/api/v1/attention").json()["attention"]}
    assert {"question", "session", "task_approval", "task_blocked"} <= kinds


@pytest.mark.parametrize("cut", [60, 80, 117, 200])
def test_a_secret_cut_by_truncation_is_hidden(token, monkeypatch, cut):
    from sidus.pm import adapters
    from sidus.sessions import Session
    title = "x " * ((cut - 12) // 2) + SECRET      # the cut lands a few characters into the secret
    s = Session("s1", WORKSPACE, "w", custom_title=title)
    label = adapters.base.label({"id": 1, "title": title}, {"nick": "Ada"})
    monkeypatch.setattr(integrations.index, "list", lambda: [s.summary()])
    monkeypatch.setattr(integrations.codex_index, "list", lambda: [])
    monkeypatch.setattr(integrations.tmux, "list_sessions", lambda *a, **k: [])
    assert "sk-ant" not in bearer(token).get("/api/v1/sessions").text
    assert "sk-ant" not in label
    assert "sk-ant" not in pmdb.clean_agent({"nick": title})["nick"]


def test_hire_and_idless_chat_links(busy, client, token):
    web = client.get("/api/integrations/attention").json()["items"]
    assert next(a for a in web if a["kind"] == "hire")["link"] == "#/tasks"
    assert next(a for a in web if a["kind"] == "session")["tmux"] == "LEAK-tmux"


def test_waiting_chat_without_an_id_opens_its_terminal_for_the_owner_only(client, token, monkeypatch):
    monkeypatch.setattr(integrations.index, "list", lambda: [])
    monkeypatch.setattr(integrations.codex_index, "list", lambda: [])
    monkeypatch.setattr(integrations.tmux, "list_sessions", lambda *a, **k: [
        {"name": "cc-new", "claude_id": None, "label": "Build", "cwd": "/w", "created": 0, "activity": 0,
         "claude": {"status": "waiting"}}])
    web = client.get("/api/integrations/attention").json()["items"]
    assert [(a["link"], a["tmux"]) for a in web] == [("#/t/cc-new", "cc-new")]
    r = bearer(token).get("/api/v1/attention")
    assert r.json()["attention"][0]["link"] == "#/" and "cc-new" not in r.text
