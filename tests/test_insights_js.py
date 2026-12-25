"""The Insights page with no, little and much data (insights.js, run with node)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sidus.pm import db as pmdb, metrics

JS = Path(__file__).resolve().parents[1] / "sidus" / "static" / "insights.js"
HARNESS = """
const el = {}, routes = [];
global.document = { getElementById: () => el, hidden: false };
global.setInterval = () => 0;
global.window = { sidus: { topbar: () => "", setMain() {}, api: async () => JSON.parse(process.argv[2]),
  fmt: { tokens: String, pct: (n) => Math.round(n) + "%" }, esc: (s) => String(s).replace(/</g, "&lt;"),
  registerRoute: (re, fn) => routes.push(fn) } };
require(process.argv[1]);
routes[0]();
setTimeout(() => console.log(el.innerHTML), 20);
"""


def page(data):
    return subprocess.run(["node", "-e", HARNESS, str(JS), json.dumps(data)], capture_output=True, text=True,
                          check=True, timeout=30).stdout


def data(n, pct, estimated=0):
    rate = {"n": n, "N": n, "pct": pct}
    per = {"n": n, "N": n, "per_piece": 5.0 if n else None}
    g = {"first_pass": rate, "rework": rate, "estimated": estimated, "failures": {"time": 1} if n else {}, "tokens": per,
         "minutes": per, "waiting_on_owner": {"n": 0, "N": n, "minutes": 0}}
    rows = [g] if n else []
    return {"overall": g, "workers": [{"id": "a", "nick": "<img>", **x} for x in rows],
            "models": [{"adapter": "claude", "model": "<b>", **x} for x in rows],
            "difficulties": [{"difficulty": "normal", **x} for x in rows], "platform_failures": []}


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_empty_small_and_full(tmp_path):
    assert "No finished work yet." in page(metrics.summary(pmdb.DB(tmp_path / "pm.db")))
    small = page(data(3, None, 2))
    assert "3/3" in small and "%" not in small and "Estimated: 2/3" in small and "Ran out of time: 1" in small
    assert "<img>" not in small and "<b>" not in small and "&lt;img>" in small
    full = page(data(12, 100.0))
    assert "(100%)" in full and "Estimated" not in full


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_proposals():
    g = data(12, 100.0)["overall"]
    row = {"id": 1, "text": "<i>x", "status": "open"}
    done = {"id": 2, "text": "y", "status": "accepted", "backlog": 7, "baseline": g, "needed": 10}
    out = page(data(0, None) | {"proposals": [row, done | {"after": None, "since": 4}, done | {"after": g}]})
    assert "&lt;i>x" in out and 'data-act="accept"' in out and 'data-act="dismiss"' in out
    assert "(4/10)" in out and "Before" in out and "After" in out


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_forecast():
    w = {"name": "<b>w", "pct": None, "resets": None, "expected": None, "cap_at": None, "past": [], "off": None}
    full = w | {"pct": 60, "resets": 2e9, "expected": 90, "past": [{"resets": 1e9, "expected": 80, "actual": 70}], "off": 10}
    out = page(data(0, None) | {"cap": 95, "windows": [w, full], "queue": [{"difficulty": "hard", "open": 2, "tokens": None, "minutes": 8}]})
    assert "Forecast" in out and "unknown" in out and "Not before reset" in out and "10 points" in out and "8 min" in out
    assert "<b>" not in out
