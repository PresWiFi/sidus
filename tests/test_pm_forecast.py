"""Plan usage forecast (forecast.py) from synthetic samples."""
from types import SimpleNamespace

import pytest

from sidus.pm import db as pmdb, forecast, metrics

H = 3600
NOW = 1_000_000.0
RESETS = NOW + 48 * H


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


def sample(d, hours_ago, pct, resets=RESETS, name="Claude weekly", seen=None):
    """`seen`: hours ago it was last read unchanged."""
    d.x('INSERT INTO plan_samples (platform, "window", resets, pct, at, seen) VALUES (?, ?, ?, ?, ?, ?)',
        ("claude", name, resets, pct, NOW - hours_ago * H, NOW - (hours_ago if seen is None else seen) * H))


def reading(d, pct=60, resets=RESETS, as_of=NOW):
    d.set_meta("plans", {"claude": [{"name": "Claude weekly", "minutes": 10080, "pct": pct, "resets": resets, "as_of": as_of}]})


def one(d):
    return forecast.windows(d, NOW)[0]


def test_expected_and_cap(d):
    sample(d, 40, 5, seen=12)  # before the 24 h: what held when they began
    sample(d, 12, 40)
    reading(d, 41)            # 36 points in 24 h: 1.5 an hour
    assert one(d)["expected"] == 100 and one(d)["cap_at"] == NOW + 36 * H
    d.x("DELETE FROM plan_samples")
    sample(d, 30, 36, seen=10)
    reading(d, 60)            # 1 an hour
    assert one(d)["expected"] == 100 and one(d)["cap_at"] == NOW + 35 * H
    reading(d, 36)            # idle
    assert one(d)["expected"] == 36 and one(d)["cap_at"] is None
    reading(d, 40.8)          # 0.2 an hour
    assert one(d)["expected"] == 50.4 and one(d)["cap_at"] is None


@pytest.mark.parametrize("change", [
    {"resets": None}, {"resets": NOW - 1}, {"as_of": NOW - 3 * H},   # missing, ended, stale
    {"resets": RESETS + 168 * H},                                    # just reset: the samples are the last window's
])
def test_unknown(d, change):
    sample(d, 30, 50)
    reading(d, **change)
    assert one(d)["expected"] is None and one(d)["cap_at"] is None


def test_unknown_without_data(d):
    assert forecast.windows(d, NOW) == []
    reading(d)
    assert one(d)["expected"] is None and one(d)["off"] is None
    sample(d, 0.5, 58)        # too little of the window seen
    assert one(d)["expected"] is None


def test_gap_in_readings(d):
    sample(d, 72, 40, NOW + 72 * H)   # not read since: the 20 points took 72 h, not the last 24
    reading(d, 60, NOW + 72 * H)
    assert one(d)["expected"] == 80 and one(d)["cap_at"] is None


@pytest.mark.parametrize("hours, pct", [(1, 1), (23, 10)])
def test_weekly_window_needs_a_day(d, hours, pct):
    sent = []
    r = SimpleNamespace(d=d, notify=lambda title, body: sent.append(title))
    sample(d, hours, 0)
    reading(d, pct)
    forecast.notice(r, NOW)
    assert one(d)["expected"] is None and sent == [] and d.get_meta("forecast_told") is None


def test_readings_are_recorded(d):
    w = {"name": "Claude weekly", "pct": 40, "resets": RESETS, "as_of": 1000}
    d.sample_plans({"claude": [w]}, 1000)
    d.sample_plans({"claude": [dict(w, as_of=5000)]}, 5000)
    d.sample_plans({"claude": [dict(w, as_of=5000)]}, 9000)     # an old reading again
    assert d.q("SELECT at, seen FROM plan_samples") == [{"at": 1000, "seen": 5000}]


def test_earlier_forecasts(d):
    ended = NOW - 10 * H
    sample(d, 10 + 108, 10, ended)
    sample(d, 10 + 84, 34, ended)     # halfway: 34% and 24 points in 24 h, so 100% expected
    sample(d, 11, 70, ended)
    reading(d)
    assert one(d)["past"] == [{"resets": ended, "expected": 100, "actual": 70, "off": 30}] and one(d)["off"] == 30


def test_one_notice_per_window(d):
    sent = []
    r = SimpleNamespace(d=d, notify=lambda title, body: sent.append(title))
    sample(d, 30, 36, seen=24)
    reading(d, 38)
    forecast.notice(r, NOW)
    assert sent == []
    reading(d, 60)
    forecast.notice(r, NOW)
    reading(d, 61, RESETS + 5)        # the same window, its reset read a little differently
    forecast.notice(r, NOW)
    assert sent == ["Claude weekly may fill before it resets"]
    later = RESETS + 168 * H
    sample(d, 30, 10, later)
    reading(d, 40, later)
    forecast.notice(r, NOW)
    assert len(sent) == 2


def test_queue(d, monkeypatch):
    piece = lambda tokens, minutes: {"difficulties": "normal", "tokens": tokens, "minutes": minutes}
    monkeypatch.setattr(metrics, "collect", lambda *a: ([piece(100, 1), piece(200, 2), piece(900, 9)], {}, {}, {}))
    for level in ("normal", "normal", "hard"):
        t = d.create_task("A", "a", "engineer", "/tmp")
        d.x("UPDATE tasks SET difficulty=? WHERE id=?", (level, t["id"]))
    got = {q["difficulty"]: (q["open"], q["tokens"], q["minutes"]) for q in forecast.queue(d, NOW)}
    assert got == {"normal": (2, 400, 4), "hard": (1, None, None)}
