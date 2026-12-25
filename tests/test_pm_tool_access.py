import json

import pytest

from sidus.config import settings
from sidus.pm import api as pmapi, mcp, runner as pmrunner, sandbox


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    from sidus.pm import db as pmdb
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.setattr(sandbox, "enabled", lambda: True)


def get(client):
    r = client.get("/api/pm/tools")
    assert r.status_code == 200
    return r.json(), {a["id"]: a for a in r.json()["agents"]}


def tool(agent, name):
    return next((t for t in agent["mcp"] if t["name"] == name), None)


def test_needs_web_sign_in(anon):
    assert anon.get("/api/pm/tools").status_code == 401
    token = pmrunner.pm_token_file(settings.data_dir).read_text().strip()
    assert anon.get("/api/pm/tools", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_new_mcp_tool_appears(client, monkeypatch):
    new = {"name": "brand_new", "description": "x", "inputSchema": {"type": "object", "properties": {}}}
    monkeypatch.setattr(mcp, "WORKER_TOOLS", [*mcp.WORKER_TOOLS, new])
    monkeypatch.setattr(mcp, "MANAGER_TOOLS", [*mcp.MANAGER_TOOLS, {**new, "name": "brand_new_manager"}])
    data, agents = get(client)
    assert tool(agents["reviewer"], "brand_new")["when"] == ["tasks", "scheduled tasks", "questions from teammates", "webhook runs"]   # reviews get only finish
    pm = next(a for a in data["agents"] if a["is_pm"])
    assert tool(pm, "brand_new_manager")["when"] == ["its chat"]
    assert {"brand_new", "brand_new_manager"} <= {t["name"] for t in data["tools"]}


def test_denials_ssh_and_operator(client, tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.mkdir()
    (key / "config").write_text("Host cc\n")
    (key / "id_ed25519").write_text("PRIVATE-KEY-VALUE")
    monkeypatch.setattr(settings, "homelab_ssh", key)
    d = pmapi.db()
    d.update_agent("reviewer", {"homelab": True}, owner=True)
    _, agents = get(client)
    assert agents["reviewer"]["ssh"]["access"] == "restricted key"
    assert agents["reviewer"]["operator"]["access"] is False
    d.update_agent("reviewer", {"denied": ["homelab", "ask_member", "code"]}, owner=True)
    _, agents = get(client)
    a = agents["reviewer"]
    assert a["ssh"]["access"] == "none" and a["ssh"]["denied"] and "denied" in a["ssh"]["why"]
    assert tool(a, "ask_member") == {"name": "ask_member", "when": [], "denied": True, "last": None}
    assert "denied code" in a["cli"]["why"]
    op = next((x for x in d.agents() if x["operator"]), None)
    if op:
        assert agents[op["id"]]["operator"]["access"] is True
        assert [t["name"] for t in agents[op["id"]]["mcp"]] == ["finish"]
    r = client.get("/api/pm/tools").text
    assert "PRIVATE-KEY-VALUE" not in r
    for f in (pmrunner.pm_token_file(settings.data_dir), pmrunner.manager_token_file(settings.data_dir)):
        assert f.read_text().strip() not in r


def test_last_use(client, tmp_path):
    d = pmapi.db()
    t = d.create_task("t", "b", "reviewer", str(settings.workspaces[0]), [])
    d.set_task(t["id"], attempts=[{"agent": "principal-engineer", "ended": 150}])
    for i, (ts, name) in enumerate([(100, "Bash"), (200, "mcp__sidus__finish"), (300, "Sidus warning")]):
        d.x("INSERT INTO tool_calls (task, call_id, ts, tool, summary) VALUES (?,?,?,?,?)",
            (t["id"], str(i), ts, name, "secret-summary"))
    data, agents = get(client)
    assert tool(agents["reviewer"], "finish")["last"] == 200
    tools = {x["name"]: x for x in data["tools"]}
    assert tools["Bash"]["last"] == {"ts": 100, "agent": d.agent("principal-engineer")["nick"]}
    assert "Sidus warning" not in tools and "secret-summary" not in json.dumps(data)


def test_operator_ssh_is_unrestricted(client):
    d = pmapi.db()
    d.update_agent("reviewer", {"operator": True}, owner=True)
    ssh = get(client)[1]["reviewer"]["ssh"]
    assert ssh["access"] == "unrestricted" and "against mistakes only" in ssh["why"]


def test_sandbox_off_beats_homelab_denial(client, monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    pmapi.db().update_agent("reviewer", {"denied": ["homelab"]}, owner=True)
    ssh = get(client)[1]["reviewer"]["ssh"]
    assert ssh["access"] == "unrestricted" and not ssh["denied"]


def test_tool_denied_to_the_project_manager(client):
    d = pmapi.db()
    pm = d.pm()
    d.update_agent(pm["id"], {"denied": ["ask_member"]}, owner=True)
    data, agents = get(client)
    assert tool(agents[pm["id"]], "ask_member") == {"name": "ask_member", "when": [], "denied": True, "last": None}
    assert pm["nick"] not in next(t for t in data["tools"] if t["name"] == "ask_member")["agents"]
