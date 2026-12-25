"""Every item that waits on the owner reaches Telegram once, also across restarts, and a reply to it changes nothing."""
import pytest

from conftest import WORKSPACE
from sidus.agents import api as agents
from sidus.notify import db as ndb
from sidus.pm import db as pmdb
from sidus.pm import hires, policy, threads
from sidus.pm import runner as pmrunner
from test_telegram import FakeBot, Notifier, make, pair

KEY = "sk-abcdefghijklmnopqrstuvwxyz123456"


def merge(d):
    t = d.create_task("Change", KEY, "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="done", collected=1, finished=1, reported=1, branch="sidus/x", merge="proposed",
               merge_note=f"Why. {KEY}")


def approval(d):
    t = d.create_task("Big", "x", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="needs_ok")


def blocked(d):
    t = d.create_task("Stuck", "x", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="needs_you", session=f"task-{t['id']}", result=f"Need the password={KEY}")


def hire(d):
    t = d.create_task("Docs", "x", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="done", collected=1, finished=1, reported=1)
    h = hires.request(d, d.task(t["id"]), "Technical writer", f"Docs pile up. {KEY}", "Weekly.", "plan")
    hires.review(d, h["id"], "forward", "Worth it.")


def question(d):
    tid = threads._open(d, "engineer", "Which?", None)
    threads._add(d, tid, "engineer", threads.OWNER, "question", f"Which one? {KEY}", state="pending")


def start(tmp_path, bot):
    """Sidus as it is after a (re)start: everything read again from disk."""
    n = Notifier(tmp_path / "data", relay="", feeds="")
    n.telegram._http = bot
    d = pmdb.DB(tmp_path / "pm.db")
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", waiting=n.sync_waiting, list_sessions=list)
    return n, d, r


def run(n, r):
    for _ in range(2):
        r._automate(pmrunner.waiting.tick)
        n.telegram.send_pending(gap=0)


def texts(bot):
    return [p["text"] for m, p in bot.calls if m == "sendMessage"]


@pytest.mark.parametrize("make_item, title", [
    (merge, "A merge needs your OK"), (approval, "needs your OK"), (blocked, "A task is waiting on you"),
    (hire, "Hire request: Technical writer"), (question, "has a question")])
def test_sent_once_and_a_reply_does_nothing(tmp_path, make_item, title):
    n, t, bot = make(tmp_path / "data")
    pair(n, t, bot)
    n, d, r = start(tmp_path, bot)
    make_item(d)
    run(n, r)
    n, d, r = start(tmp_path, bot)
    run(n, r)
    sent, = texts(bot)
    assert title in sent and f"{policy.base_url()}/#/tasks" in sent and KEY not in sent

    before = d.tasks(), d.q("SELECT * FROM hire_requests"), d.q("SELECT * FROM thread_messages")
    note, = n.q(ndb.recent)
    assert note["target"] is None
    for word in ("merge", "approve", "deploy"):
        assert n.answer(note["id"], word) == "This notification doesn't take a reply."
        bot.message(word, reply_to=n.q(lambda c: c.execute("SELECT message_id FROM tg_sent").fetchone()[0]))
        n.telegram.poll_once(wait=0)
    r._automate(pmrunner.waiting.tick)
    assert (d.tasks(), d.q("SELECT * FROM hire_requests"), d.q("SELECT * FROM thread_messages")) == before
    assert not d.get_meta("deploy_pending")


def test_waiting_before_pairing_is_sent_and_resolved_items_are_not(tmp_path):
    bot = FakeBot()
    n, d, r = start(tmp_path, bot)
    approval(d)
    blocked(d)
    run(n, r)
    d.set_task(1, status="queued")   # decided before the bot is paired
    run(n, r)
    pair(n, n.telegram, bot)
    run(n, r)
    sent, = texts(bot)
    assert "A task is waiting on you" in sent


def test_a_waiting_task_tab_is_not_announced_twice(tmp_path):
    n, d, r = start(tmp_path, FakeBot())
    blocked(d)
    r._automate(pmrunner.waiting.tick)
    tab = lambda status: [{"name": "task-1", "claude": {"status": status}}]  # noqa: E731
    n.sessions_tick(tab("idle"), now=0)
    n.sessions_tick(tab("busy"), now=10)
    n.sessions_tick(tab("idle"), now=100)
    assert not n.sessions_tick(tab("idle"), now=200)


def test_a_merge_the_automatic_merge_holds_is_announced_once(tmp_path):
    bot = FakeBot()
    n, d, r = start(tmp_path, bot)
    pair(n, n.telegram, bot)
    r.automate = True
    policy.set_settings(d, {"auto_merge": True, "test_cmd": "true"})
    merge(d)
    run(n, r)
    assert not texts(bot)            # not the owner's turn yet
    d.set_meta("merge_held", {"1": {}})
    run(n, r)
    d.set_meta("merge_held", None)   # any other merge clears this
    run(n, r)
    d.set_meta("merge_held", {"1": {}})
    run(n, r)
    assert len(texts(bot)) == 1


def test_a_blocked_scheduled_task_is_announced_once(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "DB_PATH", tmp_path / "agents.db")
    monkeypatch.setattr(agents, "_con", None)
    n, d, r = start(tmp_path, FakeBot())
    agents.con()
    n.agents_tick()                  # first run only notes where history ends
    t = d.create_task("Nightly", "x", "engineer", str(WORKSPACE))
    d.set_task(t["id"], status="needs_you", mode="agent", scheduled="nightly", session="task-1", result="Which one?")
    agents.adb.add_event(agents.con(), "nightly", "Which one?", "attention", reply=True)
    r._automate(pmrunner.waiting.tick)
    n.agents_tick()
    tab = lambda status: [{"name": "task-1", "claude": {"status": status}}]  # noqa: E731
    n.sessions_tick(tab("idle"), now=0)
    n.sessions_tick(tab("busy"), now=10)
    n.sessions_tick(tab("idle"), now=100)
    assert not n.sessions_tick(tab("idle"), now=200)
    note, = n.q(ndb.recent)
    assert note["target"]["kind"] == "agent"
