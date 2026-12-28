"""Leftover conflict markers are refused, and a proposed merge that conflicts becomes a task for the release agent."""
from pathlib import Path

import pytest

from sidus.pm import mcp, policy, release, routing, sandbox, worktrees as w
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git, repo, task  # noqa: F401

ID = "release-agent"
OPEN, MID, CLOSE = "<" * 7, "=" * 7, ">" * 7   # not written out: this file is committed by Sidus too
LEFT = f"{OPEN} HEAD\nmine\n{MID}\ntheirs\n{CLOSE} main\n"


def write(t, path, text):
    f = Path(t["worktree"]) / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


# ---------- markers ----------

@pytest.mark.parametrize("text", [LEFT, f"{CLOSE} main\n", LEFT.replace("\n", "\r\n"), f"{'|' * 7} base\n", f"{'<' * 12} HEAD\n"])
def test_commit_refuses_markers(repo, tmp_path, text):
    t = task(repo, tmp_path)
    write(t, "app/b.txt", text)
    with pytest.raises(w.Markers, match="app/b.txt"):
        w.check_markers(t)
    with pytest.raises(w.Markers, match="app/b.txt"):
        w.commit(t, "V", "s")
    assert git(repo, "rev-parse", t["branch"]).strip() == t["base"]
    write(t, "app/b.txt", "fine\n")
    w.check_markers(t)
    assert w.commit(t, "V", "s")


def test_lines_that_only_look_like_markers_pass(repo, tmp_path):
    (repo / "about.md").write_text(LEFT)   # was there before
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "docs")
    t = task(repo, tmp_path)
    write(t, "about.md", "More.\n" + LEFT)
    write(t, "head.md", f"Install\n{MID}\n")
    write(t, "x.py", f"a = '{OPEN} HEAD'\n{'<' * 6} x\n{OPEN}x\n")
    assert w.commit(t, "V", "s")
    w.merge(t)
    assert (repo / "head.md").exists()


def test_merge_refuses_markers_already_on_the_branch(repo, tmp_path):
    t = task(repo, tmp_path)
    write(t, "app/b.txt", LEFT)
    git(t["worktree"], "add", ".")
    git(t["worktree"], "commit", "-qm", "by hand")
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(w.Markers, match="app/b.txt"):
        w.merge(t)
    with pytest.raises(w.Markers):
        w.trial_merge(t, tmp_path / "trial", *w.heads(t))
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""


