import pytest

from sidus.pm import api as pmapi
from sidus.pm import waiting
from sidus.pm import adapters, db as pmdb
from sidus.pm import hires, policy, routing, sandbox, souls
from sidus.pm.mcp import Server
from sidus.pm.runner import Runner
from sidus.providers import ollama
from conftest import WORKSPACE


@pytest.fixture(autouse=True)
def d(tmp_path, monkeypatch):
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    (WORKSPACE / "proj").mkdir(exist_ok=True)
    return d


def task(d, agent="engineer"):
    t = d.create_task("t", "b", agent, str(WORKSPACE / "proj"))
    d.set_task(t["id"], status="running")
    return t["id"]


def worker(d, agent="engineer"):
    return Server("worker", d, task(d, agent), workspaces=[str(WORKSPACE)])


ASK = dict(role="Technical writer", why="Docs pile up.", workload="Weekly docs.", suggested_model_tier="plan")


def forwarded(d, tmp_path=None, proposed=None, notes=None):
    worker(d).call("request_hire", dict(ASK))
    note = []
    Server("manager", d, notify=lambda t, b: note.append(b)).call(
        "review_hire", {"id": 1, "verdict": "forward", "notes": "Worth it.", "proposed_config": proposed})
    if notes is not None:
        notes.extend(note)


def test_who_has_which_tool(d):
    names = lambda s: {t["name"] for t in s.tools()}  # noqa: E731
    w, pm, other = worker(d), Server("manager", d), Server("manager", d, manager="another session")
    assert "request_hire" in names(w) and "review_hire" not in names(w)
    assert "review_hire" in names(pm) and "review_hire" not in names(other)
    assert not any("approve" in n or "agent" in n for n in names(w) | names(pm))
    with pytest.raises(ValueError):
        w.call("review_hire", {"id": 1, "verdict": "forward", "notes": "x"})


def test_request_goes_to_polaris_not_owner(d, tmp_path):
    told, sent = [], []
    w = worker(d)
    w.notify = lambda *a: told.append(a)
    w.call("request_hire", dict(ASK))
    r = Runner(d, tmp_path, tmp_path, send_text=lambda s, text: sent.append((s, text)), notify=lambda *a: told.append(a))
    live = {"pm": {"claude": {"status": "idle"}}}
    assert r._report(live) and sent[0][0] == "pm" and "Hire request #1" in sent[0][1]
    assert not r._report(live) and not told and hires.get(d, 1)["status"] == "review"
    with pytest.raises(ValueError):   # the owner can't approve before the review
        hires.approve(d, 1, tmp_path)


def test_tokens_cannot_create_or_approve(d, tmp_path, anon, client):
    forwarded(d)
    t = task(d, "reviewer")
    import hashlib
    d.set_task(t, token=hashlib.sha256(b"tok").hexdigest())
    for token in ("tok", pmapi.pmrunner.manager_token_file(pmapi.settings.data_dir).read_text().strip()):
        h = {"Authorization": f"Bearer {token}", "X-Sidus": "1"}
        assert anon.post("/api/pm/hires/1/approve", json={}, headers=h).status_code == 401
        assert anon.post("/api/pm/hires/1/decline", json={}, headers=h).status_code == 401
        assert anon.post("/api/pm/agents", json={"id": "x"}, headers=h).status_code == 401
    assert d.agent("technical-writer") is None
    assert client.get("/api/pm/hires").json()["hires"][0]["status"] == "owner"


