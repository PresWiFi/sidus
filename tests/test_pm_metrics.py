import hashlib

import pytest
from fastapi.testclient import TestClient

from sidus.app import app
from sidus.pm import api as pmapi
from sidus.pm import db as pmdb
from sidus.pm import metrics
from sidus.pm import runner as pmrunner
from conftest import WORKSPACE


@pytest.fixture
def d(tmp_path, monkeypatch):
    x = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(pmapi, "_db", x)
    return x


def task(d, agent="engineer", status="done", end_why="finish", create=None, **fields):
    t = d.create_task("t", "b", agent, str(WORKSPACE), **(create or {}))
    a = d.agent(agent)
    return d.set_task(t["id"], **{"status": status, "end_why": end_why, "started": 1000, "finished": 1060,
                                  "collected": 1060, "tokens": 100,
                                  "ran_as": {k: a[k] for k in ("adapter", "model", "tier")}, **fields})


def review(d, of, verdict):
    return task(d, "reviewer", create={"review_of": of["id"]}, verdict=verdict)


def rates(g):
    return g["first_pass"]["n"], g["rework"]["n"], g["first_pass"]["N"]


def test_clean_piece_and_under_ten(d):
    for _ in range(9):
        task(d)
    g = metrics.summary(d)["overall"]
    assert g["first_pass"] == {"n": 9, "N": 9, "pct": None} and g["rework"]["pct"] is None
    task(d, first_check="failed")
    g = metrics.summary(d)["overall"]
    assert g["first_pass"] == {"n": 9, "N": 10, "pct": 90.0} and g["rework"]["pct"] == 10.0


def test_retry_is_one_piece(d):
    old = task(d, status="failed", end_why="time")
    task(d, create={"retry_of": old["id"]})
    out = metrics.summary(d)
    g = out["overall"]
    assert rates(g) == (0, 1, 1) and g["failures"] == {"time": 1}
    assert g["tokens"] == {"n": 1, "N": 1, "per_piece": 200} and g["minutes"]["per_piece"] == 2
    assert [(m["model"], m["first_pass"]["N"]) for m in out["models"]] == [("sonnet", 1)]
    assert out["difficulties"][0]["difficulty"] == "normal"


def test_fix_task_after_changes_joins_the_piece(d):
    first = task(d)
    review(d, first, "changes")
    task(d, create={"after": [first["id"]]})
    g = metrics.summary(d)["overall"]
    assert rates(g) == (0, 1, 1) and g["tokens"]["per_piece"] == 300
    # after an approved task it is new work
    other = task(d)
    review(d, other, "approve")
    task(d, create={"after": [other["id"]]})
    assert rates(metrics.summary(d)["overall"]) == (2, 1, 3)


def test_moved_and_platform_failures_are_not_the_workers(d):
    moved = {"agent": "principal-engineer", "why": "limit", "started": 900, "ended": 960, "tokens": 50,
             "ran_as": {"adapter": "claude", "model": "opus", "tier": "plan"}}
    task(d, attempts=[moved])
    old = task(d, status="failed", end_why="platform")
    task(d, create={"retry_of": old["id"]})
    task(d, "reviewer", status="failed", end_why="no_start", started=None)
    out = metrics.summary(d)
    assert rates(out["overall"]) == (2, 0, 2) and out["overall"]["failures"] == {}
    assert [w["id"] for w in out["workers"]] == ["engineer"]
    assert out["platform_failures"] == [{"platform": "claude", "failures": {"platform": 2, "no_start": 1}}]


def test_unreported_and_discarded(d):
    task(d, unreported=1, end_why="no_report")
    g = metrics.summary(d)["overall"]
    assert rates(g) == (0, 1, 1) and g["failures"] == {"no_report": 1}
    task(d, merge="discarded")
    assert rates(metrics.summary(d)["overall"]) == (0, 1, 2)


def test_left_out(d):
    task(d, status="cancelled", end_why=None)
    task(d, status="running", end_why=None)
    task(d, create={"thread": 1})
    old = task(d, status="failed")
    task(d, status="cancelled", end_why=None, create={"retry_of": old["id"]})
    assert metrics.summary(d)["overall"]["first_pass"]["N"] == 0


def test_old_tasks_are_estimated(d):
    task(d, end_why=None, sidus_check={"state": "failed"})
    g = metrics.summary(d)["overall"]
    assert g["estimated"] == 1 and rates(g) == (0, 1, 1)


def test_waiting_on_the_owner(d, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(pmdb.time, "time", lambda: now[0])
    t = d.create_task("t", "b", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="needs_ok")
    now[0] += 60
    d.set_task(t["id"], status="done", end_why="finish", collected=now[0], merge="proposed")
    now[0] += 120
    d.set_task(t["id"], merge="merged")
    assert metrics.summary(d)["overall"]["waiting_on_owner"] == {"n": 1, "N": 1, "minutes": 3.0}


@pytest.mark.parametrize("path", ["/api/pm/metrics", "/api/pm/forecast"])
def test_only_the_signed_in_owner(d, client, anon, path):
    t = task(d, status="running", token=hashlib.sha256(b"worker").hexdigest())
    assert t and client.get(path).status_code == 200
    assert anon.get(path).status_code == 401
    tokens = ["worker", pmrunner.pm_token_file(pmapi.settings.data_dir).read_text(),
              pmrunner.manager_token_file(pmapi.settings.data_dir).read_text()]
    integration = client.post("/api/integrations", json={"name": "x"}).json()
    try:
        for token, code in [*((x, 401) for x in tokens), (integration["token"], 403)]:
            assert TestClient(app, headers={"Authorization": f"Bearer {token}"}).get(path).status_code == code
    finally:
        client.delete(f"/api/integrations/{integration['id']}")


@pytest.mark.parametrize("cancelled_first", [True, False])
def test_cancelled_retry_does_not_hide_its_sibling(d, cancelled_first):
    a = task(d, status="failed", end_why="time")
    for cancelled in (cancelled_first, not cancelled_first):
        task(d, create={"retry_of": a["id"]}, **({"status": "cancelled", "end_why": None} if cancelled else {}))
    g = metrics.summary(d)["overall"]
    assert rates(g) == (0, 1, 1) and g["failures"] == {"time": 1} and g["tokens"]["per_piece"] == 200


def test_stuck_on_the_platform_is_not_the_workers(d, monkeypatch):
    t = task(d, status="running", end_why=None, finished=None)
    r = pmrunner.Runner.__new__(pmrunner.Runner)
    r.d = d
    monkeypatch.setattr(r, "_move", lambda *a: False)
    monkeypatch.setattr(r, "_adapter", lambda t: type("A", (), {"exits_when_done": False}))
    monkeypatch.setattr(pmrunner.routing, "mark_down", lambda *a: None)
    r._trouble(t, "Limit reached", 1060, ended=False)
    assert d.task(t["id"])["status"] == "needs_you"
    task(d, create={"retry_of": t["id"]})
    out = metrics.summary(d)
    assert rates(out["overall"]) == (1, 0, 1)
    assert out["platform_failures"] == [{"platform": "claude", "failures": {"platform": 1}}]
