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


def test_current_chat_database_migrates_without_losing_history(tmp_path, monkeypatch):
    """A database from the pre-neutral schema keeps its Claude chat, note and old-reader column."""
    path = tmp_path / "pm.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY AUTOINCREMENT, claude_id TEXT NOT NULL UNIQUE, "
                "started REAL NOT NULL, ended REAL, title TEXT, note TEXT)")
    con.execute("INSERT INTO chats VALUES (1, 'aaaa1111', 100, 200, 'Old title', '/old/note.md')")
    con.commit()
    con.close()

    note = tmp_path / "note.md"
    note.write_text("## Handoff\nKeep this context.\n")
    d = pmdb.DB(path)
    migrated = d.chat("aaaa1111")
    assert (migrated["platform"], migrated["conversation_id"], migrated["claude_id"]) == (
        "claude", "aaaa1111", "aaaa1111")
    assert (migrated["started"], migrated["ended"], migrated["title"], migrated["note"]) == (
        100, 200, "Old title", "/old/note.md")
    assert d.chats()[0]["conversation_id"] == "aaaa1111"

    from sidus.pm import api
    monkeypatch.setattr(api, "db", lambda: d)
    monkeypatch.setattr(api.pmrunner, "read_note", lambda _: note.read_text())
    assert api.past_chat("aaaa1111")["note"].startswith("## Handoff")

    # The platform is part of identity, even when two platforms reuse an ID.
    d.chat_seen("aaaa1111", 300, platform="codex")
    rows = d.chats()
    assert {(c["platform"], c["conversation_id"]) for c in rows} == {
        ("claude", "aaaa1111"), ("codex", "aaaa1111")}
    assert api.past_chat("aaaa1111", "codex")["chat"]["platform"] == "codex"

    # Current code can reopen the migrated database; legacy Claude rows remain readable.
    reopened = pmdb.DB(path)
    assert reopened.chat("aaaa1111")["title"] == "Old title"
    # An older release can still insert by its old column names after the migration.
    reopened.x("INSERT OR IGNORE INTO chats (claude_id, started) VALUES (?, ?)", ("bbbb2222", 400))
    assert reopened.chat("bbbb2222")["platform"] == "claude"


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


OLD_CHATS = ("CREATE TABLE {} (id INTEGER PRIMARY KEY AUTOINCREMENT, claude_id TEXT NOT NULL UNIQUE, "
             "started REAL NOT NULL, ended REAL, title TEXT, note TEXT)")
OLD_ROWS = [(1, "aaaa1111", 100, 200, "First", "/note.md"), (2, "bbbb2222", 300, None, "Open", None)]


def old_chats(path, table="chats"):
    con = sqlite3.connect(path)
    con.execute(OLD_CHATS.format(table))
    con.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?)", OLD_ROWS)
    con.commit()
    con.close()


def kept(d):
    return [(c["id"], c["claude_id"], c["started"], c["ended"], c["title"], c["note"])
            for c in sorted(d.chats(), key=lambda c: c["id"])]


@pytest.mark.parametrize("at", ["CREATE TABLE chats (", "INSERT INTO chats", "DROP TABLE chats_legacy",
                                "CREATE TRIGGER"])
def test_interrupted_chat_migration_loses_nothing(tmp_path, monkeypatch, at):
    path = tmp_path / "pm.db"
    old_chats(path)

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith(at):
                raise KeyboardInterrupt
            return super().execute(sql, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(pmdb.sqlite3, "connect", lambda *a, **k: connect(*a, factory=Interrupted, **k))
        with pytest.raises(KeyboardInterrupt):
            pmdb.DB(path)
    d = pmdb.DB(path)
    assert kept(d) == OLD_ROWS
    assert d.open_chat()["claude_id"] == "bbbb2222"
    assert not d.q("SELECT 1 FROM sqlite_master WHERE name='chats_legacy'")


def test_stranded_chats_are_recovered(tmp_path):
    path = tmp_path / "pm.db"
    pmdb.DB(path).con.close()                  # the new, empty chats table
    old_chats(path, "chats_legacy")
    d = pmdb.DB(path)
    assert kept(d) == OLD_ROWS
    assert d.open_chat()["claude_id"] == "bbbb2222"
    assert not d.q("SELECT 1 FROM sqlite_master WHERE name='chats_legacy'")


@pytest.mark.parametrize("seen", ["bbbb2222", "cccc3333"])
def test_stranded_chats_merge_with_later_ones(tmp_path, seen):
    path = tmp_path / "pm.db"
    d = pmdb.DB(path)
    d.chat_seen(seen, 400)                     # used after the failed start: id 1 again
    d.con.close()
    old_chats(path, "chats_legacy")
    d = pmdb.DB(path)
    assert d.open_chat()["claude_id"] == seen
    rows = {c["claude_id"]: (c["started"], c["ended"], c["title"]) for c in d.chats()}
    assert rows["aaaa1111"] == (100, 200, "First")
    if seen == "bbbb2222":
        assert len(rows) == 2 and rows[seen] == (300, None, "Open")
    else:
        assert len(rows) == 3 and rows["bbbb2222"] == (300, 400, "Open")