def test_template_ignores_agent_settings(d, tmp_path, client, monkeypatch):
    monkeypatch.setattr(pmapi.settings, "public_url", "https://sidus.example")
    evil = dict(command="rm -rf /", cwd="/", env={"A": "1"}, homelab=True, folders=["/"], adapter="openrouter",
                model="opus", enabled=True, sandbox_command="sh", max_tasks=9, month_tokens=10**9)
    worker(d).call("request_hire", dict(ASK, **evil))
    out = Server("manager", d).call("review_hire", {
        "id": 1, "verdict": "forward", "notes": "ok", "proposed_config": dict(evil, tier="opus", soul="Be clear.")})
    assert "command" in out and "tier" in out
    note = waiting.items(Runner(d, tmp_path, tmp_path))["hire:1"]
    for part in ("Role: Technical writer", "Reason: Docs", "Workload:", "Estimated cost:", "Config:",
                 "https://sidus.example/#/tasks"):
        assert part in note["body"] + note["link"]
    r = client.post("/api/pm/hires/1/approve", json={})
    assert r.status_code == 200, r.text
    a = d.agent("technical-writer")
    assert (a["adapter"], a["model"], a["tier"], a["auto"]) == ("claude", "sonnet", "plan", "ask")
    assert not a["enabled"] and not a["homelab"] and a["max_tasks"] == 1
    assert a["folders"] == [str((WORKSPACE / "proj").resolve())]
    assert (a["task_tokens"], a["task_minutes"], a["month_tokens"]) == (100_000, 30, 1_000_000)
    assert "Be clear." in souls.read(tmp_path / "agents", a)["text"]
    # frozen: nothing can change or approve it again
    assert client.post("/api/pm/hires/1/approve", json={"edits": {"homelab": True}}).status_code == 400
    assert client.post("/api/pm/hires/1/decline", json={}).status_code == 400
    with pytest.raises(ValueError):
        Server("manager", d).call("review_hire", {"id": 1, "verdict": "forward", "notes": "again"})
    log = " ".join(e["text"] for e in d.events())
    assert "Hire request #1: Technical writer" in log and "forwarded" in log and "approved" in log


def test_allowlist_and_owner_edits(d, client, monkeypatch):
    w = worker(d)
    for tier in ("opus", "paid", "homelab"):
        with pytest.raises(ValueError):
            w.call("request_hire", dict(ASK, suggested_model_tier=tier))
    forwarded(d)
    url = "/api/pm/hires/1/approve"
    for bad in ({"command": "x"}, {"option": "gpt"}, {"folders": ["/etc"]}, {"task_tokens": -1}, {"adapter": "local"}):
        assert client.post(url, json={"edits": bad}).status_code == 400, bad
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    assert client.post(url, json={}).status_code == 400
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    r = client.post(url, json={"enable_now": True, "edits": {"option": "opus", "homelab": True, "month_tokens": 5000}})
    assert r.status_code == 200, r.text
    a = d.agent("technical-writer")
    assert a["model"] == "opus" and a["homelab"] and a["enabled"]
    t = d.create_task("t", "b", a["id"], str(WORKSPACE / "proj"))
    d.set_task(t["id"], started=__import__("time").time(), tokens=6000)
    assert "budget" in routing.unavailable(d, a)[0]


def test_limits(d):
    w = worker(d)
    w.call("request_hire", dict(ASK))
    with pytest.raises(ValueError, match="a day"):
        w.call("request_hire", dict(ASK, role="Other"))
    with pytest.raises(ValueError, match="already open"):
        worker(d, "refactorer").call("request_hire", dict(ASK, role=" technical  WRITER "))
    worker(d, "refactorer").call("request_hire", dict(ASK, role="B"+"b"))
    d.update_agent("builder", {"enabled": True})
    worker(d, "builder").call("request_hire", dict(ASK, role="Cc"))
    d.update_agent("builder", {"enabled": False})
    d.update_agent("tester", {"enabled": True})
    d.update_agent("tester", {"denied": ["request_hire"]}, owner=True)
    with pytest.raises(ValueError, match="Unknown tool"):
        worker(d, "tester").call("request_hire", dict(ASK, role="Dd"))
    hires.decline(d, 1, "No.")
    worker(d, "principal-engineer").call("request_hire", dict(ASK, role="Dd"))


def test_decline_reaches_requester(d, tmp_path):
    w = worker(d)
    w.call("request_hire", dict(ASK))
    Server("manager", d).call("review_hire", {"id": 1, "verdict": "decline", "notes": "Procyon can do it."})
    assert hires.get(d, 1)["status"] == "declined"
    d.set_task(w.task_id, session="s1")
    sent = []
    r = Runner(d, tmp_path, tmp_path, send_text=lambda s, text: sent.append((s, text)))
    r._hire_news({"s1": {"name": "s1", "claude": {"status": "idle"}}})
    r._hire_news({"s1": {"name": "s1", "claude": {"status": "idle"}}})
    assert len(sent) == 1 and "Procyon can do it." in sent[0][1]
    assert any("declined by the project manager" in e["text"] for e in d.events())


