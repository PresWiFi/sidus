"""History kept for metrics: why a task ended, its first test result, and plan usage over time."""
import sqlite3

import pytest

from conftest import WORKSPACE
from sidus.pm import db as pmdb
from sidus.pm import mcp
from test_pm_checks import check, proposal  # noqa: F401
from test_pm_runner import env  # noqa: F401


def start(env, agent="principal-engineer", **more):  # noqa: F811
    d, r, fake, *_ = env
    t = d.create_task("A", "a", agent, str(WORKSPACE), **more)
    r.tick()
    return d.task(t["id"])


def ended(d, t, status, why):
    got = d.task(t["id"])
    assert (got["status"], got["end_why"]) == (status, why)


@pytest.mark.parametrize("status, stored, why", [("done", "done", "finish"), ("failed", "failed", "finish"),
                                                 ("blocked", "needs_you", None)])
def test_finish(env, status, stored, why):  # noqa: F811
    d = env[0]
    t = start(env)
    mcp.Server("worker", d, t["id"]).call("finish", {"summary": "s", "status": status})
    ended(d, t, stored, why)


def test_time(env):  # noqa: F811
    d, r = env[:2]
    t = start(env)
    r.tick(now=t["started"] + 3700)
    ended(d, t, "failed", "time")


def test_tokens(env, monkeypatch):  # noqa: F811
    d, r = env[:2]
    monkeypatch.setattr(r, "_used", lambda t: {"tokens": 5000})
    t = start(env, token_budget=1000)
    r.tick()
    ended(d, t, "failed", "tokens")


def test_no_start(env):  # noqa: F811
    d = env[0]
    d.update_agent("local-coder", {"enabled": True, "fallback": []})
    ended(d, start(env, "local-coder"), "failed", "no_start")


def test_platform(env):  # noqa: F811
    d, r = env[:2]
    d.update_agent("principal-engineer", {"fallback": []})
    t = start(env)
    r._trouble(t, "The limit is reached", 1000, True)
    ended(d, t, "failed", "platform")


def test_tab_closed(env):  # noqa: F811
    d, r, fake, *_ = env
    t = start(env)
    del fake.live[f"task-{t['id']}"]
    r.tick(now=t["started"] + 1000)
    ended(d, t, "failed", "tab_closed")


def test_exited(env):  # noqa: F811
    d, r, fake, *_ = env
    r.capture = lambda name, lines: "boom"
    t = start(env)
    fake.live[f"task-{t['id']}"].update(claude=None, exit=1)
    r.tick(now=t["started"] + 100)
    ended(d, t, "failed", "exited")


def test_no_report(env):  # noqa: F811
    d, r = env[:2]
    a = start(env)
    d.set_task(a["id"], status="done", collected=1)
    t = d.create_task("R", "r", "reviewer", str(WORKSPACE))
    d.x("UPDATE tasks SET status='running', review_of=? WHERE id=?", (a["id"], t["id"]))
    assert r._unreported(d.task(t["id"]), "Idle.", 1000, "no_report")
    ended(d, t, "done", "no_report")


def test_dependency(env):  # noqa: F811
    d, r = env[:2]
    a = d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    b = d.create_task("B", "b", "principal-engineer", str(WORKSPACE), after=[a["id"]])
    d.set_task(a["id"], status="cancelled")
    r.tick()
    ended(d, b, "failed", "dependency")


def test_merge_retest_keeps_first_check(proposal):  # noqa: F811
    p = proposal
    assert p.now()["first_check"] == "passed"
    p.move("y.txt")
    p.r.check()
    assert p.now()["sidus_check"]["state"] == "failed" and p.now()["first_check"] == "passed"


def test_old_database_upgrades(tmp_path):
    path = tmp_path / "pm.db"
    old = pmdb.DB(path)
    tid = old.create_task("A", "a", "engineer", str(WORKSPACE))["id"]
    old.con.close()
    con = sqlite3.connect(path)
    con.executescript("ALTER TABLE tasks DROP COLUMN end_why; ALTER TABLE tasks DROP COLUMN first_check; "
                      "DROP TABLE plan_samples; CREATE TABLE plan_samples (platform, \"window\", resets, pct, at);")
    con.close()
    d = pmdb.DB(path)
    assert d.task(tid)["end_why"] is None and d.task(tid)["first_check"] is None
    assert d.q("SELECT seen FROM plan_samples") == []


def test_plan_samples(env):  # noqa: F811
    d, r = env[:2]
    usage = {"claude": [{"name": "Claude 5-hour", "pct": 10, "resets": 5.0}]}
    r.plans = lambda: usage
    rows = lambda: [(x["pct"], x["at"]) for x in d.q("SELECT * FROM plan_samples ORDER BY at")]  # noqa: E731
    r.tick(now=1000)
    usage["claude"][0]["pct"] = 20
    r.tick(now=2000)                                   # changed, but too soon
    assert rows() == [(10, 1000)]
    r.tick(now=2800)
    r.tick(now=9000)                                   # unchanged
    assert rows() == [(10, 1000), (20, 2800)]
    d.sample_plans({}, 1000 + pmdb.SAMPLE_KEEP + 1)    # pruned after 180 days
    assert rows() == [(20, 2800)]