def clash(repo, tmp_path, mine="mine\n", theirs="theirs\n"):
    """A conflict worktree: a branch and main both changed app/a.txt."""
    t = task(repo, tmp_path)
    write(t, "app/a.txt", mine)
    w.commit(t, "V", "s")
    (repo / "app/a.txt").write_text(theirs)
    (repo / "live.txt").write_text("live\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "live")
    assert w.conflicts(t) == ["app/a.txt"] and git(repo, "status", "--porcelain") == ""
    c = task(repo, tmp_path, id=2, base=t["branch"])
    c["base"] = w.start_merge(c)
    return t, c


def test_a_merge_is_begun_and_finished(repo, tmp_path):
    t, c = clash(repo, tmp_path)
    f = Path(c["worktree"]) / "app/a.txt"
    assert OPEN in f.read_text() and (Path(c["worktree"]) / "live.txt").exists()
    for left in (f.read_text(), f"mine\n{MID}\ntheirs\n"):   # also a divider alone
        f.write_text(left)
        with pytest.raises(w.Markers):
            w.commit(c, "R", "s")
    f.write_text("both\n")
    assert w.commit(c, "R", "s") and not w.commit(c, "R", "again")
    assert w.changes(c)["files"] == [{"path": "app/a.txt", "status": "changed", "added": 1, "removed": 1}]
    assert w.built_on(c, t) and w.conflicts(c) == []
    w.merge(c)
    assert (repo / "app/a.txt").read_text() == "both\n"


def test_a_merge_that_keeps_one_side_is_still_committed(repo, tmp_path):
    t, c = clash(repo, tmp_path)
    write(c, "app/a.txt", "theirs\n")
    assert w.commit(c, "R", "s") and w.changes(c)["files"] == []


def test_headings_from_both_sides_are_no_divider(repo, tmp_path):
    head = f"Install\n{MID}\n"
    t, c = clash(repo, tmp_path, head + "a\n", head.replace("Install", "Upgrade") + "b\n")
    write(c, "app/a.txt", head + "a\n" + head + "b\n")
    assert w.commit(c, "R", "s")


# ---------- the conflict task ----------

@pytest.fixture
def clashing(auto, monkeypatch):
    """Two proposed changes to x.txt, the first merged, and the release agent on."""
    d, r, notes, repo, proposed, _ = auto
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    policy.set_settings(d, {"release_agent": True, "auto_merge": False})
    one, two = proposed("x.txt", text="one\n"), proposed("x.txt", text="two\n")
    r.check()
    r.merge(one["id"])
    return d, r, repo, two


def resolve(d, r, text="one\ntwo\n"):
    release.conflicts(r, 1)
    c = d.tasks()[0]
    c = d.set_task(r._place(c)["id"], status="running", started=1)
    if text:
        write(c, "x.txt", text)
    return c


def finish(d, r, c):
    mcp.Server("worker", d, c["id"]).call("finish", {"summary": "Kept both."})
    r._collect({}, 1)
    return d.task(c["id"])


def review(d, r, c, agent="reviewer", verdict="approve"):
    r._review(1)
    for x in d.reviews(c["id"]):
        d.set_task(x["id"], agent=agent, base=policy.branch_head(d.task(c["id"])), status="done", collected=1, verdict=verdict)
    r._review(2)


def test_off_changes_nothing(clashing):
    d, r, repo, two = clashing
    policy.set_settings(d, {"release_agent": False})
    before = d.task(two["id"]), len(d.tasks())
    release.conflicts(r, 1)
    assert (d.task(two["id"]), len(d.tasks())) == before


def test_a_conflict_becomes_one_task(clashing):
    d, r, repo, two = clashing
    release.conflicts(r, 1)
    c, t = d.tasks()[0], d.task(two["id"])
    assert (c["agent"], c["kind"], c["conflict_of"], c["retry_of"], c["review"]) == (ID, "code", two["id"], two["id"], 1)
    assert "- x.txt" in c["brief"] and t["merge"] is None and f"#{c['id']} resolves them" in t["merge_note"]
    n = len(d.tasks())
    d.set_task(two["id"], merge="proposed")
    d.set_task(c["id"], status="failed")
    r.merge_seen.clear()
    release.conflicts(r, 2)
    assert len(d.tasks()) == n


def test_a_conflict_task_keeps_propose_only(clashing):
    d, r, repo, two = clashing
    d.set_task(two["id"], proposed=1)
    release.conflicts(r, 1)
    assert d.tasks()[0]["conflict_of"] == two["id"] and d.tasks()[0]["proposed"]


def test_a_tick_makes_it(clashing):
    d, r, repo, two = clashing
    r.automate = True
    r.tick(1)
    assert [t["conflict_of"] for t in d.tasks() if t["agent"] == ID] == [two["id"]]


@pytest.mark.parametrize("why", ["clean", "no test command", "paused", "review open"])
def test_when_there_is_no_conflict_task(clashing, why):
    d, r, repo, two = clashing
    if why == "clean":
        git(repo, "reset", "-q", "--hard", two["base"])
    elif why == "no test command":
        policy.set_settings(d, {"test_cmd": ""})
    elif why == "paused":
        d.set_meta("paused", True)
    else:
        d.set_task(two["id"], reviewed=None)
    n = len(d.tasks())
    release.conflicts(r, 1)
    assert len(d.tasks()) == n


def test_finish_and_collect_refuse_leftovers(clashing):
    d, r, repo, two = clashing
    c = resolve(d, r, text=None)
    assert OPEN in (Path(c["worktree"]) / "x.txt").read_text()
    with pytest.raises(ValueError, match="markers are left in x.txt"):
        mcp.Server("worker", d, c["id"]).call("finish", {"summary": "Done."})
    assert d.task(c["id"])["status"] == "running"
    d.set_task(c["id"], status="done", finished=1)   # however it got past that
    r._collect({}, 1)
    c = d.task(c["id"])
    assert c["status"] == "failed" and "markers" in c["merge_note"] and not c["files"]
    assert policy.branch_head(c) == policy.branch_head(d.task(two["id"]))
    r._review(1)
    assert not d.reviews(c["id"])


def test_reviewed_by_another_tested_then_merged(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r))
    assert c["status"] == "done" and [f["path"] for f in c["files"]] == ["x.txt"]
    pm = mcp.Server("manager", d)
    propose = lambda: pm._propose(d.task(c["id"]), "Both kept.")  # noqa: E731
    with pytest.raises(ValueError, match="isn't finished"):
        propose()
    review(d, r, c, agent="engineer")   # wrote the original work
    for refused in (propose, lambda: (r.check(), r.merge(c["id"]))):
        with pytest.raises(ValueError, match="another worker has to approve"):
            refused()
    for x in d.reviews(c["id"]):
        d.set_task(x["id"], agent="reviewer")
    propose()
    r.run_tests = lambda *a: ("failed", "broken")
    d.set_task(c["id"], sidus_check={"state": "pending"})
    r.check()
    with pytest.raises(ValueError, match="pass Sidus's tests"):
        r.merge(c["id"])
    r.run_tests = lambda *a: ("passed", "")
    r.test_again(c["id"])
    with pytest.raises(policy.Untested):
        r.merge(c["id"])
    r.check()
    policy.set_settings(d, {"test_cmd": ""})
    with pytest.raises(ValueError, match="pass Sidus's tests"):
        r.merge(c["id"])
    policy.set_settings(d, {"test_cmd": "true"})
    r.merge(c["id"])
    assert (repo / "x.txt").read_text() == "one\ntwo\n"
    old = d.task(two["id"])
    assert old["merge"] == "merged" and f"#{c['id']}" in old["merge_note"] and git(repo, "branch", "--list", "sidus/*") == ""


