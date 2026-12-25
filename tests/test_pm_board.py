import itertools

import pytest
from fastapi.testclient import TestClient

from sidus.app import app
from sidus.pm import api, automation, board, goals
from sidus.pm import db as pmdb

IDS = [c for c, _ in board.COLUMNS]


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


def task(d, **kw):
    return d.create_task("x", "y", "reviewer", "/tmp", **kw)


def test_every_task_state_has_one_column():
    seen = set()
    for status, collected, check, review, reviewed, branch, merge in itertools.product(
            pmdb.STATUSES, (None, 1.0), ({}, {"state": "pending"}, {"state": "failed"}), (0, 1), (None, 1.0),
            (None, "b"), (None, *pmdb.MERGE)):
        t = dict(status=status, collected=collected, sidus_check=check, review=review, reviewed=reviewed,
                 branch=branch, merge=merge)
        for reviews in ([], *([{"status": s}] for s in pmdb.STATUSES)):
            got = board.column(t, reviews)
            assert got in IDS and got != "planned"
            seen.add(got)
    assert seen == set(IDS) - {"planned"}


@pytest.mark.parametrize("fields, reviews, column", [
    ({"status": "waiting"}, [], "waiting"),
    ({"status": "queued"}, [], "running"),
    ({"status": "running"}, [], "running"),
    ({"status": "needs_ok"}, [], "needs_you"),
    ({"status": "needs_you"}, [], "needs_you"),
    ({"status": "done", "collected": None}, [], "checking"),
    ({"sidus_check": {"state": "pending"}}, [], "checking"),
    ({"review": 1}, [], "checking"),
    ({}, [{"status": "running"}], "checking"),
    ({}, [{"status": "needs_ok"}], "needs_you"),
    ({"branch": "b"}, [], "needs_you"),
    ({"branch": "b", "merge": "proposed"}, [], "needs_you"),
    ({"branch": "b", "merge": "merged"}, [], "done"),
    ({"status": "failed"}, [], "done"),
    ({"status": "cancelled"}, [], "done"),
])
def test_column(fields, reviews, column):
    t = dict(status="done", collected=1.0, sidus_check={}, review=0, reviewed=None, branch=None, merge=None) | fields
    assert board.column(t, reviews) == column


def test_reviews_nest_and_only_the_latest_retry_shows(d):
    first = task(d)
    d.set_task(first["id"], status="failed", collected=1.0)
    second = task(d, retry_of=first["id"])
    review = task(d, review_of=second["id"])
    d.set_task(review["id"], status="failed", collected=1.0)
    again = task(d, retry_of=review["id"])
    d.add_backlog("later")
    out = sorted(board.cards(d), key=lambda c: c["type"], reverse=True)
    assert [(c["type"], c["column"]) for c in out] == [("task", "waiting"), ("backlog", "planned")]
    assert out[0]["id"] == second["id"] and [r["id"] for r in out[0]["reviews"]] == [again["id"]]


def test_an_older_try_with_an_unmerged_branch_stays(d):
    old = task(d)
    d.set_task(old["id"], status="done", collected=1.0, branch="b", merge="proposed")
    new = task(d, retry_of=old["id"])
    assert {c["id"]: c["column"] for c in board.cards(d)} == {old["id"]: "needs_you", new["id"]: "waiting"}
    d.set_task(old["id"], merge="discarded")
    assert [c["id"] for c in board.cards(d)] == [new["id"]]


@pytest.mark.parametrize("moved", ["first", "second"])
def test_moving_a_retried_task_takes_every_try_and_review(d, moved):
    g = goals.create_goal(d, "g")
    old, new = (goals.create_milestone(d, g["id"], n)["id"] for n in ("old", "new"))
    tries = {"first": task(d, milestone=old)}
    d.set_task(tries["first"]["id"], status="failed", collected=1.0)
    review = task(d, review_of=tries["first"]["id"], milestone=old)
    d.set_task(review["id"], status="failed", collected=1.0)
    again = task(d, retry_of=review["id"], milestone=old)   # a retried review has no review_of
    d.set_task(again["id"], status="done", collected=1.0)
    tries["second"] = task(d, retry_of=tries["first"]["id"], milestone=old)
    other = task(d, milestone=old)
    d.set_plan("tasks", tries[moved]["id"], {"milestone": new})
    family = [tries["first"], tries["second"], review, again]
    assert {d.task(t["id"])["milestone"] for t in family} == {new}
    assert d.task(other["id"])["milestone"] == old
    assert goals.unfinished(d, old) == [other["id"]] and tries["first"]["id"] not in goals.unfinished(d, new)
    assert {c["id"] for c in board.cards(d)} == {other["id"], tries["second"]["id"]}


def test_moving_a_retried_review_takes_its_earlier_try(d):
    g = goals.create_goal(d, "g")
    m = goals.create_milestone(d, g["id"], "m")["id"]
    built = task(d)
    review = task(d, review_of=built["id"])
    d.set_task(review["id"], status="failed", collected=1.0)
    again = task(d, retry_of=review["id"])
    d.set_plan("tasks", again["id"], {"milestone": m})
    assert d.task(review["id"])["milestone"] == m and d.task(built["id"])["milestone"] is None


def test_board_api(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_db", pmdb.DB(tmp_path / "web.db"))
    assert client.get("/api/pm/board").status_code == 404          # planning off
    assert api.pm_state()["planning"] is False
    automation.set_settings(api.db(), {"planning": True})
    g = goals.create_goal(api.db(), "<b>g</b>")
    goals.create_milestone(api.db(), g["id"], "m")
    out = client.get("/api/pm/board").json()
    assert [c[0] for c in out["columns"]] == IDS and out["goals"][0]["milestones"][0]["title"] == "m"
    assert TestClient(app, headers={"X-Sidus": "1"}).get("/api/pm/board").status_code == 401
    token = {"Authorization": "Bearer anything", "X-Sidus": "1"}
    assert TestClient(app, headers=token).get("/api/pm/board").status_code == 401
