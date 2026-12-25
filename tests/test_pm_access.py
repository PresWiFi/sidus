import json

import pytest

from conftest import WORKSPACE
from sidus.config import settings
from sidus.pm import access, db as pmdb, runner, sandbox, worktrees
from sidus.pm.mcp import Server
from test_pm_mcp import TASK, call
from test_pm_worktrees import git


def test_default_grants_only_remove_existing_access(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    reviewer = d.agent("engineer")
    code = {"kind": "code", "homelab": False}
    assert access.grants(reviewer, code) == {
        "code": True, "homelab": False, "ask_member": True, "request_hire": True,
        "memory_read": True, "memory_write": True,
    }
    reduced = {**reviewer, "denied": ["code", "request_hire"]}
    got = access.grants(reduced, code)
    assert got == {"code": False, "homelab": False, "ask_member": True, "request_hire": False,
                   "memory_read": True, "memory_write": True}
    assert d.agent("reviewer")["denied"] == []
    assert d.agent("tester")["denied"] == []
    with pytest.raises(ValueError):
        d.update_agent("reviewer", {"denied": ["unknown"]}, owner=True)
    with pytest.raises(ValueError, match="Only the owner's web sign-in"):
        d.update_agent("reviewer", {"denied": ["code"]})


def test_denials_block_delegation_start_and_worker_tools(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    t = d.create_task("T", "x", "engineer", str(WORKSPACE), homelab=True)
    review = d.create_task("T-code", "x", "reviewer", str(WORKSPACE), kind="code")
    d.update_agent("reviewer", {"denied": ["code", "request_hire", "ask_member"]}, owner=True)
    d.update_agent("engineer", {"denied": ["homelab"]}, owner=True)
    pm = Server("manager", d, workspaces=[str(WORKSPACE)])
    code = call(pm, "delegate", **{**TASK, "kind": "code"}, folder=str(WORKSPACE), worker="reviewer")
    lab = call(pm, "delegate", **TASK, folder=str(WORKSPACE), worker="engineer", homelab=True)
    assert code["isError"] and "project code" in code["content"][0]["text"]
    assert lab["isError"] and "homelab access" in lab["content"][0]["text"]

    # Existing work is refused at start if the owner adds a denial later.
    with pytest.raises(ValueError, match="not allowed homelab"):
        runner.job(t, d.agent("engineer"), d, tmp_path / "agents", tmp_path)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        runner.job(review, d.agent("reviewer"), d, tmp_path / "agents", tmp_path)

    t = d.create_task("T2", "x", "reviewer", str(WORKSPACE))
    d.set_task(t["id"], status="running")
    worker = Server("worker", d, t["id"])
    assert "ask_member" not in {x["name"] for x in worker.tools()}
    assert "request_hire" not in {x["name"] for x in worker.tools()}
    assert call(worker, "ask_member", to="engineer", question="Q")["isError"]
    assert "answer" in {x["name"] for x in worker.tools()}
    assert call(worker, "request_hire", role="Writer", why="Need one", workload="Weekly", suggested_model_tier="free")["isError"]


def test_operator_denials_are_ignored():
    task = {"kind": "read", "homelab": False}
    operator = {"operator": True, "denied": ["code", "ask_member", "request_hire"]}
    assert access.grants(operator, task) == {"code": True, "homelab": False, "ask_member": False, "request_hire": False,
                                              "memory_read": False, "memory_write": False}


WORKERS = ["principal-engineer", "engineer", "reviewer", "local-coder", "local-writer", "tester", "builder",
           "refactorer"]
HOMELAB = ["principal-engineer", "engineer"]
BASE_TOOLS = ["finish", "request_hire", "ask_member", "answer"]
TOOLS = {
    "read": BASE_TOOLS, "code": BASE_TOOLS, "homelab": BASE_TOOLS, "review": BASE_TOOLS, "tester": BASE_TOOLS,
    "thread": ["finish", "ask_member", "answer"],
    "scheduled": ["finish", "report", "replies", "request_hire", "ask_member", "answer"],
}
PM_CHAT_TOOLS = [
    "workers", "delegate", "status", "collect", "cancel", "propose_merge", "request_deploy", "host_status", "backlog",
    "backlog_add", "backlog_remove", "review_hire", "ask_member", "answer",
]


def test_default_agents_keep_sandbox_and_tool_baseline_without_denials(tmp_path, monkeypatch):
    home, ctx, trees = tmp_path / "home", tmp_path / "context", tmp_path / "trees"
    repo, data, gh = home / "repo", home / "data", home / "gh"
    claude, codex, ssh, config = home / ".claude", home / ".codex", home / ".ssh", home / ".config"
    key, full = home / "key", home / "full"
    for p in (repo / "app", ctx, data, gh, claude, codex, ssh, config, key, full):
        p.mkdir(parents=True)
    (key / "config").write_text("Host cc\n")
    (repo / "app" / "a.txt").write_text("one\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh))
    monkeypatch.delenv("SIDUS_SANDBOX_READ", raising=False)
    for name, value in (("context_dir", str(ctx)), ("claude_dir", claude), ("codex_home", codex), ("homelab_ssh", key),
                        ("homelab_full_ssh", full), ("homelab_worker", "")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(sandbox, "host_problem", lambda: None)

    d = pmdb.DB(tmp_path / "pm.db")
    agents = {a["id"]: a for a in d.agents()}
    assert sorted(agents) == sorted([*WORKERS, "project-manager", "operator"])
    assert all(a["denied"] == [] for a in agents.values())
    d.x("UPDATE agents SET enabled=1")
    d.x("UPDATE agents SET folders=? WHERE operator=0", (json.dumps([str(home)]),))

    assert [t["name"] for t in Server("manager", d, workspaces=[str(home)]).tools()] == PM_CHAT_TOOLS

    def ro(path, inside=None):
        return ("ro", str(path), str(inside or path))

    hidden = [("hide", "", str(p)) for p in (data, claude, codex, ssh, config, key, full)]
    head = [ro(home)]
    common = repo / ".git"

    for aid in [*WORKERS, "project-manager"]:
        a = d.agent(aid)

        def new(kind, label, **kw):
            return d.create_task(f"{aid} {label}", "Check", aid, str(repo / "app"), kind=kind,
                                 allow_pm=bool(a["is_pm"]), **kw)

        code = new("code", "code")
        code = d.set_task(code["id"], **worktrees.create(code, trees))
        tasks = {"read": new("read", "read"), "code": code, "thread": new("read", "thread", thread=1),
                 "scheduled": d.set_task(new("read", "scheduled")["id"], scheduled="nightly")}
        for kind in ("review", "tester"):
            t = new("read", kind, review_of=code["id"])
            tasks[kind] = d.set_task(t["id"], **worktrees.create(t, trees, code["branch"]))
        if aid in HOMELAB:
            tasks["homelab"] = new("read", "homelab", homelab=True)
        else:
            with pytest.raises(ValueError, match="no homelab access"):
                new("read", "homelab", homelab=True)

        for label, t in tasks.items():
            where = f"{aid} {label}"
            cwd = worktrees.folder(t)
            box = runner.make_box(t, d.agent(aid), cwd, data)
            if t["worktree"]:
                tree = trees / f"task-{t['id']}"
                assert cwd == str(tree / "app"), where
                mounts = [*head, ro(ctx), *hidden, ro(common), ("rw", str(tree), str(tree)), ro(tree / ".git")]
                env = {}
            else:
                assert cwd == str(repo / "app"), where
                mounts = [*head, ro(cwd), ro(ctx), *hidden, ro(common), ro(common)]
                env = {"GIT_DISCOVERY_ACROSS_FILESYSTEM": "1"}
            if label == "homelab":
                mounts.append(ro(key, ssh))
            assert box.mounts == mounts, where
            assert box.env == env, where
            assert box.cwd == cwd, where
            assert box.home == data / "worker-homes" / aid, where
            assert box.state == data / "pm" / "tasks" / f"task-{t['id']}", where
            # What bwrap is told, from the worker's home on: nothing added outside box.mounts.
            want = ["--bind", str(box.home), str(home)]
            for mode, src, dst in [*(ro(p) for p in (sandbox.SIDUS_ROOT / "sidus", *sandbox._python())), *mounts]:
                want += ["--tmpfs", dst] if mode == "hide" else ["--bind" if mode == "rw" else "--ro-bind", src, dst]
            args = box.args()
            assert args[args.index("--bind"):] == [*want, "--chdir", cwd], where
            d.set_task(t["id"], status="running")
            assert [x["name"] for x in Server("worker", d, t["id"]).tools()] == TOOLS[label], where

    # The operator takes only its own tasks, and runs on the machine with its logins covered.
    t = d.create_task("Operate", "Check", "operator", str(repo), operator=True)
    box = runner.operator_box(t, d.agent("operator"), data)
    assert box.mounts == [("hide", "", str(p)) for p in (ssh, key, full, gh, data)]
    assert box.cwd == str(data / "worker-homes" / "operator")
    d.set_task(t["id"], status="running")
    assert [x["name"] for x in Server("worker", d, t["id"]).tools()] == ["finish"]


def test_make_box_refuses_code_task_denied_after_creation(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    t = d.create_task("Code", "Change it", "reviewer", str(WORKSPACE), kind="code")
    d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        runner.make_box(t, d.agent("reviewer"), str(WORKSPACE), tmp_path / "data")


def test_creation_and_approval_refuse_denied_work(tmp_path, monkeypatch):
    from sidus.pm import api
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(api, "_db", d)
    d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        d.create_task("Code", "Change it", "reviewer", str(WORKSPACE), kind="code")

    t = d.create_task("Code", "Inspect it", "engineer", str(WORKSPACE), kind="code")
    d.set_task(t["id"], status="needs_ok")
    d.update_agent("reviewer", {"denied": ["code"]}, owner=True)
    with pytest.raises(ValueError, match="not allowed to change project code"):
        api.approve(t["id"], "reviewer")
