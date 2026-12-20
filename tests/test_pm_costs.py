import time

from conftest import WORKSPACE
from sidus.pm import api as pmapi, costs, db as pmdb
from test_pm_routing import run  # noqa: F401
from test_pm_runner import env  # noqa: F401

W = str(WORKSPACE)


def ran(adapter, model, tier):
    return {"adapter": adapter, "model": model, "tier": tier}


def filled(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    now = time.time()
    a = d.create_task("A", "a", "engineer", W, kind="code", review=True)["id"]
    d.set_task(a, status="done", started=now - 100, finished=now - 40, tokens=1000, ran_as=ran("claude", "sonnet", "plan"),
               attempts=[{"agent": "builder", "why": "no credit", "ran_as": ran("openrouter", "ds", "paid"), "started": now - 200,
                          "ended": now - 110, "tokens": 500, "cost_usd": 0.25}, {"agent": "tester", "why": "off"}])
    r = d.create_task("Review #1: A", "r", "reviewer", W, [a], review_of=a)["id"]
    d.set_task(r, status="done", started=now - 30, finished=now - 10, tokens=300, verdict="approve")
    old = d.create_task("Old", "o", "refactorer", W)["id"]
    d.set_task(old, status="done", started=now - 40 * 86400, finished=now - 40 * 86400 + 60)
    d.create_task("Not started", "n", "engineer", W)
    return d, now


def test_totals(tmp_path):
    d, now = filled(tmp_path)
    d.chat_seen("c1", now - 50)
    d.chat_seen("c2", now - 50)
    s = costs.summary(d, now - 86400, {"c1": 7000}.get)
    assert s["total"]["tokens"] == 8800 and s["total"]["cost_usd"] == 0.25 and s["total"]["unknown"] == 0 and s["total"]["tasks"] == 2
    assert s["tiers"]["plan"]["tokens"] == 8300 and s["tiers"]["paid"]["cost_usd"] == 0.25
    by = {w["id"]: w for w in s["workers"]}
    assert set(by) == {"builder", "project-manager", "engineer", "reviewer"}       # Deneb never started
    assert by["project-manager"]["chats"] == 1 and by["engineer"]["ran_as"] == ["Claude Code · sonnet"] and round(by["builder"]["seconds"]) == 90
    assert s["workers"][0]["id"] == "builder"                                      # money first
    [t] = s["tasks"]                                                               # its review counts with it
    assert (t["id"], t["tokens"], t["cost_usd"], t["reviews"], t["agents"]) == (1, 1800, 0.25, 1, ["builder", "engineer", "reviewer"])
    assert {(p["platform"], p["tier"]) for p in s["platforms"]} == {("Claude Code", "plan"), ("OpenRouter", "paid")}
    for group in ("workers", "platforms"):                                         # every view adds up to the same
        assert sum(x["tokens"] for x in s[group]) == 8800
    everything = costs.summary(d)
    assert everything["total"]["unknown"] == 1 and len(everything["tasks"]) == 2


def test_later_changes_to_a_worker_dont_rewrite_history(run):
    d, r, fake, notes, screens, mp = run
    t = d.create_task("T", "t", "engineer", W)
    r.tick()
    assert d.task(t["id"])["ran_as"] == ran("claude", "sonnet", "plan")
    d.update_agent("engineer", {"adapter": "openrouter", "model": "x", "tier": "paid"})
    assert costs.runs(d)[0]["adapter"] == "claude"
    assert costs.summary(d, so_far=lambda t: {"tokens": 42, "cost_usd": None})["total"]["tokens"] == 42     # while it runs
    d.delete_agent("builder")
    assert costs.summary(d)["workers"]


def test_usage_of_old_tasks_is_filled_in_once(run):
    d, r, fake, notes, screens, mp = run
    now = time.time()
    a, b = (d.create_task(x, "t", "engineer", W)["id"] for x in "AB")
    for i in (a, b):
        d.set_task(i, status="done", started=now - 9000, finished=now - 8000, collected=now - 8000, reported=1)
    asked = []
    mp.setattr(r, "_used", lambda t: asked.append(t["id"]) or ({"tokens": 5, "cost_usd": None} if t["id"] == a else None))
    r.tick(), r.tick()
    assert d.task(a)["tokens"] == 5 and sorted(asked) == [a, b]


def test_pages_data(client, tmp_path, monkeypatch):
    d, now = filled(tmp_path)
    monkeypatch.setattr(pmapi, "_db", d)
    c = client.get("/api/pm/costs?days=7").json()
    assert c["total"]["cost_usd"] == 0.25 and set(c["plans"]) == {"claude", "codex"} and c["agents"]["engineer"]["nick"] == "Procyon"
    t = client.get("/api/pm/tree").json()
    assert sorted(x["id"] for x in t["tasks"]) == [1, 2, 3, 4] and not t["more"] and t["platforms"]["codex"] == "Codex"
    assert all(k not in x for x in t["tasks"] for k in ("token", "brief")) and t["tasks"][-1]["attempts"] is not None
    assert [x["id"] for x in client.get("/api/pm/tree?before=2").json()["tasks"]] == [1, 2]      # a review comes with its task
    tasks, more = d.tree(limit=1)
    assert more and [x["id"] for x in tasks] == [4]