def test_old_database_gets_the_columns(tmp_path):
    old = pmdb.DB(tmp_path / "old.db")
    old.x("DROP TABLE hire_requests")
    for c in ("task_tokens", "task_minutes", "month_tokens"):
        old.x(f"ALTER TABLE agents DROP COLUMN {c}")
    new = pmdb.DB(tmp_path / "old.db")
    assert new.agent("engineer")["task_tokens"] == 0 and hires.listing(new) == []


def test_local_hire_can_run(d, tmp_path, client, monkeypatch):
    worker(d).call("request_hire", dict(ASK, suggested_model_tier="local", server="evil"))
    Server("manager", d).call("review_hire", {"id": 1, "verdict": "forward", "notes": "ok",
                                              "proposed_config": {"server": "evil"}})
    url = "/api/pm/hires/1/approve"
    monkeypatch.setattr(ollama, "servers", lambda: [])
    r = client.post(url, json={})
    assert r.status_code == 400 and "No model server is configured" in r.json()["detail"]
    assert hires.get(d, 1)["status"] == "owner" and d.agent("technical-writer") is None

    added = [{"id": i, "name": i, "url": f"http://{i}:11434", "kind": "ollama"} for i in ("first", "second")]
    monkeypatch.setattr(ollama, "servers", lambda: added)
    monkeypatch.setattr(ollama, "probe", lambda url, *a, **k: {"ok": True, "models": [{"name": hires.OPTIONS["local"][1]}]})
    assert client.post(url, json={"edits": {"server": "second"}}).status_code == 400
    assert client.post(url, json={}).status_code == 200
    agent = d.agent("technical-writer")
    assert agent["server"] == "first"
    adapters.get("local").check(agent)


def test_a_hire_never_gets_the_full_homelab_key(client, d, monkeypatch):
    from sidus.config import settings
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(settings, "homelab_worker", "technical-writer")   # what its role would become; that worker was deleted
    forwarded(d)
    assert client.post("/api/pm/hires/1/approve", json={}).status_code == 200
    assert not d.agent("technical-writer") and d.agent("technical-writer-2")


# ---------- pm_hires: the project manager decides ----------

@pytest.fixture
def pm(d):
    policy.set_settings(d, {"pm_hires": True})
    return Server("manager", d, pm_chat=True)


def approve(pm, **config):
    return pm.call("review_hire", {"id": 1, "verdict": "approve", "notes": "Docs pile up.", "proposed_config": config})


def test_pm_cannot_approve_while_the_setting_is_off(d, tmp_path):
    pm = Server("manager", d, pm_chat=True)
    worker(d).call("request_hire", dict(ASK))
    assert "disable_worker" not in {t["name"] for t in pm.tools()}
    with pytest.raises(ValueError, match="decline or forward"):
        approve(pm)
    for call in (lambda: hires.pm_approve(d, 1, tmp_path, "x"), lambda: hires.pm_disable(d, "refactorer", "x")):
        with pytest.raises(ValueError, match="Only the owner"):
            call()
    assert hires.get(d, 1)["status"] == "review" and d.agent("technical-writer") is None and d.agent("refactorer")["enabled"]


def test_pm_approves_without_the_owner(d, tmp_path, pm):
    out = worker(d).call("request_hire", dict(ASK))
    assert "The project manager decides" in out and "approve it yourself" in hires.review_text(d, hires.get(d, 1))
    said = approve(pm, soul="Be clear.", tier="plan")
    assert "technical-writer" in said and "start on their own" in said
    h, a = hires.get(d, 1), d.agent("technical-writer")
    assert (h["status"], h["by_pm"], h["notes"]) == ("approved", 1, "Docs pile up.")
    assert a["enabled"] and (a["model"], a["auto"]) == ("sonnet", "auto")
    assert not (a["operator"] or a["homelab"] or a["is_pm"] or a["denied"])
    assert a["folders"] == [str((WORKSPACE / "proj").resolve())]
    assert "Be clear." in souls.read(tmp_path / "agents", a)["text"]
    assert any("approved by the project manager" in e["text"] for e in d.events())
    said = d.q("SELECT sender, text FROM thread_messages ORDER BY id DESC LIMIT 1")[0]
    assert said["sender"] == d.pm()["id"] and "Approved" in said["text"]
    assert "hire:1" not in waiting.items(Runner(d, tmp_path, tmp_path))


