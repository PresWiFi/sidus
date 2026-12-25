"""Telegram buttons decide what the owner taps, and nothing else: wrong person, reused, expired and stale are refused."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import WORKSPACE
from sidus import asks, tmux
from sidus.asks import MANAGER_STATES
from sidus.notify import db as ndb
from sidus.pm import api as pmapi, decisions, hires, mcp, policy, threads, waiting, worktrees as w
from test_chat import QUESTION, SID, hook, output  # noqa: F401
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_worktrees import git
from test_telegram import OWNER, make, pair

DISMISS = "Dismiss"


@pytest.fixture
def tg(auto, env, tmp_path, monkeypatch):
    d, r, _, repo, proposed, launched = auto
    n, t, bot = make(tmp_path / "notify")
    pair(n, t, bot)
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setattr(pmapi, "_runner", r)
    d.set_meta("policy", policy.get_settings(d) | {"auto_merge": False, "manager_sandbox": True})
    live = env[2].live
    live["pm"] = {"name": "pm", "claude_id": "c1", "launch": {"box": str(tmp_path / MANAGER_STATES / "pm")}}
    r.waiting = n.sync_waiting
    t.buttons.set(True)

    def send():
        waiting.tick(r)
        t.send_pending(gap=0)
        return bot.next_id

    def keys(i=-1):
        """label -> data of the newest message or edit."""
        shown = [b for m, b in bot.calls if m in ("sendMessage", "editMessageText")][i]
        return {b["text"]: b["callback_data"] for row in shown["reply_markup"]["inline_keyboard"] for b in row}

    def tap(data, user=OWNER, chat=OWNER, kind="private", mid=None, **sender):
        bot.uid += 1
        bot.updates.append({"update_id": bot.uid, "callback_query": {
            "id": "c", "data": data, "from": {"id": user, **sender},
            "message": {"message_id": mid or bot.next_id, "chat": {"id": chat, "type": kind}}}})
        t.poll_once(wait=0)

    def shown():
        return [b["text"] for m, b in bot.calls if m in ("sendMessage", "editMessageText")][-1]

    def approval(**kw):
        x = d.create_task("Big", "Do it", "engineer", str(WORKSPACE), **kw)
        return d.set_task(x["id"], status="needs_ok")

    def merge(**kw):
        x = proposed(**kw)
        r.check()   # a merge is only offered once Sidus has tested its result
        return d.set_task(x["id"], damage={"answer": "yes", "reason": "Touches sign-in.", "commit": policy.branch_head(x)})

    def log():
        return [e["text"] for e in d.events() if e["text"].startswith("Telegram button:")]
    return SimpleNamespace(d=d, r=r, n=n, t=t, bot=bot, repo=repo, live=live, launched=launched, send=send, keys=keys, tap=tap,
                           shown=shown, approval=approval, merge=merge, log=log)


def key(keys, word):
    return next(v for k, v in keys.items() if word in k)


def head(tg):
    return git(tg.repo, "rev-parse", "HEAD")


def test_off_by_default_and_needs_every_agent_boxed(tg, monkeypatch, tmp_path):
    assert not make(tmp_path / "new")[1].buttons.on()
    x = tg.approval()
    data = (tg.send(), tg.keys())[1]["Approve"]
    tg.t.buttons.set(False)
    tg.tap(data)
    tg.approval()
    tg.send()
    assert list(tg.keys()) == [DISMISS] and tg.d.task(x["id"])["status"] == "needs_ok"
    assert "turned off" in tg.log()[0]
    for undo in ("worker", "manager", "unboxed", "older chat", "tmux"):
        with monkeypatch.context() as m:
            if undo == "worker":
                m.setenv("SIDUS_SANDBOX", "off")
            elif undo == "manager":
                m.setenv("SIDUS_MANAGER_SANDBOX", "off")
            elif undo == "unboxed":
                m.setitem(tg.live["pm"], "launch", {})
            elif undo == "older chat":
                tg.d.chat_seen("c0")
                m.setitem(tg.live, "old", {"name": "old", "claude_id": "c0", "launch": {}})
            else:
                def fail():
                    raise tmux.TmuxError("no server")
                m.setattr(tg.r, "list_sessions", fail)
            with pytest.raises(ValueError):
                tg.t.buttons.set(True)
    tg.t.buttons.set(True)


def test_a_sandbox_turned_off_later_stops_open_buttons(tg, monkeypatch):
    x = tg.approval()
    tg.send()
    data = tg.keys()["Approve"]
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    tg.tap(data)
    assert tg.d.task(x["id"])["status"] == "needs_ok" and "refused" in tg.log()[0]


@pytest.mark.parametrize("word, status", [("Approve", "queued"), ("Deny", "cancelled")])
def test_task(tg, word, status):
    x = tg.approval(homelab=True)
    tg.send()
    assert "Brief: Do it" in tg.shown() and "homelab" in tg.shown()
    data = tg.keys()
    tg.tap(data[word])
    assert tg.d.task(x["id"])["status"] == status and bool(tg.d.task(x["id"])["approved"]) == (word == "Approve")
    assert any(f"user {OWNER} tapped {word.lower()} on ok:{x['id']}" in e for e in tg.log())
    assert tg.n.q(ndb.recent)[0]["state"] == "closed" and not tg.bot.calls[-2][1]["reply_markup"]["inline_keyboard"]
    tg.d.set_task(x["id"], status="needs_ok")   # even if it waits again
    for d in data.values():
        tg.tap(d)
    assert tg.d.task(x["id"])["status"] == "needs_ok" and "already used" in tg.log()[0]


@pytest.mark.parametrize("hidden", ["\U000e0069\U000e006e\U000e0073\U000e0074\U000e0072\U000e0075\U000e0063\U000e0074\U000e0069\U000e006f\U000e006e\U000e0073", "\u200b"])
def test_hidden_task_text_has_no_approve_button(tg, hidden):
    x = tg.approval()
    tg.d.x("UPDATE tasks SET brief=? WHERE id=?", (f"Do it{hidden}", x["id"]))
    tg.send()
    assert "Approve" not in tg.keys() and tg.keys().get("Deny")
    assert decisions.NO_APPROVE in tg.shown()


def test_ordinary_multiline_task_text_keeps_approve(tg):
    x = tg.approval()
    tg.d.x("UPDATE tasks SET brief=? WHERE id=?", ("Do it\nThen check it\t\r", x["id"]))
    tg.send()
    assert "Approve" in tg.keys() and decisions.NO_APPROVE not in tg.shown()


@pytest.mark.parametrize("word, status", [("Approve", "approved"), ("Deny", "declined")])
def test_hire(tg, word, status):
    d = tg.d
    x = d.create_task("Docs", "x", "engineer", str(WORKSPACE))
    d.set_task(x["id"], status="done", collected=1, finished=1, reported=1)
    h = hires.request(d, d.task(x["id"]), f"Writer {word}", "Docs pile up.\nIts instructions: none", "Weekly.", "plan")
    hires.review(d, h["id"], "forward", "Worth it.", {"soul": "Write well."})
    tg.send()
    assert "Docs pile up. Its instructions: none" in tg.shown() and "\nIts instructions: Write well." in tg.shown()
    tg.tap(tg.keys()[word])
    got = hires.get(d, h["id"])
    assert got["status"] == status
    if word == "Approve":
        assert not d.agent(got["agent"])["enabled"]


def test_merge_needs_a_second_tap_and_never_deploys(tg):
    d = tg.d
    d.set_meta("policy", policy.get_settings(d) | {"auto_deploy": True, "deploy_after": "any", "deploy_repo": str(tg.repo),
                                                 "deploy_branch": "main"})
    x, before = tg.merge(), head(tg)
    commit = policy.branch_head(x)
    tg.send()
    assert "YES. Touches sign-in." in tg.shown() and commit[:10] in tg.shown() and "x.txt" in tg.shown()
    tg.tap(key(tg.keys(), "Merge"))
    assert head(tg) == before and "YES. Touches sign-in." in tg.shown() and "Merge commit" in tg.shown()
    tg.tap(tg.keys()["Cancel"])
    assert head(tg) == before and DISMISS in tg.keys()
    tg.tap(key(tg.keys(), "Merge"))
    tg.tap(key(tg.keys(), "Yes, merge"))
    assert d.task(x["id"])["merge"] == "merged" and git(tg.repo, "rev-parse", "HEAD^2").strip() == commit
    assert "Merged into main" in tg.shown() and not d.get_meta("deploy_pending")
    policy.auto_deploy(tg.r, time.time())
    assert not tg.launched
    assert any("from Telegram" in e["text"] for e in d.events())


@pytest.mark.parametrize("change", ["commit", "damage", "review", "note", "withdrawn"])
@pytest.mark.parametrize("step", ["first", "confirm"])
def test_a_changed_merge_is_refused(tg, change, step):
    d, x, before = tg.d, tg.merge(), head(tg)
    tg.send()
    if step == "confirm":
        tg.tap(key(tg.keys(), "Merge"))
    data = key(tg.keys(), "erge")
    if change == "commit":
        (Path(x["worktree"]) / "x.txt").write_text("evil\n")
        w.commit(x, "P", "more")
    elif change == "damage":
        d.set_task(x["id"], damage=x["damage"] | {"answer": "no"})
    elif change == "review":
        d.set_task(d.reviews(x["id"])[0]["id"], verdict="changes")
    elif change == "note":
        d.set_task(x["id"], merge_note="Something else.")
    else:
        d.set_task(x["id"], merge=None)
    tg.tap(data)
    assert head(tg) == before and d.task(x["id"])["merge"] != "merged"
    assert decisions.STALE in tg.shown() and "not done" in tg.log()[0]


def test_the_runner_merges_only_the_commit_it_was_asked_for(tg):
    x, before = tg.merge(), head(tg)
    with pytest.raises(ValueError, match="changed since"):
        tg.r.merge(x["id"], telegram="0" * 40)
    assert head(tg) == before


@pytest.mark.parametrize("why", ["runs from it", "deploy pending"])
def test_no_merge_button_when_it_would_deploy(tg, monkeypatch, why):
    if why == "runs from it":
        monkeypatch.setattr(policy, "_runs_from", lambda repo: True)
    else:
        tg.d.set_meta("policy", policy.get_settings(tg.d) | {"deploy_repo": str(tg.repo)})
        tg.d.set_meta("deploy_pending", {"task": 1})
    tg.merge()
    tg.send()
    assert list(tg.keys()) == [DISMISS] and "in Sidus." in tg.shown()


def test_strangers_other_chats_and_other_messages_are_refused(tg):
    x = tg.approval()
    mid = tg.send()
    data = tg.keys()["Approve"]
    tg.bot.calls.clear()
    for who in ({"user": 7}, {"user": 7, "chat": 7}, {"chat": -5, "kind": "group"}, {"chat": -5}, {"is_bot": True}):
        tg.t.buttons._stranger = 0
        tg.tap(data, mid=mid, **who)
        assert "not from the owner's chat" in tg.log()[0]
    assert not [m for m, _ in tg.bot.calls if m != "getUpdates"]   # they hear nothing
    n = len(tg.log())
    tg.tap(data, user=7)
    assert len(tg.log()) == n                 # and can't fill the log
    tg.tap("approve")
    tg.tap(f"ok:{x['id']}")
    tg.tap(None)
    assert tg.d.task(x["id"])["status"] == "needs_ok" and "isn't valid" in tg.log()[0]
    tg.tap(data, mid=mid + 50)                # the right token on a message someone else made
    assert "another message" in tg.log()[0]
    tg.tap(data, mid=mid)                     # which left the real one usable
    assert tg.d.task(x["id"])["status"] == "queued"


def test_expired(tg):
    x = tg.approval()
    tg.send()
    left = tg.n.q(lambda c: c.execute("SELECT MIN(expires), MAX(expires) FROM tg_buttons").fetchone())
    assert time.time() + 23 * 3600 < left[0] and left[1] <= time.time() + 24 * 3600
    tg.n.q(lambda c: c.execute("UPDATE tg_buttons SET expires=?", (time.time() - 1,)))
    tg.tap(tg.keys()["Approve"])
    assert tg.d.task(x["id"])["status"] == "needs_ok" and "expired" in tg.log()[0]
    tg.d.set_task(x["id"], status="cancelled")
    tg.merge()
    tg.send()
    tg.tap(key(tg.keys(), "Merge"))
    assert tg.n.q(lambda c: c.execute("SELECT MAX(expires) FROM tg_buttons WHERE action='confirm'").fetchone()[0]) <= time.time() + 120


def test_a_changed_task_and_a_dismissed_or_unpaired_message(tg):
    x = tg.approval()
    tg.send()
    data = tg.keys()["Approve"]
    tg.d.x("UPDATE tasks SET brief='Something else' WHERE id=?", (x["id"],))
    tg.tap(data)
    assert tg.d.task(x["id"])["status"] == "needs_ok" and decisions.STALE in tg.shown()
    for end in (lambda: tg.tap("dismiss"), tg.t.unpair):
        tg.approval()
        tg.send()
        assert tg.keys()["Approve"]
        end()
        assert not tg.n.q(lambda c: c.execute("SELECT 1 FROM tg_buttons WHERE used IS NULL").fetchone())


def test_the_token_is_not_stored_and_says_nothing(tg):
    tg.approval()
    tg.send()
    data = tg.keys()["Approve"]
    assert len(data) == 32
    assert data not in str(tg.n.q(lambda c: [tuple(r) for r in c.execute("SELECT * FROM tg_buttons")]))


def test_project_managers_question(tg):
    d = tg.d
    chat = mcp.Server("manager", d, manager="pm", workspaces=[str(WORKSPACE)], pm_chat=True)
    chat.t_ask_member("owner", "Which one?", options=["Plan A", "Plan B"])
    tg.send()
    assert tg.shown().count("Plan A") == 1
    tg.tap(key(tg.keys(), "Plan B"))
    assert [m["text"] for m in threads.messages(d, 1) if m["kind"] == "answer"] == ["Plan B"]
    for bad in (["one"], ["a", "a"], ["a", ""], "ab", ["x"] * 9):
        with pytest.raises(ValueError):
            chat.t_ask_member("owner", "Which?", options=bad)
    with pytest.raises(ValueError, match="only for a question to the owner"):
        chat.t_ask_member("Procyon", "Which?", options=["a", "b"])


def test_hidden_question_option_text_has_no_pick_button(tg):
    chat = mcp.Server("manager", tg.d, manager="pm", workspaces=[str(WORKSPACE)], pm_chat=True)
    chat.t_ask_member("owner", "Which one?", options=["Plan\u200b A", "Plan B"])
    tg.send()
    assert list(tg.keys()) == [DISMISS] and decisions.INVISIBLE in tg.shown()


def ask_note(tg):
    tg.n.add("x is waiting for you", "Go on?", source="session", target={"kind": "tmux", "name": "x", "sid": SID}, target_key="tmux:x")
    tg.t.send_pending(gap=0)


def test_claude_codes_question(tg, hook):  # noqa: F811
    p, _ = hook("PreToolUse", "AskUserQuestion", QUESTION)
    ask_note(tg)
    assert "Colour?" in tg.shown()
    tg.tap(key(tg.keys(), "Blue"))
    assert output(p)["updatedInput"]["answers"] == {"Colour?": "Blue"}
    note = tg.n.q(ndb.recent)[0]
    assert note["state"] == "answered" and "Blue" in note["answer"]


def test_several_questions_are_sent_together(tg, hook):  # noqa: F811
    size = {**QUESTION["questions"][0], "question": "Size?", "options": [{"label": "S"}, {"label": "L"}]}
    p, ask = hook("PreToolUse", "AskUserQuestion", {"questions": [*QUESTION["questions"], size]})
    ask_note(tg)
    tg.tap(key(tg.keys(), "Red"))
    assert "Size?" in tg.shown() and p.poll() is None and asks.get(ask["id"])
    tg.tap(key(tg.keys(), "L"))
    assert output(p)["updatedInput"]["answers"] == {"Colour?": "Red", "Size?": "L"}


def test_an_answered_question_is_refused_and_others_have_no_buttons(tg, hook):  # noqa: F811
    p, ask = hook("PreToolUse", "AskUserQuestion", QUESTION)
    ask_note(tg)
    asks.answer_question(ask, {"Colour?": "Red"})
    tg.tap(key(tg.keys(), "Blue"))
    assert output(p)["updatedInput"]["answers"] == {"Colour?": "Red"} and decisions.STALE in tg.shown()
    many = {"questions": [{**QUESTION["questions"][0], "multiSelect": True}]}
    for event, tool, given in (("PreToolUse", "AskUserQuestion", many), ("PermissionRequest", "Bash", {"command": "ls"})):
        p, _ = hook(event, tool, given)
        ask_note(tg)
        assert list(tg.keys()) == [DISMISS]
        p.kill()
        p.wait()


def test_a_deploy_request_has_no_button(tg):
    tg.d.set_meta("deploy_request", {"id": 1, "live_version": "1", "version": "2", "commit": "a" * 40, "note": "x"})
    tg.send()
    assert "deploy needs your OK" in tg.shown() and list(tg.keys()) == [DISMISS]


def test_a_script_cannot_get_a_button(tg, monkeypatch):
    from sidus.notify import send
    tg.approval()
    monkeypatch.setenv("SIDUS_DATA_DIR", str(tg.n.path.parent))
    assert send.main(["ok:1", "wait:ok:1 Approve", "--level", "needs", "--source", "wait:ok:1"]) == 0
    tg.t.send_pending(gap=0)
    assert list(tg.keys()) == [DISMISS]


def test_only_the_web_sign_in_sets_it(client, anon, tg, monkeypatch):
    from sidus.notify import api as napi
    monkeypatch.setattr(napi, "notifier", tg.n)
    url = "/api/notify/telegram/buttons"
    assert anon.put(url, json={"on": False}, headers={"X-Sidus": "1"}).status_code == 401 and tg.t.buttons.on()
    assert client.put(url, json={"on": False}).json()["buttons"] == {"on": False, "problem": None}
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    assert client.put(url, json={"on": True}).status_code == 409 and not tg.t.buttons.on()


def test_long_text_fits_and_keeps_the_damage_answer(tg):
    x = tg.merge()
    tg.d.set_task(x["id"], merge_note="😀" * 1000 + "\nCould it do damage?\n- no")
    tg.d.x("UPDATE tasks SET title=? WHERE id=?", ("T" * 200, x["id"]))
    tg.send()
    assert len(tg.shown().encode("utf-16-le")) // 2 <= 4096
    assert "YES. Touches sign-in." in tg.shown() and tg.shown().count("\nCould it do damage?") == 1
    assert json.dumps(tg.keys())


@pytest.mark.parametrize("brief, criteria", [("b" * 1501, []), ("Do it", ["c" * 500] * 8),
                                             ("Do it", ["token=" + "a1B2" * 10])])
def test_no_approve_for_a_task_not_shown_in_full(tg, brief, criteria):
    x = tg.approval(criteria=criteria)
    tg.d.x("UPDATE tasks SET brief=? WHERE id=?", (brief, x["id"]))
    tg.send()
    assert list(tg.keys()) == ["Deny", DISMISS] and decisions.NO_APPROVE in tg.shown()


def test_criteria_are_shown(tg):
    tg.approval(criteria=["Tests pass"])
    tg.send()
    assert "Done when:\n- Tests pass" in tg.shown() and "Approve" in tg.keys()


def test_no_approve_for_a_hire_not_shown_in_full(tg):
    d = tg.d
    x = d.create_task("Docs", "x", "engineer", str(WORKSPACE))
    d.set_task(x["id"], status="done", collected=1, finished=1, reported=1)
    h = hires.request(d, d.task(x["id"]), "Writer", "Docs pile up.", "Weekly.", "plan")
    hires.review(d, h["id"], "forward", "Worth it.", {"soul": "z" * 801})   # why, workload, notes can't be that long
    tg.send()
    assert list(tg.keys()) == ["Deny", DISMISS] and decisions.NO_APPROVE in tg.shown()


def test_a_tap_answers_that_question_only(tg):
    d = tg.d
    chat = mcp.Server("manager", d, manager="pm", workspaces=[str(WORKSPACE)], pm_chat=True)
    chat.t_ask_member("owner", "First?", options=["S", "L"])
    first = d.q("SELECT * FROM thread_messages WHERE state='pending'")[0]
    tg.send()
    second = threads._add(d, first["thread"], first["sender"], threads.OWNER, "question", "Second?",
                          options=json.dumps(["S", "L"]), state="pending", depth=1)
    tg.n.add("PM has a question", "", target_key=f"wait:question:{second}")
    tg.t.send_pending(gap=0)
    tg.tap(key(tg.keys(), "L"))
    state = dict((q["id"], q["state"]) for q in d.q("SELECT * FROM thread_messages"))
    assert state[second] == "answered" and state[first["id"]] == "pending"


@pytest.mark.parametrize("c", ["\x00", "\x1b", "\x85", "\u200b", "\u202e", "\u0378", "\ue000", "\ud800", "\U000e0000",
                               "\U000e007f", "\U000e0100", "\U000e01ef", "\ufe00", "\ufe0e", "\u115f", "\u1160",
                               "\u3164", "\uffa0", "\u034f"])
def test_invisible_characters(c):
    assert decisions._has_invisible({"a": [f"x{c}"]}) and decisions._has_invisible({c: 1})
    assert decisions._line(f"x{c}y") == "xy"


def test_visible_characters():
    assert not decisions._has_invisible("a b\n\t\r é 😀 ❤\ufe0f")


def hire(tg, soul):
    d = tg.d
    x = d.create_task("Docs", "x", "engineer", str(WORKSPACE))
    d.set_task(x["id"], status="done", collected=1, finished=1, reported=1)
    h = hires.request(d, d.task(x["id"]), "Writer", "Docs pile up.", "Weekly.", "plan")
    hires.review(d, h["id"], "forward", "Worth it.", {"soul": soul})
    return h


def test_hidden_hire_text_can_only_be_denied(tg):
    h = hire(tg, "Write\u3164 well.")
    tg.send()
    assert list(tg.keys()) == ["Deny", DISMISS] and decisions.NO_APPROVE in tg.shown()
    tg.tap(tg.keys()["Deny"])
    assert hires.get(tg.d, h["id"])["status"] == "declined"


def question(tg, text="Which one?", options=("Plan A", "Plan B")):
    chat = mcp.Server("manager", tg.d, manager="pm", workspaces=[str(WORKSPACE)], pm_chat=True)
    chat.t_ask_member("owner", text, options=list(options))


@pytest.mark.parametrize("where", ["text", "sender"])
def test_hidden_question_has_no_buttons(tg, where):
    question(tg, "Which\U000e0041 one?" if where == "text" else "Which one?")
    if where == "sender":
        tg.d.x("UPDATE agents SET nick=? WHERE is_pm=1", ("Pol\u034faris",))
    tg.send()
    assert list(tg.keys()) == [DISMISS] and decisions.INVISIBLE in tg.shown() and "\u034f" not in tg.shown()


def test_a_long_question_keeps_its_options(tg):
    question(tg, "q" * 1600)
    tg.send()
    assert "… (cut" in tg.shown() and "1. Plan A" in tg.keys() and "2. Plan B" in tg.keys()


def test_no_options_unless_every_label_is_shown(tg):
    question(tg, options=["token=" + "a1B2" * 10, "Plan B"])
    tg.send()
    assert list(tg.keys()) == [DISMISS] and decisions.NOT_SHOWN in tg.shown()


@pytest.mark.parametrize("where", ["question", "description", "cwd"])
def test_a_hidden_ask_has_no_buttons(tg, hook, where):  # noqa: F811
    q = json.loads(json.dumps(QUESTION))
    if where == "question":
        q["questions"][0]["question"] += "\u200b"
    elif where == "description":
        q["questions"][0]["options"][0]["description"] = "a\ufe01"
    p, ask = hook("PreToolUse", "AskUserQuestion", q)
    if where == "cwd":
        f = asks.folder() / f"{ask['id']}.json"
        f.write_text(json.dumps(json.loads(f.read_text()) | {"cwd": "/tmp/\u202ex"}))
    ask_note(tg)
    assert list(tg.keys()) == [DISMISS] and decisions.INVISIBLE in tg.shown()
    p.kill()
    p.wait()


def test_a_long_ask_keeps_its_options(tg, hook):  # noqa: F811
    q = json.loads(json.dumps(QUESTION))
    q["questions"][0]["question"] = "Colour? " * 200
    p, _ = hook("PreToolUse", "AskUserQuestion", q)
    ask_note(tg)
    assert "… (cut" in tg.shown()
    tg.tap(key(tg.keys(), "Blue"))
    assert output(p)["updatedInput"]["answers"] == {q["questions"][0]["question"]: "Blue"}


def test_a_hidden_merge_has_no_button(tg):
    x = tg.merge()
    tg.d.set_task(x["id"], merge_note="Fine\u200b")
    tg.send()
    assert list(tg.keys()) == [DISMISS] and decisions.INVISIBLE in tg.shown()


def test_odd_test_output_keeps_the_merge_button(tg):
    x = tg.merge()
    details = "ok \ufe0e\ufeff\u200d\ue000"
    tg.d.set_task(x["id"], sidus_check={**tg.d.task(x["id"])["sidus_check"], "details": details})
    tg.send()
    assert "Merge…" in tg.keys() and decisions.INVISIBLE not in tg.shown()


@pytest.mark.parametrize("action", ["approve", "deny", "merge", "confirm", "other"])
def test_an_unsupported_action_is_refused(tg, action):
    h = hire(tg, "Write well.")
    tg.d.x("UPDATE hire_requests SET status='pm' WHERE id=?", (h["id"],))   # nothing to tap for the hire
    question(tg)
    tg.send()
    data = tg.keys()["1. Plan A"]
    tg.n.q(lambda c: c.execute("UPDATE tg_buttons SET action=?", (action,)))
    tg.d.x("UPDATE hire_requests SET status='owner' WHERE id=?", (h["id"],))
    tg.tap(data)
    assert "Unknown button." in tg.shown() and hires.get(tg.d, h["id"])["status"] == "owner"
    assert tg.d.q("SELECT state FROM thread_messages WHERE kind='question' AND recipient=?",
                  (threads.OWNER,))[0]["state"] == "pending"


@pytest.mark.parametrize("step", ["merge", "confirm"])
def test_a_moved_base_voids_the_button(tg, step):
    x = tg.merge()
    tg.send()
    data = key(tg.keys(), "Merge")
    if step == "confirm":
        tg.tap(data)
        data = key(tg.keys(), "Yes")
    git(tg.repo, "commit", "-qm", "moved", "--allow-empty")
    moved = head(tg)
    tg.tap(data)
    assert head(tg) == moved and tg.d.task(x["id"])["merge"] == "proposed"


def test_no_merge_button_until_the_result_is_tested(tg):
    x = tg.merge()
    git(tg.repo, "commit", "-qm", "moved", "--allow-empty")
    offer = decisions.offer(tg.r, f"merge:{x['id']}")
    assert not offer.buttons and "has moved since Sidus tested" in offer.text
    tg.d.set_task(x["id"], sidus_check={"state": "pending"})
    offer = decisions.offer(tg.r, f"merge:{x['id']}")
    assert not offer.buttons and "still testing" in offer.text
