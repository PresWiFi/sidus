"""The release agent: it plans, tests and proposes. Its token can't merge, approve, deploy or change settings."""
import hashlib
import json

import pytest

from conftest import WORKSPACE
from sidus.pm import access, api as pmapi, db as pmdb, mcp, policy, routing, runner as pmrunner, sandbox, scheduled, tool_access
from test_pm_deploy_request import live  # noqa: F401
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git

ID = "release-agent"
TOOLS = {"finish", "release_plan", "release_test", "release_propose", "request_deploy", "host_status"}


@pytest.fixture(autouse=True)
def boxed(monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: True)


def start(d, repo, **kw):
    """The agent with a running task."""
    policy.set_settings(d, {"release_agent": True})
    t = d.create_task("Release", "Plan it.", ID, str(repo), **kw)
    return d.set_task(t["id"], status="running", started=1)


def server(r, t):
    return mcp.Server("worker", r.d, t["id"], runner=lambda: r)


def test_off_changes_nothing(env):
    d, r, *_ = env
    assert policy.DEFAULTS["release_agent"] is False
    assert not any(a["release"] for a in d.agents()) and d.agent(ID) is None
    before = [dict(a) for a in d.agents()], pmrunner.pm_session_kwargs(d, r.base)
    policy.set_settings(d, {"auto_merge": False})
    assert ([dict(a) for a in d.agents()], pmrunner.pm_session_kwargs(d, r.base)) == before
    t = d.create_task("T", "x", "engineer", str(WORKSPACE))
    names = {x["name"] for x in mcp.Server("worker", d, t["id"]).tools()}
    assert names == {"finish", "request_hire", "ask_member", "answer"}
    policy.set_settings(d, {"release_agent": True})
    assert "release-agent" in str(pmrunner.pm_session_kwargs(d, r.base)["extra_args"])
    policy.set_settings(d, {"release_agent": False})
    assert pmrunner.pm_session_kwargs(d, r.base) == before[1]


def test_the_setting_turns_it_on_and_off(env, monkeypatch):
    d, r, *_ = env
    t = start(d, WORKSPACE)
    a = d.agent(ID)
    assert a["enabled"] and a["release"] and a["tier"] == "plan" and not a["homelab"] and not a["operator"]
    assert {x["name"] for x in server(r, t).tools()} == TOOLS
    policy.set_settings(d, {"release_agent": False})
    assert {x["name"] for x in server(r, t).tools()} == {"finish"}
    with pytest.raises(ValueError, match="turned off"):
        d.create_task("T", "x", ID, str(WORKSPACE))
    with pytest.raises(ValueError, match="Settings > Automation"):
        d.update_agent(ID, {"enabled": True}, owner=True)
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    with pytest.raises(ValueError, match="sandbox"):
        policy.set_settings(d, {"release_agent": True})
    assert not policy.get_settings(d)["release_agent"] and not d.agent(ID)["enabled"]


def test_an_agent_that_has_the_id_stays_ordinary(env):
    d = env[0]
    d.add_agent(ID, {"nick": "Mine"}, owner=True)
    with pytest.raises(ValueError, match="already uses the id"):
        policy.set_settings(d, {"release_agent": True})
    assert not policy.get_settings(d)["release_agent"] and not d.agent(ID)["release"]
    d.add_agent("other", {"nick": "X", "release": 1}, owner=True)
    assert not d.agent("other")["release"] and not d.update_agent("other", {"release": 1}, owner=True)["release"]


@pytest.mark.parametrize("change", [{"operator": True}, {"homelab": True}, {"tier": "free"}, {"adapter": "openrouter"}])
def test_the_owner_cant_give_it_more(env, change):
    d = env[0]
    policy.set_settings(d, {"release_agent": True})
    with pytest.raises(ValueError):
        d.update_agent(ID, change, owner=True)
    assert d.update_agent(ID, {"fallback": ["engineer"]}, owner=True)["fallback"] == []