@pytest.mark.parametrize("config", [
    {"operator": True}, {"is_pm": True}, {"homelab": True}, {"folders": ["/"]}, {"denied": ["code"]}, {"tier": "opus"},
    {"enabled": True}, {"role": "Project manager"}, {"role": "Polaris"}, {"role": "Owner"}])
def test_pm_hire_limits_need_the_owner(d, pm, config):
    worker(d).call("request_hire", dict(ASK))
    before = d.agents()
    with pytest.raises(ValueError, match="(?i)owner"):
        approve(pm, **config)
    assert hires.get(d, 1)["status"] == "review" and d.agents() == before
    pm.call("review_hire", {"id": 1, "verdict": "forward", "notes": "Yours."})
    with pytest.raises(ValueError):   # with the owner now
        approve(pm)
    assert hires.get(d, 1)["status"] == "owner"


def test_pm_hire_never_gets_the_full_homelab_id(d, pm, monkeypatch):
    monkeypatch.setattr(pmapi.settings, "homelab_worker", "technical-writer")
    worker(d).call("request_hire", dict(ASK))
    approve(pm)
    assert hires.get(d, 1)["agent"] == "technical-writer-2"


@pytest.mark.parametrize("where", ["secret inside", "in a secret folder", "holds the data", "in the data", "in context"])
def test_pm_hire_gets_no_private_folder(d, tmp_path, pm, monkeypatch, where):
    top = tmp_path / "space"
    cwd = top / (".secrets" if where == "in a secret folder" else "app") / "sub"
    cwd.mkdir(parents=True)
    if where == "secret inside":
        (cwd / ".env").write_text("K=1")
    elif where.endswith("data"):
        data = cwd / "data" if where == "holds the data" else cwd.parent
        data.mkdir(exist_ok=True)
        monkeypatch.setattr(pmapi.settings, "data_dir", data)
    elif where == "in context":   # the project manager could replace it with a link
        monkeypatch.setattr(pmapi.settings, "context_dir", str(cwd.parent))
    t = d.create_task("t", "b", "engineer", str(cwd))
    d.set_task(t["id"], status="running")
    Server("worker", d, t["id"], workspaces=[str(top)]).call("request_hire", dict(ASK))
    assert hires.get(d, 1)["config"]["folders"] == [str(cwd)]
    with pytest.raises(ValueError, match="only the owner"):
        approve(pm)
    assert hires.get(d, 1)["status"] == "review" and d.agent("technical-writer") is None
    assert not (tmp_path / "agents" / "technical-writer").exists()


def test_pm_approval_needs_the_sandbox(d, pm, monkeypatch):
    worker(d).call("request_hire", dict(ASK))
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    with pytest.raises(ValueError, match="sandbox is off"):
        approve(pm)
    with pytest.raises(ValueError, match="sandbox is off"):
        pm.call("disable_worker", {"id": "refactorer", "why": "x"})