@pytest.mark.parametrize("how", ["changes", "own", "older commit"])
def test_what_is_no_approval(clashing, how):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r))
    review(d, r, c, agent=ID if how == "own" else "reviewer", verdict="changes" if how == "changes" else "approve")
    if how == "older commit":
        for x in d.reviews(c["id"]):
            d.set_task(x["id"], base=two["base"])
    assert "another worker" in policy.unreviewed(d, d.task(c["id"]))


def test_who_reviews(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r))
    d.update_agent("reviewer", {"fallback": ["engineer", "refactorer"]}, owner=True)
    assert {a["id"] for _, a in routing.reviewers(d, c, 1)}.isdisjoint({ID, "engineer"})
    assert "--cc" in routing.review_brief("review", c) and "--cc" not in routing.review_brief("review", d.task(two["id"]))
    rv = r._start_reviews(c, 1)[0]
    assert routing.authors(d, rv) == {ID, "engineer"}
    with pytest.raises(ValueError, match="review tasks"):
        d.create_task("Review", "x", ID, str(repo), [c["id"]], review_of=c["id"])


def test_a_retry_begins_the_merge_again(clashing):
    d, r, repo, two = clashing
    c = resolve(d, r, text=None)
    d.set_task(c["id"], status="failed", finished=1)
    r._collect({}, 1)
    new = r._place(r.retry(c["id"]))
    assert new["conflict_of"] == two["id"] and OPEN in (Path(new["worktree"]) / "x.txt").read_text()
    d.set_task(new["id"], status="running", started=1)
    write(new, "x.txt", "both\n")
    assert [f["path"] for f in finish(d, r, new)["files"]] == ["x.txt"]


def test_the_branch_is_gone(clashing):
    d, r, repo, two = clashing
    release.conflicts(r, 1)
    r.discard(two["id"])
    with pytest.raises(ValueError, match="is gone"):
        r._place(d.tasks()[0])


def test_live_moves_on_after_the_resolution(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r))
    review(d, r, c)
    (repo / "x.txt").write_text("three\n")
    git(repo, "commit", "-qam", "three")
    d.set_task(c["id"], merge="proposed")
    release.conflicts(r, 1)
    n = d.tasks()[0]
    assert n["retry_of"] == c["id"] and n["conflict_of"] == two["id"]
    n = d.set_task(r._place(n)["id"], status="running", started=1)
    write(n, "x.txt", "three\ntwo\n")
    n = finish(d, r, n)
    review(d, r, n)
    r.check()
    r.merge(n["id"])
    assert [d.task(i)["merge"] for i in (two["id"], c["id"], n["id"])] == ["merged"] * 3


# ---------- ways around the review ----------

def follow_up(d, r, c, agent="engineer", files=(("more.txt", "more\n"),)):
    """A finished task built on the branch of `c`."""
    t = d.create_task("Follow up", "x", agent, c["cwd"], [c["id"]], kind="code", review=True)
    t = d.set_task(r._place(t)["id"], status="running", started=1)
    for path, text in files:
        write(t, path, text)
    return finish(d, r, t)


def test_work_built_on_an_unapproved_resolution_is_held(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r, "garbage\n"))
    review(d, r, c, verdict="changes")
    t = follow_up(d, r, c)
    r.check()
    d.set_task(t["id"], reviewed=1)   # settled, without any review
    for refused in (lambda: r.merge(t["id"]), lambda: mcp.Server("manager", d)._propose(d.task(t["id"]), "x")):
        with pytest.raises(ValueError, match=f"resolution of #{c['id']}, which isn't approved"):
            refused()
    later = follow_up(d, r, d.task(t["id"]), files=[("last.txt", "x\n")])   # through another task
    assert f"#{c['id']}" in policy.unreviewed(d, later)
    r.discard(c["id"])   # its commits are still in there
    assert f"#{c['id']}" in policy.unreviewed(d, d.task(t["id"])) and not (repo / "more.txt").exists()