@pytest.mark.parametrize("kw", [{"homelab": True}, {"operator": True}, {"hook": 1}, {"thread": 1}, {"review_of": 1}])
def test_tasks_it_never_gets(env, kw):
    d = env[0]
    d.create_task("Work", "x", "engineer", str(WORKSPACE))
    policy.set_settings(d, {"release_agent": True})
    with pytest.raises(ValueError):
        d.create_task("T", "x", ID, str(WORKSPACE), **kw)
    key = next(iter(kw))
    assert routing.unfit(d.agent(ID), {"cwd": str(WORKSPACE), "kind": "read", **kw})
    if key != "operator":
        assert access.release_refuses(d.agent(ID), {key: 1}) and not access.release_refuses(d.agent("engineer"), {key: 1})


def test_it_is_never_picked_moved_or_asked(env):
    d, r, *_ = env
    t = start(d, WORKSPACE)
    for a in d.agents():
        if a["id"] != ID and not a["is_pm"] and a["id"] != "engineer":
            d.update_agent(a["id"], {"enabled": False}, owner=True)
    assert routing.pick(d, {"cwd": str(WORKSPACE), "kind": "read"})[0]["id"] == "engineer"
    d.x("UPDATE agents SET fallback=? WHERE id=?", (json.dumps(["engineer"]), ID))
    assert routing.successor(d, d.task(t["id"]), 1) is None
    d.update_agent("engineer", {"fallback": [ID]}, owner=True)
    other = d.create_task("T", "x", "engineer", str(WORKSPACE), kind="code")
    assert routing.successor(d, other, 1) is None
    d.x("UPDATE agents SET fallback=?, enabled=1 WHERE id='reviewer'", (json.dumps([ID]),))
    assert all(a["id"] != ID for _, a in routing.reviewers(d, other, 1))
    asker = mcp.Server("worker", d, d.set_task(other["id"], status="running")["id"], workspaces=[str(WORKSPACE)])
    with pytest.raises(ValueError, match="question tasks"):
        asker.call("ask_member", {"to": ID, "question": "Will you merge it?"})
    with pytest.raises(ValueError, match="Unknown tool"):
        server(r, t).call("ask_member", {"to": "engineer", "question": "Hello there?"})


def test_it_owns_no_schedule(env):
    d = env[0]
    policy.set_settings(d, {"release_agent": True})
    with pytest.raises(ValueError, match="scheduled tasks"):
        scheduled.create(d, "nightly", {"owner": ID, "mode": "agent", "brief": "x", "cwd": str(WORKSPACE)})


def test_its_prompt_and_box(env, tmp_path, monkeypatch):
    d, r, *_ = env
    t = start(d, WORKSPACE)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    j = pmrunner.job(t, d.agent(ID), d, tmp_path / "agents", tmp_path / "data")
    assert j.box and "## Release rules" in j.soul and "ask_member" not in j.prompt and "Teammates" not in j.prompt
    e = d.create_task("T", "x", "engineer", str(WORKSPACE))
    other = pmrunner.job(e, d.agent("engineer"), d, tmp_path / "agents", tmp_path / "data")
    assert "Release rules" not in other.soul and "Capella" not in other.prompt
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    with pytest.raises(ValueError, match="sandbox"):
        pmrunner.job(t, d.agent(ID), d, tmp_path / "agents", tmp_path / "data")


def test_tools_page(env):
    d = env[0]
    policy.set_settings(d, {"release_agent": True})
    a = next(x for x in tool_access.overview(d)["agents"] if x["id"] == ID)
    assert {t["name"] for t in a["mcp"]} == TOOLS and all(t["when"] == ["tasks"] for t in a["mcp"])
    assert a["ssh"]["access"] == "none" and not a["operator"]["access"]