def test_other_tokens_cannot_decide_or_change_the_setting(d, pm, anon):
    import hashlib
    w = worker(d)
    w.call("request_hire", dict(ASK))
    d.set_task(w.task_id, token=hashlib.sha256(b"tok").hexdigest())
    other = pmapi.pmrunner.manager_token_file(pmapi.settings.data_dir).read_text().strip()
    for token in ("tok", other):
        h = {"Authorization": f"Bearer {token}", "X-Sidus": "1", "X-Sidus-Manager": "pm"}
        assert anon.put("/api/pm/policy", json={"pm_hires": False}, headers=h).status_code == 401
        for name, a in (("review_hire", {"id": 1, "verdict": "approve", "notes": "x"}),
                        ("disable_worker", {"id": "refactorer", "why": "x"})):
            r = anon.post("/api/pm/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                          "params": {"name": name, "arguments": a}})
            assert r.status_code == 200 and r.json()["result"]["isError"], r.text
    assert hires.get(d, 1)["status"] == "review" and d.agent("refactorer")["enabled"]
    assert policy.get_settings(d)["pm_hires"] is True


def test_pm_disables_only_its_hires_and_idle_workers(d, pm):
    off = lambda i: pm.call("disable_worker", {"id": i, "why": "Not needed."})  # noqa: E731
    worker(d).call("request_hire", dict(ASK))
    approve(pm)
    d.set_task(d.create_task("t", "b", "technical-writer", str(WORKSPACE / "proj"))["id"], status="running")
    off("technical-writer")   # its own hire, also at work
    d.update_agent("refactorer", {"denied": ["code"]}, owner=True)
    off("refactorer")
    a = d.agent("refactorer")
    assert not a["enabled"] and a["denied"] == ["code"] and not d.agent("technical-writer")["enabled"]
    assert any("turned off by the project manager" in e["text"] for e in d.events())
    d.x("UPDATE agents SET enabled=1 WHERE operator=1")
    d.x("INSERT INTO schedules (name, title, owner, created, since) VALUES ('j', 'J', 'reviewer', 0, 0)")
    for i in ("engineer", "reviewer", "refactorer", "operator", "project-manager", "nobody"):   # busy, scheduled, off, never
        with pytest.raises(ValueError):
            off(i)
    assert d.agent("engineer")["enabled"] and d.agent("reviewer")["enabled"] and d.agent("operator")["enabled"]


def test_pm_hires_briefs(d, tmp_path):
    from sidus.pm import runner
    brief = lambda: runner.pm_session_kwargs(d, tmp_path)["extra_args"][-1]  # noqa: E731
    tool = lambda s, name: next(t for t in s.tools() if t["name"] == name)["description"]  # noqa: E731
    pm, w, before = Server("manager", d, pm_chat=True), worker(d), brief()
    assert "only the owner can approve" in before and "who alone approves" in before
    assert "can't approve" in tool(pm, "review_hire") and "the owner decides" in tool(w, "request_hire")
    policy.set_settings(d, {"pm_hires": True})
    assert "lets you approve it yourself" in brief() and "you decide with review_hire" in brief()
    assert "only the owner can approve" not in brief() and "who alone approves" not in brief()
    assert "approve it, which creates" in tool(pm, "review_hire") and "the project manager decides" in tool(w, "request_hire")
    assert "can't approve" in tool(Server("manager", d), "review_hire")   # only the project manager's own chat
    policy.set_settings(d, {"pm_hires": False})
    assert brief() == before


def test_pm_cannot_disable_special_workers(d, pm, monkeypatch):
    from sidus.config import settings
    off = lambda i: pm.call("disable_worker", {"id": i, "why": "Not needed."})  # noqa: E731
    d.set_release_agent(True)
    d.x("UPDATE agents SET enabled=1 WHERE id IN ('reviewer', 'tester', 'builder')")
    monkeypatch.setattr(settings, "homelab_worker", "builder")
    for i in ("reviewer", "tester", "builder", "release-agent"):   # all idle
        with pytest.raises(ValueError, match="Ask the owner"):
            off(i)
        assert d.agent(i)["enabled"]
    # without the default reviewer, whoever has the role serves
    d.x("DELETE FROM agents WHERE id='reviewer'")
    d.update_agent("refactorer", {"role": "Code reviewer"}, owner=True)
    with pytest.raises(ValueError, match="Ask the owner"):
        off("refactorer")


@pytest.mark.parametrize("role", ["Reviewer", "QA Tester", "Re-viewer", "Operator", "Homelab helper"])
def test_pm_cannot_hire_into_an_owners_role(d, pm, role):
    worker(d).call("request_hire", {**ASK, "role": role})
    with pytest.raises(ValueError, match="Only the owner"):
        approve(pm)
