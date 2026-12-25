"""merge_sidus: Sidus's own code merges without a click, unless somebody or something holds it."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from sidus import tmux
from sidus.asks import MANAGER_STATES
from sidus.pm import decisions, policy, worktrees as w
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git

PLAN = {"adapter": "claude", "model": "sonnet", "tier": "plan"}
CODE = "sidus/auth.py"   # protected without the setting


@pytest.fixture
def free(auto, env, tmp_path):
    """The setting on, the manager's chat in its box, and a repository with guard tests."""
    d, r, notes, repo, proposed, _ = auto
    (repo / "tests" / "guards").mkdir(parents=True)
    (repo / "tests" / "guards" / "test_x.py").write_text("#\n")
    (repo / "requirements.txt").write_text("a\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "guards")
    d.set_meta("policy", policy.get_settings(d) | {"merge_sidus": True, "manager_sandbox": True})
    live = env[2].live
    live["pm"] = {"name": "pm", "claude_id": "c1", "launch": {"box": str(tmp_path / MANAGER_STATES / "pm")}}

    def review(t, agent="reviewer", answer="no", reason="", ran=PLAN, base=None, verdict="approve"):
        base = base or policy.branch_head(t)
        rv = d.create_task("Review", "x", agent, str(repo), [t["id"]], review_of=t["id"])
        return d.set_task(rv["id"], status="done", collected=1, reported=1, verdict=verdict, ran_as=ran, base=base,
                          damage={"answer": answer, "reason": reason, "commit": base} if answer else {})

    def answer(t, answer="no", reason=""):
        return d.set_task(t["id"], damage={"answer": answer, "reason": reason, "commit": policy.branch_head(t)})

    def change(path=CODE, text="b\n", manager="no", **kw):
        t = proposed(path, text=text, verdict=None)
        review(t, **kw)
        return answer(t, manager, "Because.") if manager else t

    def note(t, now=1):
        policy.auto_merge(r, now)
        got = d.task(t["id"])
        return "merged" if got["merge"] == "merged" else got["merge_note"].split("\n")[0]
    return SimpleNamespace(d=d, r=r, repo=repo, live=live, notes=notes, change=change, review=review, answer=answer, note=note,
                           proposed=proposed)


def commit(t, message="more"):
    w.commit(t, "P", message)


def test_a_clean_change_merges_with_no_click(free):
    t = free.change()
    assert free.note(t) == "merged" and (free.repo / CODE).read_text() == "b\n"
    assert not any("You merged" in e["text"] for e in free.d.events())


@pytest.mark.parametrize("how", ["off", "sandbox off", "env", "no chat", "chat without it", "ended", "older chat without it"])
def test_otherwise_nothing_changes(free, monkeypatch, how):
    d, live = free.d, free.live
    if how in ("off", "sandbox off"):
        d.set_meta("policy", policy.get_settings(d) | {"merge_sidus" if how == "off" else "manager_sandbox": False})
    elif how == "env":
        monkeypatch.setenv("SIDUS_MANAGER_SANDBOX", "off")
    elif how == "no chat":
        live.clear()
    elif how == "chat without it":
        live["pm"]["launch"] = {}
    elif how == "ended":
        live["pm"]["exit"] = 0
    else:
        d.chat_seen("c0")
        live["old"] = {"name": "old", "claude_id": "c0", "launch": {}}
    code = free.change()
    assert free.note(code) == f"{policy.HELD}it changes protected files: {CODE}"
    plain = free.proposed("x.txt")   # no damage answers, no commit or model on the review: all as before
    assert free.note(plain) == "merged"


def test_no_answer_from_tmux_means_no_sandbox(free):
    s = policy.get_settings(free.d)
    assert policy.click_free(free.r, s)

    def fail():
        raise tmux.TmuxError("no server")
    free.r.list_sessions = fail
    assert not policy.click_free(free.r, s)


def test_other_repositories_keep_their_rules(free):
    other = free.repo.with_name(free.repo.name + "-other")
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    git(other, "commit", "-qm", "init", "--allow-empty")
    assert free.note(free.proposed("requirements.txt", repo=other)) == "merged"


SIDUS, VEGA, POLARIS = "Sidus holds it: ", "Vega (reviewer, #", "Polaris (project manager) holds it: "


@pytest.mark.parametrize("kw, who, why", [
    ({"ran": PLAN | {"tier": "free"}}, SIDUS, "plan or paid model"),
    ({"ran": PLAN | {"tier": "local"}}, SIDUS, "plan or paid model"),
    ({"ran": PLAN | {"adapter": "local"}}, SIDUS, "plan or paid model"),
    ({"ran": PLAN | {"tier": "paid", "model": "a/b:free"}}, SIDUS, "plan or paid model"),
    ({"ran": {}}, SIDUS, "plan or paid model"),
    ({"agent": "engineer"}, SIDUS, "worked on the change too"),
    ({"base": "0" * 40}, SIDUS, "looked at commit 00000000"),
    ({"answer": ""}, SIDUS, "didn't say what damage"),
    ({"verdict": "changes"}, VEGA, "didn't approve it"),
    ({"answer": "yes", "reason": "Opens a route."}, VEGA, "could do damage: yes. Opens a route."),
    ({"answer": "unsure", "reason": "Can't tell."}, VEGA, "could do damage: unsure. Can't tell."),
    ({"manager": "yes"}, POLARIS, "could do damage: yes. Because."),
    ({"manager": "unsure"}, POLARIS, "could do damage: unsure. Because."),
    ({"manager": None}, POLARIS, "hasn't said"),
    ({"path": "tests/guards/test_y.py"}, SIDUS, "guard tests: tests/guards/test_y.py"),
    ({"path": "requirements.txt"}, SIDUS, "packaging files: requirements.txt"),
    ({"path": "requirements-dev.txt"}, SIDUS, "packaging files"),
    ({"path": "requirements/base.in"}, SIDUS, "packaging files"),
    ({"path": "pyproject.toml"}, SIDUS, "packaging files"),
    ({"path": "docs/setup.py"}, SIDUS, "packaging files"),
    ({"path": "uv.lock"}, SIDUS, "packaging files"),
    ({"path": "sidus/data.bin", "text": "a\0b"}, SIDUS, "can't read these in the diff: sidus/data.bin"),
    ({"path": "sidus/x.so"}, SIDUS, "can't read these in the diff: sidus/x.so"),
    ({"path": "docs/.gitattributes"}, SIDUS, "can't read these in the diff: docs/.gitattributes"),
])
def test_holds(free, kw, who, why):
    t = free.change(**kw)
    note = free.note(t)
    assert note.startswith(policy.HELD) and who in note and why in note, note
    assert ";" not in note, "nothing else holds it"


def test_no_review(free):
    t = free.answer(free.proposed(CODE, text="b\n", verdict=None))
    assert "Sidus holds it: no review by another worker" in free.note(t)


@pytest.mark.parametrize("kind", ["link", "submodule"])
def test_links_and_submodules_are_held(free, kind):
    t = free.proposed(CODE, text="b\n", verdict=None)
    tree = Path(t["worktree"])
    if kind == "link":
        (tree / "odd").symlink_to("sidus")
        commit(t)
    else:
        git(tree, "update-index", "--add", "--cacheinfo", f"160000,{git(free.repo, 'rev-parse', 'HEAD').strip()},odd")
        git(tree, "commit", "-qm", "gitlink")
    free.review(t)
    assert "Sidus holds it: a reviewer can't read these in the diff: odd" in free.note(free.answer(t))


def test_the_owners_patterns_still_hold(free):
    policy.set_settings(free.d, {"protected": ["auth.py"]})
    assert f"The owner holds it: it changes files protected in Settings > Automation: {CODE}" in free.note(free.change())


@pytest.mark.parametrize("where", ["", "installed"])
def test_held_if_sidus_runs_from_the_checkout(free, monkeypatch, where):
    monkeypatch.setenv("SIDUS_DEPLOY_TARGET", str(free.repo / where))
    assert "Sidus holds it: Sidus runs straight from this checkout" in free.note(free.change())


def test_held_without_live_guard_tests(free):
    git(free.repo, "rm", "-rq", "tests/guards")
    git(free.repo, "commit", "-qm", "no guards")
    assert "Sidus holds it: the live branch has no guard tests" in free.note(free.change())


@pytest.mark.parametrize("failed", ["the guard tests failed with code 1: x", "the test command failed with code 1: x"])
def test_failed_tests_hold(free, failed):
    free.r.run_tests = lambda *a: ("failed", failed)
    assert free.note(free.change()) == f"{policy.HELD}Sidus holds it: {failed}"


def test_a_conflict_holds(free):
    a, b = free.change(), free.change(text="c\n")
    assert free.note(a) == "merged"
    assert "Sidus holds it: Conflicts in" in free.note(b, 2)


def test_nobody_lifts_anothers_hold(free):
    t = free.change(answer="yes", reason="Opens a route.")
    free.review(t, agent="principal-engineer")   # a second reviewer says no, and so does the project manager
    note = free.note(t)
    assert VEGA in note and "Opens a route." in note
    (Path(t["worktree"]) / "more.txt").write_text("x\n")
    commit(t)                                    # nor does a new commit
    policy.void_damage(free.d, free.d.task(t["id"]))
    free.review(t, agent="principal-engineer")
    free.answer(t)
    note = free.note(t, 2)
    assert note.count("holds it") == 1 and "Opens a route." in note
    free.r.check()
    assert free.r.merge(t["id"])["merge"] == "merged"   # the owner does


def test_a_retry_doesnt_lift_a_hold(free):
    old = free.change(answer="yes", reason="Opens a route.")
    free.d.set_task(old["id"], merge="discarded")
    t = free.change(text="c\n")
    free.d.x("UPDATE tasks SET retry_of=? WHERE id=?", (old["id"], t["id"]))
    assert "Opens a route." in free.note(t)


def retried(free, t, old, **kw):
    """A done, approving retry of review `old`."""
    new = free.review(t, **kw)
    free.d.x("UPDATE tasks SET review_of=NULL, retry_of=? WHERE id=?", (old["id"], new["id"]))
    return free.d.task(new["id"])


@pytest.mark.parametrize("kw, says", [
    ({}, "merged"),
    ({"agent": "engineer"}, "worked on the change too"),
    ({"ran": {**PLAN, "tier": "free"}}, "didn't run on a plan or paid model"),
    ({"base": "0" * 40}, "looked at commit 00000000"),
    ({"answer": None}, "didn't say what damage"),
    ({"answer": "yes", "reason": "Opens a route."}, "Opens a route."),
])
@pytest.mark.parametrize("other", [False, True])   # another review that counts doesn't make up for the retry
def test_a_retried_review_follows_the_same_rules(free, kw, says, other):
    t = free.change()
    [old] = free.d.reviews(t["id"])
    free.d.set_task(old["id"], status="failed", verdict=None, damage={})
    if other:
        free.review(t, agent="principal-engineer")
    retried(free, t, old, **kw)
    assert says in free.note(t)


def test_a_retried_review_doesnt_lift_damage(free):
    t = free.change(answer="yes", reason="Opens a route.", verdict="changes")
    [old] = free.d.reviews(t["id"])
    new = retried(free, t, old)
    assert [x["id"] for x in free.d.reviews(t["id"])] == [new["id"]]
    assert "Opens a route." in free.note(t)
    told = "\n".join(decisions._damage(free.d, free.d.task(t["id"]), policy.branch_head(t)))
    assert "YES. Opens a route." in told and "approves: NO" in told
    (Path(t["worktree"]) / "more.txt").write_text("x\n")
    commit(t)
    policy.void_damage(free.d, free.d.task(t["id"]))
    assert all(x["damage"]["void"] for x in free.d.reviews(t["id"], every=True))


def test_a_new_commit_needs_new_answers(free):
    t = free.change()
    (Path(t["worktree"]) / "more.txt").write_text("x\n")
    commit(t)
    note = free.note(t)
    assert "looked at commit" in note and POLARIS + "the damage answer is about commit" in note
    free.review(t)
    free.answer(t)   # a held task is looked at again when the answers change
    assert free.note(t, 2) == "merged"


def test_the_managers_own_answer_can_change(free):
    t = free.change(manager="unsure")
    assert POLARIS in free.note(t)
    free.answer(t)
    assert free.note(t, 2) == "merged"


def test_starting_the_sandbox_looks_again(free):
    box = free.live["pm"].pop("launch")
    t = free.change()
    assert "protected files" in free.note(t)
    free.live["pm"]["launch"] = box
    assert free.note(t, 2) == "merged"


def test_off_by_default(env):
    assert policy.get_settings(env[0])["merge_sidus"] is False