def test_plan_test_and_propose(auto, tmp_path):
    d, r, notes, repo, proposed, launched = auto
    policy.set_settings(d, {"auto_merge": False})
    one, two = proposed("x.txt"), proposed("x.txt", text="other\n")
    d.set_task(two["id"], merge=None)
    elsewhere = WORKSPACE / f"else-{tmp_path.name}"
    elsewhere.mkdir()
    git(elsewhere, "init", "-q", "-b", "main")
    (elsewhere / "a").write_text("a")
    git(elsewhere, "add", ".")
    git(elsewhere, "commit", "-qm", "init")
    foreign = proposed(repo=elsewhere)
    s = server(r, start(d, repo))
    p = s.call("release_plan", {})
    assert p["order"] == [one["id"]] and [b["id"] for b in p["branches"]] == [one["id"], two["id"]]
    assert p["branches"][0]["same_files_as"] == [two["id"]] and p["branches"][0]["reviews"][0]["verdict"] == "approve"
    assert s.call("release_test", {"id": two["id"]})["result"] == "queued"
    assert s.call("release_test", {"id": two["id"]})["result"] == "running"
    r.check()
    got = s.call("release_test", {"id": two["id"]})
    assert got["result"] == "passed" and got["commit"] == git(repo, "rev-parse", two["branch"]).strip()
    text = s.call("release_propose", {"id": two["id"], "note": "After the first."})
    t = d.task(two["id"])
    assert t["merge"] == "proposed" and "After the first." in t["merge_note"] and "Capella" in t["merge_note"]
    assert "damage" in text and not t["damage"]   # the project manager's to answer
    for name, args in (("release_test", {"id": foreign["id"]}), ("release_propose", {"id": foreign["id"], "note": "x"}),
                       ("release_propose", {"id": two["id"], "note": " "})):
        with pytest.raises(ValueError):
            s.call(name, args)
    with pytest.raises(TypeError):
        s.call("release_propose", {"id": two["id"], "note": "x", "damage": "no"})
    assert not (repo / "x.txt").exists() and not launched


def test_without_a_test_command(auto):
    d, r, notes, repo, proposed, _ = auto
    t = proposed()
    policy.set_settings(d, {"auto_merge": False, "test_cmd": ""})
    assert server(r, start(d, repo)).call("release_test", {"id": t["id"]})["result"] == "not checked"
    assert d.task(t["id"])["sidus_check"].get("state") != "pending"


def test_a_deploy_always_leaves_a_card(live):
    d, r, repo, target, launched = live
    policy.set_settings(d, {"deploy_direct": True})
    s = server(r, start(d, repo))
    s.pm_chat = True   # even then
    assert "They decide" in s.call("request_deploy", {"note": "New."})
    assert d.get_meta("deploy_request")["note"] == f"{d.agent(ID)['nick']} (release agent): New." and not launched and not d.get_meta("deploy_state")
    r.tick()
    assert not launched
    assert s.call("host_status", {})["deploy_request"]["state"] == "waits for the owner"


def test_release_agent_deploy_request_names_its_requester(live):
    d, r, repo, target, launched = live
    t = start(d, repo)
    s = server(r, t)
    assert "They decide" in s.call("request_deploy", {"note": "Checked after merge."})
    request = d.get_meta("deploy_request")
    nick = d.agent(ID)["nick"]
    assert request["requester"] == f"{nick} (release agent)"
    assert request["note"] == f"{nick} (release agent): Checked after merge."
    assert any(f"requested by {nick} (release agent)" in event["text"] for event in d.events())
    assert not launched


