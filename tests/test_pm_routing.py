import time
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus.pm import adapters, api as pmapi, db as pmdb, routing
from sidus.pm.mcp import Server
from test_pm_mcp import HARD, TASK, call, value
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import repo  # noqa: F401

W = str(WORKSPACE)


def win(pct, minutes=10080, resets=3600, name="Claude weekly", only=""):
    return {"name": name, "minutes": minutes, "pct": pct, "as_of": time.time(), "resets": time.time() + resets if resets else None, "only": only}


@pytest.fixture
def team(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    for a in ("local-coder", "tester", "builder"):
        d.update_agent(a, {"enabled": True})
    return d, Server("manager", d)


def give(pm, **kw):
    r = call(pm, "delegate", **{**TASK, "folder": W, **kw})
    return value(r) if not r["isError"] else r["content"][0]["text"]


def test_cheapest_worker_that_fits(team):
    d, pm = team
    assert give(pm)["worker"] == "engineer" and give(pm)["worker"] == "refactorer"      # same cost: the less busy one
    assert give(pm, difficulty="easy")["worker"] == "local-coder"
    assert give(pm, **HARD)["worker"] == "principal-engineer"
    assert give(pm, role="reviewer")["worker"] == "reviewer" and give(pm, platform="codex")["worker"] == "refactorer"
    assert give(pm, platform="openrouter")["worker"] == "builder"                       # private unless said otherwise
    assert give(pm, platform="openrouter", private=False, difficulty="easy")["worker"] == "tester"
    assert "No worker" in give(pm, role="astronaut")
    assert give(pm, homelab=True, worker="engineer")["worker"] == "engineer"
    assert "homelab access" in give(pm, homelab=True, worker="refactorer")


def test_opus_and_free_models_need_a_reason(team):
    d, pm = team
    assert "only for hard" in give(pm, worker="principal-engineer") and "needs risk" in give(pm, difficulty="hard")
    assert "free model" in give(pm, worker="tester") and give(pm, worker="tester", private=False)["worker"] == "tester"
    assert "Say why" in give(pm, why=" ")
    t = give(pm, **HARD)
    assert "Hard: unclear design" in d.events()[0]["text"] and "Sirius" in t["why"]


def test_usage_steers_the_choice(team):
    d, pm = team
    d.set_meta("plans", {"claude": [win(78)], "codex": [win(1, 43200, name="ChatGPT 30-day")]})
    t = give(pm)
    assert t["worker"] == "refactorer" and "Claude Code plan is running low" in t["why"]
    d.set_meta("plans", {"claude": [win(97)], "codex": [win(99)]})
    assert give(pm)["worker"] == "builder"                                              # both plans full: pay
    w = {x["id"]: x for x in value(call(pm, "workers"))["workers"]}
    assert "Claude weekly limit is at 97%" in w["engineer"]["unavailable"] and w["builder"]["unavailable"] is None


def test_windows(team):
    d, _ = team
    e, s = d.agent("engineer"), d.agent("principal-engineer")
    assert routing.capped(e, {"claude": [win(99, resets=-5)]}) is None                  # it has reset since
    old = {**win(99), "as_of": time.time() - 7200}
    assert routing.capped(e, {"claude": [old]})                                         # can't have dropped before its reset
    assert routing.capped(e, {"claude": [{**old, "resets": None}]}) is None
    opus = {"claude": [win(99, only="opus")]}
    assert routing.capped(s, opus) and not routing.capped(e, opus)


def test_approval_uses_the_right_plan(team):
    d, _ = team
    c = d.update_agent("refactorer", {"auto": "under", "auto_limit": 60})
    assert pmdb.needs_approval(c, 5.0) and not pmdb.needs_approval(c, 99.0, {"codex": [win(10, 43200)]})
    assert pmdb.needs_approval(c, 5.0, {"codex": [win(70, 43200)]})
    e = d.agent("engineer")
    assert not pmdb.needs_approval(e, 20.0, {"claude": [win(78)]}) and pmdb.needs_approval(e, 20.0, {"claude": [win(92)]})


def test_plan_readings(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    r = (now + timedelta(hours=2)).isoformat()
    store = {"last_usage": {"fetched_at": now.isoformat(), "limits": [
        {"key": "five_hour", "utilization": 68.0, "resets_at": r}, {"key": "seven_day", "utilization": 78.0, "resets_at": r},
        {"key": "seven_day_opus", "utilization": 9.0, "resets_at": r}, {"key": "seven_day_oauth_apps", "utilization": 99.0, "resets_at": r}]},
        "last_codex_usage": {"as_of": time.time(), "windows": [{"used_percent": 1.0, "window_minutes": 43200, "resets_at": time.time() + 9}]}}
    monkeypatch.setattr(pmapi, "kv_get", lambda k, *a: store.get(k))
    p = pmapi.plans()
    assert [(w["name"], w["pct"], w["only"]) for w in p["claude"]] == [("Claude 5-hour", 68.0, ""), ("Claude weekly", 78.0, ""), ("Claude weekly Opus", 9.0, "opus")]
    assert p["codex"][0]["name"] == "ChatGPT 30-day" and pmapi.usage() == {"claude_7d_pct": 78.0, "chatgpt_30d_pct": 1.0}
    store.clear()
    assert pmapi.plans() == {"claude": [], "codex": []}


# ---------- fallback ----------

@pytest.fixture
def run(env, monkeypatch):
    d, r, fake, pct, notes = env
    for a in ("local-coder", "tester", "builder", "refactorer", "reviewer"):
        d.update_agent(a, {"enabled": True, "auto": "auto"})
    for p in adapters.adapters().values():
        monkeypatch.setattr(type(p), "check", lambda self, a: None)
    monkeypatch.setenv("SIDUS_OPENROUTER_KEY", "k")
    screens = {}
    r.capture = lambda name, lines=60: screens.get(name, "")
    return d, r, fake, notes, screens, monkeypatch


def fail_check(monkeypatch, adapter, why):
    def check(self, a):
        raise ValueError(why)
    monkeypatch.setattr(type(adapters.get(adapter)), "check", check)


def test_worker_that_is_down_is_replaced(run):
    d, r, fake, notes, screens, mp = run
    fail_check(mp, "local", "ZOMBIE didn't answer.")
    t = d.create_task("T", "t", "local-coder", W)
    r.tick(), r.tick()
    t = d.task(t["id"])
    assert (t["agent"], t["status"]) == ("builder", "running")        # not Deneb: free, and not marked as not private
    assert t["attempts"] == [{"agent": "local-coder", "why": "ZOMBIE didn't answer."}]
    assert any(e["kind"] == "routing" and "moved from Rigel to Altair: ZOMBIE" in e["text"] for e in d.events())
    u = d.create_task("U", "u", "local-coder", W, private=False)
    r.tick(), r.tick()
    assert d.task(u["id"])["agent"] == "tester"
    Server("worker", d, t["id"]).t_finish("Done.")
    fake.live["pm"] = {"name": "pm", "claude": {"status": "idle"}}
    r.tick()
    assert "(Builder)). Rigel couldn't do it: ZOMBIE didn't answer. Summary: Done." in fake.sent[0][1]


def test_takeover_keeps_that_workers_approval(run):
    d, r, fake, notes, screens, mp = run
    d.update_agent("refactorer", {"auto": "ask"})
    mp.setattr(r, "plans", lambda: {"claude": [win(97)]})
    t = d.create_task("T", "t", "engineer", W)
    r.tick()
    t = d.task(t["id"])
    assert (t["agent"], t["status"]) == ("refactorer", "needs_ok") and "Castor needs your OK" in notes and not fake.started


def test_hard_work_waits_for_the_reset(run):
    d, r, fake, notes, screens, mp = run
    full = [win(97)]
    mp.setattr(r, "plans", lambda: {"claude": full})
    t = d.create_task("T", "t", "principal-engineer", W, difficulty="hard")
    d.set_task(t["id"], approved=1.0)
    r.tick(), r.tick()
    x = d.task(t["id"])
    assert x["status"] == "queued" and "limit is at 97%" in x["held"] and notes == ["A task is waiting for a limit"]
    full.clear()
    r.tick()
    assert d.task(t["id"])["status"] == "running" and d.task(t["id"])["held"] is None


def test_limit_in_the_middle_of_a_task(run, repo):
    d, r, fake, notes, screens, mp = run
    t = d.create_task("T", "t", "engineer", str(repo), kind="code")
    r.tick()
    t = d.task(t["id"])
    (Path(t["worktree"]) / "half.txt").write_text("half\n")
    name = f"task-{t['id']}"
    screens[name] = "⎿ You've hit your limit · resets 7pm"
    r.tick(now=t["started"] + 30)
    assert d.task(t["id"])["agent"] == "engineer"                    # still busy: maybe it's only text on the screen
    fake.live[name]["claude"]["status"] = "idle"
    used = iter([{"tokens": 900, "cost_usd": None}])
    mp.setattr(r, "_used", lambda t: next(used, None))
    r.tick(now=t["started"] + 35)
    assert name in fake.killed
    x = d.task(t["id"])
    assert x["agent"] == "refactorer" and x["attempts"][0]["tokens"] == 900 and "You've hit your limit" in x["attempts"][0]["why"]
    r.tick()
    cwd, kw = fake.started[-1]
    assert cwd == t["worktree"] and (Path(cwd) / "half.txt").exists() and "Another worker started this" in kw["prompt"]
    assert "Claude Code: You've hit" in routing.unavailable(d, d.agent("reviewer"))[0]      # the others on that plan too
    assert routing.unavailable(d, d.agent("reviewer"), time.time() + 3600) is None


def test_nobody_left(run):
    d, r, fake, notes, screens, mp = run
    d.update_agent("engineer", {"fallback": []})
    t = d.create_task("T", "t", "engineer", W)
    r.tick()
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    screens[f"task-{t['id']}"] = "Login expired · Please run /login"
    r.tick(now=d.task(t["id"])["started"] + 30)
    assert d.task(t["id"])["status"] == "needs_you" and "Please run /login" in d.task(t["id"])["result"]


def test_budget_covers_all_workers(run):
    d, r, fake, notes, screens, mp = run
    t = d.create_task("T", "t", "engineer", W, minutes=10)
    d.set_task(t["id"], attempts=[{"agent": "reviewer", "why": "x", "started": 1, "ended": 541}])
    r.tick()
    r.tick(now=d.task(t["id"])["started"] + 61)
    assert "after 10 minutes" in d.task(t["id"])["result"]


LOG = 'timestamp=2026 level=ERROR message="stream error" small=false error.error="AI_APICallError: {}"\n'


def test_opencode_trouble():
    a = adapters.get("openrouter")
    limit = LOG.format("Rate limit exceeded: free-models-per-day")
    assert a.trouble("> build\n" + limit * 3, "busy") is None
    assert a.trouble("> build\n" + limit * 4, "busy") == "OpenRouter: Rate limit exceeded: free-models-per-day"
    assert a.trouble(limit * 4 + "Working again\n", "busy") is None
    assert "Insufficient credits" in a.trouble(LOG.format("Insufficient credits") + "Error: Insufficient credits", "exited")
    assert a.trouble("All done", "exited") is None
    assert adapters.get("codex").trouble("■ You’ve hit your usage limit. Try again at 5pm", "idle").startswith("Codex: You’ve hit")


# ---------- reviews ----------

def coded(d, r, fake, repo, **kw):
    t = d.create_task("Add x", "Add x.", "engineer", str(repo), kind="code", criteria=["x exists"], review=True, **kw)
    r.tick()
    (Path(d.task(t["id"])["worktree"]) / "x.txt").write_text("x\n")
    Server("worker", d, t["id"]).t_finish("Added x.")
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    fake.live["pm"] = {"name": "pm", "claude": {"status": "idle"}}
    r.tick()
    return d.task(t["id"])


def test_review_before_the_report(run, repo):
    d, r, fake, notes, screens, mp = run
    t = coded(d, r, fake, repo)
    rev, test = d.reviews(t["id"])
    assert (rev["agent"], test["agent"]) == ("reviewer", "builder")         # Deneb is free and this isn't marked not private
    assert t["collected"] and not t["reviewed"] and not fake.sent
    later = d.create_task("Next", "n", "refactorer", str(repo), kind="code", after=[t["id"]])
    r.tick()
    assert d.task(later["id"])["status"] == "waiting"
    cwd, kw = next(s for s in fake.started if s[1]["name"] == f"task-{rev['id']}")
    assert (Path(cwd) / "x.txt").exists() and f"git diff {t['base']} HEAD" in kw["prompt"] and "Give your verdict" in kw["prompt"]
    with pytest.raises(ValueError, match="review isn't finished"):
        r.merge(t["id"])
    pm = Server("manager", d)
    assert call(pm, "propose_merge", id=t["id"], why="ok")["isError"] and value(call(pm, "collect", id=t["id"]))["ended"] is False
    w = Server("worker", d, rev["id"])
    assert "verdict" in w.tools()[0]["inputSchema"]["required"] and "verdict" not in Server("worker", d, t["id"]).tools()[0]["inputSchema"]["required"]
    assert call(w, "finish", summary="ok")["isError"]
    assert not call(w, "finish", summary="Looks right.", verdict="approve")["isError"]
    Server("worker", d, test["id"]).t_finish("x is empty.", verdict="changes")
    for x in (rev, test):
        fake.live[f"task-{x['id']}"]["claude"]["status"] = "idle"
    r.tick(), r.tick()
    assert len(fake.sent) == 1                                              # one report, not three
    assert "Vega (review, #" in fake.sent[0][1] and "approves. Altair (test, #" in fake.sent[0][1] and "wants changes: x is empty." in fake.sent[0][1]
    got = value(call(pm, "collect", id=t["id"]))
    assert got["ended"] and [x["verdict"] for x in got["review"]] == ["approve", "changes"]
    assert r.merge(t["id"])["merge"] == "merged"


def test_author_never_reviews_itself(run, repo):
    d, r, fake, notes, screens, mp = run
    t = d.create_task("T", "t", "reviewer", str(repo), kind="code")
    assert [(k, a["id"]) for k, a in routing.reviewers(d, {**t, "attempts": [{"agent": "builder", "why": "x"}]}, time.time())] == \
        [("review", "refactorer"), ("test", "refactorer")]


def test_review_that_nobody_can_do_does_not_block(run, repo):
    d, r, fake, notes, screens, mp = run
    for a in ("reviewer", "tester"):
        d.update_agent(a, {"enabled": False})
    t = coded(d, r, fake, repo)
    assert t["reviewed"] and not d.reviews(t["id"]) and any("wasn't reviewed" in e["text"] for e in d.events())


def test_owner_switches_review_on_afterwards(run, repo, client):
    d, r, fake, notes, screens, mp = run
    t = d.create_task("T", "t", "engineer", str(repo), kind="code")
    r.tick()
    (Path(d.task(t["id"])["worktree"]) / "x.txt").write_text("x\n")
    Server("worker", d, t["id"]).t_finish("ok")
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick()
    mp.setattr(pmapi, "_db", d), mp.setattr(pmapi, "_runner", r)
    assert client.post(f"/api/pm/tasks/{t['id']}/review", json={"on": True}).json()["review"] == 1
    r.tick()
    assert len(d.reviews(t["id"])) == 2
    r.stop_all()
    r.tick()
    assert d.task(t["id"])["reviewed"]                                      # cancelled reviews don't hold it up
    assert client.post(f"/api/pm/tasks/{t['id']}/review", json={"on": True}).status_code == 400


def test_fallback_setting(client, tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    assert client.patch("/api/pm/agents/engineer", json={"fallback": ["builder", "builder", "refactorer"]}).json()["fallback"] == ["builder", "refactorer"]
    assert client.patch("/api/pm/agents/engineer", json={"fallback": ["../x"]}).status_code == 400


def test_old_teams_get_fallbacks(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.x("ALTER TABLE agents DROP COLUMN fallback")
    d = pmdb.DB(tmp_path / "pm.db")
    assert d.agent("local-coder")["fallback"] == ["tester", "builder", "engineer"] and d.agent("principal-engineer")["fallback"] == []
