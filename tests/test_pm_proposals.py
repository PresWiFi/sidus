import pytest
from fastapi.testclient import TestClient

from sidus.app import app
from sidus.pm import proposals
from sidus.pm.mcp import Server
from test_pm_metrics import d, task  # noqa: F401 - d is a fixture

NOW = 100 * proposals.DAY
DAY = proposals.DAY


def done(d, at=NOW - DAY, **fields):
    return task(d, finished=at, **fields)


def found(d, kind, now=NOW):
    proposals.run(d, now)
    return [p for p in proposals.listing(d, now) if p["kind"] == kind]


def test_high_rework_at_threshold(d):
    for _ in range(3):
        done(d)
    done(d, first_check="failed")
    done(d, first_check="failed")   # 2 of 5 = 40%
    assert [p["subject"] for p in found(d, "high_rework")] == ["engineer"]


@pytest.mark.parametrize("good,bad", [(4, 0), (0, 4), (4, 2)])   # too few pieces; too low a share (2/6)
def test_high_rework_below(d, good, bad):
    for i in range(good + bad):
        done(d, **({"first_check": "failed"} if i < bad else {}))
    assert found(d, "high_rework") == []


def test_budget_stops(d):
    done(d, status="failed", end_why="time")
    done(d, status="failed", end_why="tokens")
    done(d, NOW - 15 * DAY, status="failed", end_why="time")   # too old
    assert found(d, "budget_stops") == []
    done(d, NOW - 14 * DAY, status="failed", end_why="time")
    assert len(found(d, "budget_stops")[0]["evidence"]["tasks"]) == 3


def test_platform_moves(d):
    move = {"agent": "engineer", "why": "limit", "ran_as": {"adapter": "claude"}, "ended": NOW - DAY}
    done(d, attempts=[move] * 4 + [move | {"ended": NOW - 15 * DAY}])
    assert found(d, "platform_moves") == []
    done(d, attempts=[move])
    assert [p["subject"] for p in found(d, "platform_moves")] == ["claude"]


def test_unused_worker(d):
    assert found(d, "unused_worker") == []   # first seen now
    assert found(d, "unused_worker", NOW + 30 * DAY - 1) == []
    subjects = {p["subject"] for p in found(d, "unused_worker", NOW + 30 * DAY)}
    assert "engineer" in subjects and not subjects & {"project-manager", "operator", "local-coder"}


def test_used_worker_counts_from_its_last_task(d):
    t = done(d)
    d.x("UPDATE tasks SET created=? WHERE id=?", (NOW - 30 * DAY, t["id"]))
    assert [p["subject"] for p in found(d, "unused_worker")] == ["engineer"]


def test_owner_waits(d):
    def waited(hours):
        t = done(d)
        for ts, to in ((NOW - DAY - hours * 3600, "needs_ok"), (NOW - DAY, "queued")):
            d.x("INSERT INTO events (ts, kind, task, text, event, ref) VALUES (?, 'task', ?, '', 'task.status', ?)",
                (ts, t["id"], f'{{"to": "{to}"}}'))

    waited(8)
    waited(8)
    waited(7.9)
    assert found(d, "owner_waits") == []
    waited(8)
    assert len(found(d, "owner_waits")[0]["evidence"]["tasks"]) == 3


def test_no_duplicates_and_quiet_after_dismissal(d):
    first = proposals.add_manual(d, "Write shorter briefs", now=NOW)
    assert first and proposals.add_manual(d, " write  shorter briefs ", now=NOW) is None
    proposals.dismiss(d, first, NOW)
    assert proposals.add_manual(d, "Write shorter briefs", now=NOW + 30 * DAY - 1) is None
    assert proposals.add_manual(d, "Write shorter briefs", now=NOW + 30 * DAY)
    for _ in range(3):
        done(d, status="failed", end_why="time")
    found(d, "budget_stops")
    assert len(found(d, "budget_stops")) == 1


def test_accept_changes_only_the_backlog_then_compares(d):
    done(d, first_check="failed")
    new = proposals.add_manual(d, "Do better", now=NOW)

    def state():
        return {t: d.q(f"SELECT * FROM {t}") for t in ("agents", "tasks", "events", "meta", "goals", "milestones")}

    before = state()
    proposals.accept(d, new, NOW)
    assert state() == before and [b["text"] for b in d.backlog()] == ["Do better"]
    for again in (proposals.accept, proposals.dismiss):
        with pytest.raises(ValueError):
            again(d, new)
    assert len(d.backlog()) == 1
    for _ in range(9):
        done(d, NOW + DAY)
    p = proposals.listing(d, NOW + 2 * DAY)[0]
    assert p["since"] == 9 and p["after"] is None and p["baseline"]["rework"]["n"] == 1
    done(d, NOW + DAY)
    p = proposals.listing(d, NOW + 2 * DAY)[0]
    assert p["after"]["first_pass"] == {"n": 10, "N": 10, "pct": 100.0}


def test_only_the_web_sign_in_decides(d):
    new = proposals.add_manual(d, "x")
    web = TestClient(app)
    for act in ("accept", "dismiss"):
        for token in ("sidus-agent-token", d.get_meta("x") or "other"):
            r = web.post(f"/api/pm/proposals/{new}/{act}", headers={"Authorization": f"Bearer {token}", "X-Sidus": "1"})
            assert r.status_code in (401, 403)
    assert proposals.listing(d)[0]["status"] == "open" and d.backlog() == []
    pm = Server("manager", d, manager="pm", pm_chat=True)
    names = {t["name"] for t in pm.tools()}
    assert "propose_improvement" in names and not {n for n in names if "accept" in n or "dismiss" in n}
    other = Server("manager", d, manager="another")
    assert "propose_improvement" not in {t["name"] for t in other.tools()}
    pm.call("propose_improvement", {"text": "from the manager"})
    assert proposals.listing(d)[0]["by"] == "project manager"


def test_signed_in_owner_accepts(d, client):
    new = proposals.add_manual(d, "x")
    assert client.post(f"/api/pm/proposals/{new}/accept").status_code == 200
    assert client.get("/api/pm/proposals").json()["proposals"][0]["status"] == "accepted"


def test_accepted_stays_quiet_until_the_after_pieces(d):
    for _ in range(5):
        done(d, first_check="failed")
    proposals.accept(d, found(d, "high_rework")[0]["id"], NOW)
    assert len(found(d, "high_rework", NOW + DAY)) == 1   # only the accepted one
    for _ in range(9):
        done(d, NOW + DAY, first_check="failed")
    done(d, NOW + DAY, agent="principal-engineer")   # another worker's piece doesn't count
    assert len(found(d, "high_rework", NOW + 2 * DAY)) == 1
    done(d, NOW + DAY, first_check="failed")
    assert [p["status"] for p in found(d, "high_rework", NOW + 2 * DAY)] == ["open", "accepted"]


def test_accepted_quiet_is_capped(d):
    proposals.accept(d, proposals.add_manual(d, "x", now=NOW), NOW)
    assert proposals.add_manual(d, "x", now=NOW + 60 * DAY - 1) is None
    assert proposals.add_manual(d, "x", now=NOW + 60 * DAY)