def test_its_token_cant_merge_approve_deploy_or_change_settings(live, anon, client, monkeypatch):
    d, r, repo, target, launched = live
    monkeypatch.setattr(pmapi, "db", lambda: d)
    monkeypatch.setattr(pmapi, "runner", lambda: r)
    waits = d.create_task("T", "x", "engineer", str(repo))
    d.set_task(waits["id"], status="needs_ok")
    t = start(d, repo)
    d.set_task(t["id"], token=hashlib.sha256(b"release-token").hexdigest())
    bearer = {"X-Sidus": "1", "Authorization": "Bearer release-token"}

    def rpc(method, **params):
        return anon.post("/api/pm/mcp", json={"id": 1, "method": method, "params": params}, headers=bearer).json()["result"]

    assert {x["name"] for x in rpc("tools/list")["tools"]} == TOOLS
    assert not rpc("tools/call", name="request_deploy", arguments={"note": "x"})["isError"]
    assert not rpc("tools/call", name="release_plan", arguments={})["isError"]
    others = {x["name"] for x in (*mcp.MANAGER_TOOLS, *mcp.GOAL_TOOLS, *mcp.TALK_TOOLS, *mcp.SCHEDULED_TOOLS, mcp.HIRE_TOOL,
                                  mcp.REVIEW_HIRE_TOOL)} - TOOLS
    for name in (*others, "merge", "approve", "deploy", "propose"):
        out = rpc("tools/call", name=name, arguments={"id": waits["id"]})
        assert out["isError"] and "Unknown tool" in out["content"][0]["text"], name
    ask, before = d.get_meta("deploy_request")["id"], policy.get_settings(d)
    for method, path, body in (
            ("POST", f"/api/pm/tasks/{waits['id']}/approve", {}), ("POST", f"/api/pm/tasks/{waits['id']}/merge", {}),
            ("POST", "/api/pm/merge-all", {"ids": []}), ("POST", f"/api/pm/deploy-request/{ask}/approve", None),
            ("POST", f"/api/pm/deploy-request/{ask}/dismiss", None), ("POST", "/api/pm/rollback", None),
            ("PUT", "/api/pm/policy", {"auto_merge": True, "deploy_direct": True}), ("GET", "/api/pm/policy", None),
            ("PATCH", f"/api/pm/agents/{ID}", {"operator": True})):
        assert anon.request(method, path, json=body, headers=bearer).status_code == 401, path
    assert policy.get_settings(d) == before and not launched and d.task(waits["id"])["status"] == "needs_ok"
    x = client.post(f"/api/pm/tasks/{waits['id']}/approve", json={"agent": ID})
    assert x.status_code == 400 and "release agent" in x.json()["detail"]
    d.set_task(t["id"], status="done")
    assert anon.post("/api/pm/mcp", json={"id": 1, "method": "tools/list"}, headers=bearer).status_code == 401


def test_its_own_work_needs_another_reviewer(auto):
    d, r, notes, repo, proposed, _ = auto
    policy.set_settings(d, {"release_agent": True})
    t = proposed("CHANGES.txt", review=False)
    d.set_task(t["id"], agent=ID)
    with pytest.raises(ValueError, match="review tasks"):
        d.create_task("Review", "x", ID, str(repo), [t["id"]], review_of=t["id"])
    r.check()
    policy.auto_merge(r, 1)
    assert d.task(t["id"])["merge"] == "proposed" and "no review by another worker" in d.task(t["id"])["merge_note"]


def test_an_older_database_gets_the_column(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.x("ALTER TABLE agents DROP COLUMN release")
    d.con.close()
    assert not any(a["release"] for a in pmdb.DB(tmp_path / "pm.db").agents())


def test_an_empty_deploy_note_is_not_hidden_by_the_name(monkeypatch):
    from sidus.pm import mcp
    seen = []
    monkeypatch.setattr("sidus.pm.deploy_request.request",
                        lambda d, note, requester=None: seen.append(note) or {"version": "1", "commit": "a" * 7, "live_version": "1"})
    server = object.__new__(mcp.Server)
    server.d = type("D", (), {"agent": lambda self, i: {"nick": "Capella"}})()
    server._me, server.role = lambda: ("release-agent", {"id": 1}), "worker"
    for note in ("", "  ", None):
        server.t_request_deploy(note)
    assert seen == ["", "  ", None]
