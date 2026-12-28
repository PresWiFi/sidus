"""What damage a Sidus change could do: asked of reviewers and the project manager, tied to a commit."""
from pathlib import Path

from conftest import WORKSPACE
from sidus.config import settings
from sidus.pm import api as pmapi, runner as pmrunner, worktrees as w
from sidus.pm.mcp import Server
from test_pm_mcp import call
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git


def _review(d, t, tmp_path):
    """A running review of `t`, with its copy of the branch."""
    rv = d.create_task("Review", "x", "reviewer", t["cwd"], [t["id"]], review_of=t["id"])
    return d.set_task(rv["id"], status="running", **w.create(rv, tmp_path / "trees", t["branch"]))


def _commit(d, t):
    (w.Path(t["worktree"]) / "more.txt").write_text("more\n")
    w.commit(t, "P", "more")


def test_review_needs_an_answer(auto, tmp_path):
    d, *_, proposed, _ = auto
    t = proposed(review=False)
    rv = _review(d, t, tmp_path)
    srv = Server("worker", d, rv["id"])
    assert "damage" in srv.tools()[0]["inputSchema"]["required"]
    fin = dict(summary="Fine.", verdict="approve")
    for bad in ({}, {"damage": "maybe"}, {"damage": "yes"}, {"damage": "unsure", "damage_reason": "  "}):
        assert call(srv, "finish", **fin, **bad)["isError"], bad
    assert d.task(rv["id"])["status"] == "running"
    assert not call(srv, "finish", **fin, damage="no")["isError"]
    assert d.task(rv["id"])["damage"] == {"answer": "no", "reason": "", "commit": w.git(
        "rev-parse", t["branch"], cwd=t["repo"]).strip()}


def test_other_repositories_are_not_asked(auto, tmp_path):
    d, *_, proposed, _ = auto
    repo = WORKSPACE / f"other-{tmp_path.name}"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-qm", "init", "--allow-empty")
    t = proposed(review=False, repo=repo)
    srv = Server("worker", d, _review(d, t, tmp_path)["id"])
    assert "damage" not in srv.tools()[0]["inputSchema"]["properties"]
    assert not call(srv, "finish", summary="Fine.", verdict="approve")["isError"]
    assert not call(Server("manager", d, pm_chat=True), "propose_merge", id=t["id"], why="x")["isError"]


def test_only_the_pm_token_answers_as_manager(auto, client, anon, monkeypatch):
    d, *_, proposed, _ = auto
    monkeypatch.setattr(pmapi, "_db", d)
    t = proposed(review=False)
    worker = d.create_task("A", "a", "reviewer", str(WORKSPACE))
    worker_token = Path(pmrunner.job(worker, d.agent("reviewer"), d, WORKSPACE / "agents", settings.data_dir).mcp["env"]["SIDUS_TOKEN_FILE"]).read_text()

    def propose(token, **more):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "propose_merge", "arguments": {"id": t["id"], "why": "x", **more}}}
        return anon.post("/api/pm/mcp", json=msg, headers={"Authorization": f"Bearer {token}", "x-sidus-manager": "pm"}).json()["result"]

    other = pmrunner.manager_token_file(settings.data_dir).read_text()
    assert propose(other, damage="no")["isError"] and propose(worker_token, damage="no")["isError"]
    assert d.task(t["id"])["damage"] == {}
    pm = pmrunner.pm_token_file(settings.data_dir).read_text()
    assert propose(pm)["isError"] and propose(pm, damage="yes")["isError"]
    assert not propose(pm, damage="yes", damage_reason="Changes sign-in.")["isError"]
    answer = d.task(t["id"])["damage"]
    assert (answer["answer"], answer["reason"]) == ("yes", "Changes sign-in.")
    assert not propose(other)["isError"] and d.task(t["id"])["damage"] == answer   # proposing without one keeps it


def test_a_new_commit_voids_the_answers(auto, client, monkeypatch, tmp_path):
    d, *_, proposed, _ = auto
    monkeypatch.setattr(pmapi, "_db", d)
    t = proposed(review=False)
    rv = _review(d, t, tmp_path)
    assert not call(Server("worker", d, rv["id"]), "finish", summary="s", verdict="approve", damage="no")["isError"]
    assert not call(Server("manager", d, pm_chat=True), "propose_merge", id=t["id"], why="x", damage="no")["isError"]
    voided = lambda: [d.task(i)["damage"].get("void", False) for i in (t["id"], rv["id"])]  # noqa: E731
    client.get("/api/pm/tasks")
    assert voided() == [False, False]
    _commit(d, t)
    got = client.get(f"/api/pm/tasks/{t['id']}").json()
    assert got["damage"]["void"] and voided() == [True, True]


def test_merging_keeps_the_record_and_still_merges(auto, tmp_path):
    d, r, _, repo, proposed, _ = auto
    t = proposed(review=False)
    assert not call(Server("manager", d, pm_chat=True), "propose_merge", id=t["id"], why="x", damage="no")["isError"]
    _commit(d, t)   # nothing looked at the answer since
    r.check()
    assert r.merge(t["id"])["merge"] == "merged" and (repo / "more.txt").exists()
    assert d.task(t["id"])["damage"]["void"]
