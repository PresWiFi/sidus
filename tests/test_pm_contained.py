from pathlib import Path

from sidus.pm import board
from sidus.pm import worktrees as w

from test_pm_policy import auto, env, git  # noqa: F401 - the fixtures


def chain(r, d, repo, tmp_path, proposed):
    """Three tasks, each built on the one before, and one that changed nothing."""
    r.data_dir = tmp_path / "d"
    tasks = [proposed("a.txt")]
    for name in ("b.txt", "c.txt"):
        t = d.create_task("Next", "x", "engineer", str(repo), [tasks[-1]["id"]], kind="code")
        t = r._place(t)
        (Path(t["worktree"]) / name).write_text(name)
        w.commit(t, "P", "done")
        tasks.append(d.set_task(t["id"], status="done", collected=1, finished=1, reported=1))
    empty = d.create_task("Nothing", "x", "engineer", str(repo), kind="code")
    empty = d.set_task(empty["id"], **w.create(empty, tmp_path / "trees"))
    tasks.append(d.set_task(empty["id"], status="done", collected=1, finished=1, reported=1))
    return tasks


def column(d, t):
    return board.column(d.task(t["id"]), d.reviews(t["id"]))


def test_merging_the_last_of_a_chain_clears_the_earlier_ones(auto, tmp_path):
    d, r, notes, repo, proposed, _ = auto
    d.set_meta("contained_swept", True)
    a, b, c, empty = chain(r, d, repo, tmp_path, proposed)
    assert {column(d, t) for t in (a, b, c, empty)} == {"needs_you"}
    d.set_task(c["id"], sidus_check={"state": "passed", "command": "true", **dict(zip(("commit", "base"), w.heads(c)))})
    r.merge(c["id"])
    assert {column(d, t) for t in (a, b, c, empty)} == {"done"}
    assert d.task(a["id"])["merge_note"].startswith("Included in another merge")
    assert d.task(empty["id"])["merge_note"].startswith("No changes")
    assert Path(a["worktree"]).is_dir() and git(repo, "rev-parse", "--verify", a["branch"])


def test_existing_ones_are_cleared_once_and_the_rest_stay(auto, tmp_path):
    d, r, notes, repo, proposed, _ = auto
    a, b, c, empty = chain(r, d, repo, tmp_path, proposed)
    git(repo, "merge", "-q", "--no-ff", "--no-edit", b["branch"])
    dirty = d.create_task("Dirty", "x", "engineer", str(repo), kind="code")
    dirty = d.set_task(dirty["id"], **w.create(dirty, tmp_path / "trees"))
    (Path(dirty["worktree"]) / "left.txt").write_text("x")
    gone = d.create_task("Gone", "x", "engineer", str(repo), kind="code")
    gone = d.set_task(gone["id"], **w.create(gone, tmp_path / "trees"))
    w.remove(gone, drop_branch=True)
    running = d.create_task("Running", "x", "engineer", str(repo), kind="code")
    running = d.set_task(running["id"], **w.create(running, tmp_path / "trees"))
    reviewing = d.create_task("Reviewing", "x", "engineer", str(repo), kind="code")
    reviewing = d.set_task(reviewing["id"], **w.create(reviewing, tmp_path / "trees"))
    d.create_task("Review", "x", "reviewer", str(repo), [reviewing["id"]], review_of=reviewing["id"])
    for t in (dirty, gone, reviewing):
        d.set_task(t["id"], status="done", collected=1, finished=1, reported=1)
    r.tick(1000)
    assert [d.task(t["id"])["merge"] for t in (a, b, empty)] == ["merged"] * 3   # a was proposed
    assert [d.task(t["id"])["merge"] for t in (c, dirty, gone, running, reviewing)] == [None] * 5
    assert f"merge:{a['id']}" not in d.get_meta("announced")
    d.set_task(empty["id"], merge=None)
    r.tick(1001)
    assert d.task(empty["id"])["merge"] is None
