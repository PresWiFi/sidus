"""request_deploy and host_status: the project manager asks and looks, only the owner deploys."""
import json
import os
import shutil
from pathlib import Path

import pytest

import sidus
from sidus.pm import api as pmapi, deploy_request, host, mcp, policy, runner as pmrunner, waiting
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git


@pytest.fixture
def live(auto, tmp_path, monkeypatch):
    """The first commit is installed; the live branch has one more."""
    d, r, notes, repo, _, launched = auto
    (repo / "requirements.txt").write_text("fastapi==1\n")
    (repo / "sidus" / "auth.py").write_text("b\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "requirements")
    target = tmp_path / "installed"
    shutil.copytree(repo / "sidus", target / "sidus")
    (target / "sidus" / "__pycache__").mkdir()
    (target / "sidus" / "__pycache__" / "x.pyc").write_bytes(b"x")
    monkeypatch.setenv("SIDUS_DEPLOY_TARGET", str(target))
    (repo / "sidus" / "__init__.py").write_text('__version__ = "2.1"\n')
    (repo / "sidus" / "new.py").write_text("n\n")
    (repo / "sidus" / "auth.py").unlink()
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Sidus <b>2.1</b>")
    policy.set_settings(d, {"auto_merge": False, "deploy_repo": str(repo), "deploy_branch": "main"})
    return d, r, repo, target, launched


def ask(d, **args):
    out = mcp.Server("manager", d).handle({"id": 1, "method": "tools/call", "params": {"name": "request_deploy", "arguments": args}})
    return out["result"]["isError"], out["result"]["content"][0]["text"]


def test_the_card_and_the_pinned_commit(live):
    d, r, repo, target, launched = live
    error, text = ask(d, note="New thing, tests pass.")
    assert not error and "2.1" in text and not launched, text
    x = d.get_meta("deploy_request")
    assert (x["live_version"], x["version"], x["branch"], x["commits_total"]) == ("2.0", "2.1", "main", 1)
    assert [c["subject"] for c in x["commits"]] == ["Sidus <b>2.1</b>"]
    assert {f["path"]: f["status"] for f in x["files"]} == {
        "sidus/__init__.py": "changed", "sidus/auth.py": "deleted", "sidus/new.py": "added"}
    assert waiting.items(r)[f"deploy:{x['id']}"]["title"] == "A deploy needs your OK"
    (repo / "sidus" / "later.py").write_text("later\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "after the request")
    deploy_request.approve(r, x["id"])
    code = Path(launched[0]["source"]) / "sidus"
    assert launched[0]["action"] == "deploy" and launched[0]["target"] == str(target)
    assert (code / "new.py").exists() and not (code / "later.py").exists()
    assert d.get_meta("deploy_request") is None and d.get_meta("deploy_state")["state"] == "running"
    with pytest.raises(ValueError):
        deploy_request.approve(r, x["id"])
    assert len(launched) == 1


@pytest.mark.parametrize("extra", [{"path": "/tmp"}, {"branch": "evil"}, {"command": "id"}, {"commit": "HEAD"}, {"repo": "/tmp"}])
def test_the_tool_takes_only_a_note(live, extra):
    d = live[0]
    tool = next(t for t in mcp.MANAGER_TOOLS if t["name"] == "request_deploy")
    assert set(tool["inputSchema"]["properties"]) == {"note"} and tool["inputSchema"]["additionalProperties"] is False
    assert ask(d, note="x", **extra)[0] and d.get_meta("deploy_request") is None


def test_workers_have_neither_tool(live):
    d = live[0]
    t = d.create_task("T", "x", "engineer", str(live[2]))
    for name, args in (("request_deploy", {"note": "x"}), ("host_status", {})):
        with pytest.raises(ValueError, match="Unknown tool"):
            mcp.Server("worker", d, t["id"]).call(name, args)


def test_only_the_web_sign_in_approves(live, anon, client, monkeypatch):
    d, r, repo, target, launched = live
    monkeypatch.setattr(pmapi, "db", lambda: d)
    monkeypatch.setattr(pmapi, "runner", lambda: r)
    token = pmrunner.manager_token_file(pmapi.settings.data_dir).read_text()
    bearer = {"X-Sidus": "1", "Authorization": f"Bearer {token}"}
    call = {"id": 1, "method": "tools/call", "params": {"name": "request_deploy", "arguments": {"note": "x"}}}
    assert anon.post("/api/pm/mcp", json=call, headers=bearer).json()["result"]["isError"] is False   # it can ask
    url = f"/api/pm/deploy-request/{d.get_meta('deploy_request')['id']}"
    for path in ("approve", "dismiss"):
        assert anon.post(f"{url}/{path}", headers=bearer).status_code == 401
    assert anon.get("/api/pm/deploy-request", headers=bearer).status_code == 401
    assert not launched and d.get_meta("deploy_request")
    assert client.get("/api/pm/deploy-request").json()["request"]["version"] == "2.1"
    assert client.post(f"{url}/approve").json()["deploy"]["state"] == "running" and len(launched) == 1
    d.set_meta("deploy_state", None)
    assert not ask(d, note="again")[0]
    assert client.post(f"/api/pm/deploy-request/{d.get_meta('deploy_request')['id']}/dismiss").json() == {"ok": True}
    assert d.get_meta("deploy_request") is None and len(launched) == 1


def _running(d, repo, target):
    import time
    d.set_meta("deploy_state", {"state": "running", "started": time.time()})


def _stopped(d, repo, target):
    d.set_meta("paused", True)


def _requirements(d, repo, target):
    (target / "requirements.txt").write_text("fastapi==0\n")


@pytest.mark.parametrize("change, why", [(_running, "deploy is running"), (_stopped, "Stop all"),
                                         (_requirements, "requirements.txt changed")])
def test_refusals_when_asked_and_when_clicked(live, change, why):
    d, r, repo, target, launched = live
    assert not ask(d, note="x")[0]
    x = d.get_meta("deploy_request")
    change(d, repo, target)
    error, text = ask(d, note="x")
    assert error and why in text and d.get_meta("deploy_request") == x
    with pytest.raises(ValueError, match=why):
        deploy_request.approve(r, x["id"])
    assert not launched


def test_requirements_against_the_live_commit(live):
    d, r, repo, target, launched = live
    (repo / "requirements.txt").write_text("fastapi==2\n")
    git(repo, "commit", "-qam", "bump")
    assert "requirements.txt changed" in ask(d, note="x")[1]                 # no file in the install: the live commit's
    (target / "requirements.txt").write_text("# installed\nfastapi==2\n")
    assert not ask(d, note="x")[0]
    (target / "requirements.txt").unlink()
    (target / "sidus" / "auth.py").write_text("by hand")
    assert "Can't tell" in ask(d, note="x")[1]


def test_a_commit_taken_off_the_branch_or_other_settings(live):
    d, r, repo, target, launched = live
    ask(d, note="x")
    x = d.get_meta("deploy_request")
    policy.set_settings(d, {"deploy_branch": "other"})
    with pytest.raises(ValueError, match="changed since"):
        deploy_request.approve(r, x["id"])
    policy.set_settings(d, {"deploy_branch": "main"})
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(ValueError, match="no longer on main"):
        deploy_request.approve(r, x["id"])
    policy.set_settings(d, {"deploy_repo": ""})
    assert "Settings > Automation" in ask(d, note="x")[1] and not launched


def test_host_status_holds_no_secrets(live, monkeypatch):
    d, r, repo, target, launched = live
    data = Path(d.path).parent
    token = pmrunner.manager_token_file(data).read_text()
    (data / "telegram-token").write_text("123456789:" + "Ab1" * 12)
    monkeypatch.setenv("SIDUS_PASSWORD", "correct horse")
    monkeypatch.setenv("SOME_SETTING", "plainvalue")
    hidden = [token, "123456789:" + "Ab1" * 12, "correct horse", "plainvalue", "sk-ant-oat01-abcdefghijklmnop123",
              "sk-ant-ort01-abcdefghijklmnop123", "K7QX-2MPA-99ZT", "oidc-code-1", "from another process"]
    lines = [f"x {h} y" for h in hidden[:7]] + ['GET /api/auth/oidc/callback?code=oidc-code-1&state=s HTTP/1.1',
                                                'OTHER_ENV="from another process"', "PM tasks: a plain line"]
    asked = []

    def run(*cmd):
        asked.append(cmd)
        return "ActiveState=active\nSubState=running\nNRestarts=0\nEnvironment=SIDUS_PASSWORD=correct horse\n" \
            if cmd[0] == "systemctl" else "\n".join(lines) + "\n"
    d.set_meta("deploy_state", {"state": "failed", "action": "deploy", "detail": f"bad {token}"})
    ask(d, note="x")
    out = host.status(d, run)
    text = json.dumps(out)
    assert not [h for h in hidden if h in text] and "Environment" not in text
    assert out["service"] == {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}
    assert out["log"][-1] == "PM tasks: a plain line" and len(out["log"]) == len(lines)
    assert out["live_version"] == sidus.__version__ and out["installed_version"] == "2.0"
    assert out["last_deploy"]["state"] == "failed" and out["deploy_request"]["version"] == "2.1"
    values = {v for k, v in os.environ.items() if k not in host.PLAIN and len(v) >= 4}
    assert not [v for v in values if any(v in x for x in out["log"])]
    assert [c[0] for c in asked] == ["systemctl", "journalctl"]


def test_host_status_without_systemd(live, monkeypatch):
    def gone(*a, **kw):
        raise FileNotFoundError(2, "no")
    monkeypatch.setattr(host.subprocess, "run", gone)
    out = mcp.Server("manager", live[0]).call("host_status", {})
    assert out["service"].startswith("unknown") and out["log"][0].startswith("unknown")
    with pytest.raises(TypeError):
        mcp.Server("manager", live[0]).call("host_status", {"unit": "ssh"})


# ---------- without a click ----------

@pytest.fixture
def direct(live):
    d, r, repo, target, launched = live
    policy.set_settings(d, {"deploy_direct": True})

    def go(pm_chat=True, **args):
        srv = mcp.Server("manager", d, pm_chat=pm_chat, runner=lambda: r)
        out = srv.handle({"id": 1, "method": "tools/call", "params": {"name": "request_deploy", "arguments": args}})
        return out["result"]["isError"], out["result"]["content"][0]["text"]
    return d, r, repo, target, launched, go


def test_a_deploy_without_a_click(direct, monkeypatch):
    d, r, repo, target, launched, go = direct
    notes = []
    r.notify = lambda t, b: notes.append((t, b))
    head = git(repo, "rev-parse", "main").strip()
    seen = []
    monkeypatch.setattr(policy.worktrees, "export", lambda repo, commit, sub, out, f=policy.worktrees.export: (seen.append(commit), f(repo, commit, sub, out)))
    error, text = go(note="Checked.")
    assert not error and "has started" in text, text
    job = launched[0]
    assert len(launched) == 1 and job["action"] == "deploy" and job["target"] == str(target) and seen == [head]   # the usual job
    assert (Path(job["source"]) / "sidus" / "new.py").exists() and d.get_meta("deploy_request") is None
    assert "Deploying Sidus 2.1" == notes[0][0] and "rollback" in notes[0][1]
    assert f"{d.pm()['nick']} started the deploy" in notes[0][1]
    assert any("without a click" in e["text"] for e in d.events()) and not any("You approved" in e["text"] for e in d.events())
    assert "deploy is running" in go(note="again")[1] and len(launched) == 1


@pytest.mark.parametrize("change, why", [(_running, "deploy is running"), (_stopped, "Stop all"),
                                         (_requirements, "requirements.txt changed")])
def test_refusals_without_a_click(direct, change, why):
    d, r, repo, target, launched, go = direct
    change(d, repo, target)
    error, text = go(note="x")
    assert error and why in text and not launched and d.get_meta("deploy_request") is None


@pytest.mark.parametrize("extra", [{"path": "/tmp"}, {"branch": "evil"}, {"command": "id"}, {"commit": "HEAD"}, {"repo": "/tmp"}])
def test_nothing_but_a_note_without_a_click(direct, extra):
    d, r, repo, target, launched, go = direct
    assert go(note="x", **extra)[0] and go(note="")[0] and not launched


def test_no_checkout_no_deploy_without_a_click(direct):
    d, r, repo, target, launched, go = direct
    policy.set_settings(d, {"deploy_repo": ""})
    assert "Settings > Automation" in go(note="x")[1] and not launched


def test_who_needs_a_click(direct):
    d, r, repo, target, launched, go = direct
    assert "asked to deploy" in go(pm_chat=False, note="x")[1] and not launched      # another session with the shared token
    policy.set_settings(d, {"deploy_direct": False})
    assert "asked to deploy" in go(note="x")[1] and not launched and d.get_meta("deploy_request")
    with pytest.raises(ValueError, match="has to click"):
        deploy_request.start(r, "x")


def test_a_start_that_fails_leaves_the_card(direct):
    d, r, repo, target, launched, go = direct

    def broken(*a):
        raise OSError("no systemd")
    r.launch = broken
    assert go(note="x")[0] and d.get_meta("deploy_state")["state"] == "failed" and d.get_meta("deploy_request")


def test_a_rollback_turns_it_off(direct):
    d, r, repo, target, launched, go = direct
    policy.turn_off_deploy(d)
    assert not policy.get_settings(d)["deploy_direct"]
    assert not any("rollback" in t["name"] for t in mcp.MANAGER_TOOLS)