def test_a_follow_up_that_fixes_the_resolution(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r, "garbage\n"))
    review(d, r, c, verdict="changes")
    t = follow_up(d, r, c, agent="refactorer", files=[("x.txt", "one\ntwo\n")])
    assert routing.wrote(d, t) == {"refactorer", ID, "engineer"}
    r._review(1)
    brief = d.reviews(t["id"])[0]["brief"]
    assert f"task #{c['id']} resolved the conflicts" in brief and f"git diff {c['base']} HEAD" in brief
    review(d, r, t, agent=ID)
    assert policy.unreviewed(d, t)
    review(d, r, t)
    later = follow_up(d, r, t, files=[("last.txt", "x\n")])
    assert policy.unreviewed(d, t) == policy.unreviewed(d, later) == ""
    d.set_task(t["id"], sidus_check=d.task(t["id"])["sidus_check"] | {"state": "pending"})
    r.run_tests = lambda *a: ("failed", "broken")
    r.check()
    with pytest.raises(ValueError, match="pass Sidus's tests"):
        r.merge(t["id"])
    r.run_tests = lambda *a: ("passed", "")
    r.test_again(t["id"])
    r.check()
    r.merge(t["id"])
    assert (repo / "x.txt").read_text() == "one\ntwo\n"
    for i in (c["id"], two["id"]):
        assert d.task(i)["merge"] == "merged" and f"#{t['id']}" in d.task(i)["merge_note"]


def test_work_built_on_an_approved_resolution_merges(clashing):
    d, r, repo, two = clashing
    c = finish(d, r, resolve(d, r))
    review(d, r, c)
    t = follow_up(d, r, c)
    d.set_task(t["id"], reviewed=1)
    r.check()
    r.merge(t["id"])
    assert [d.task(i)["merge"] for i in (two["id"], c["id"], t["id"])] == ["merged"] * 3


def merge_open(t):
    return w.merging(t) and policy.branch_head(t) == t["built_from"][-1][1]


@pytest.mark.parametrize("ended", [{"status": "failed"}, {"status": "cancelled"}, {"status": "done", "unreported": 1}])
def test_a_merge_isnt_finished_for_a_task_that_isnt_done(clashing, ended):
    d, r, repo, two = clashing
    c = resolve(d, r, "half\n")   # no markers left, as with a deleted or binary file
    d.set_task(c["id"], finished=1, **ended)
    r._collect({}, 1)
    c = d.task(c["id"])
    assert merge_open(c) and not c["files"] and c["status"] != "done" and "merge wasn't finished" in c["merge_note"]
    assert routing.resolutions(d, d.task(two["id"])) == {}
    new = r._place(r.retry(c["id"]))
    assert merge_open(new) and OPEN in (Path(new["worktree"]) / "x.txt").read_text()


def test_a_retry_of_a_conflict_task_that_never_started(clashing):
    d, r, repo, two = clashing
    release.conflicts(r, 1)
    c = d.set_task(d.tasks()[0]["id"], status="cancelled", finished=1)
    r._collect({}, 1)
    assert merge_open(r._place(r.retry(c["id"])))


def test_an_idle_worker_doesnt_finish_the_merge(clashing):
    d, r, repo, two = clashing
    c = resolve(d, r, "half\n")
    assert not r._unreported(c, "It sat idle.", 2, "no_report")
    r._save(c)
    c = d.task(c["id"])
    assert merge_open(c) and c["status"] == "running" and not c["files"] and r._empty_retry(c)
    write(c, "x.txt", "one\ntwo\n")   # it can still finish
    c = finish(d, r, c)
    assert c["status"] == "done" and not w.merging(c) and [f["path"] for f in c["files"]] == ["x.txt"]


@pytest.mark.parametrize("link", ["retry_of", "after", "built_from"])
def test_earlier_authors_dont_approve_the_resolution(clashing, link):
    d, r, repo, two = clashing
    first = d.create_task("First", "x", "refactorer", str(repo), kind="code")
    first = d.set_task(first["id"], status="done", collected=1, attempts=[{"agent": "coder", "why": "x"}])
    if link == "retry_of":
        d.x("UPDATE tasks SET retry_of=? WHERE id=?", (first["id"], two["id"]))
    else:
        d.set_task(two["id"], **{link: [first["id"]] if link == "after" else [[first["id"], two["base"]]]})
    c = finish(d, r, resolve(d, r))
    assert routing.wrote(d, c) == {ID, "engineer", "refactorer", "coder"}
    review(d, r, c, agent="refactorer")
    assert "another worker" in policy.unreviewed(d, d.task(c["id"]))
    review(d, r, c)
    assert policy.unreviewed(d, d.task(c["id"])) == ""
