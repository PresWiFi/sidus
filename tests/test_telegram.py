"""Telegram notifications and replies, against a fake Bot API."""
import logging
import time
import urllib.error

import pytest

from sidus import files
from sidus.config import settings
from sidus.notify import db as ndb
from sidus.notify import service
from sidus.notify.service import Notifier
from sidus.notify.telegram import scrub, token_path

TOKEN = "123456789:AAHfakeTOKENfakeTOKENfakeTOKEN_12345"
OWNER = 42


class FakeBot:
    def __init__(self):
        self.calls, self.updates, self.fail, self.next_id, self.uid = [], [], None, 100, 0

    def __call__(self, url, body, timeout):
        token, method = url.split("/bot", 1)[1].split("/")
        if self.fail:
            if isinstance(self.fail, Exception):
                raise self.fail
            return self.fail
        self.calls.append((method, body))
        result = True
        if method == "getMe":
            result = {"username": "sidus_bot"}
        elif method == "sendMessage":
            self.next_id += 1
            result = {"message_id": self.next_id}
        elif method == "getUpdates":
            result = [u for u in self.updates if u["update_id"] >= body["offset"]]
        return 200, {"ok": True, "result": result}

    def message(self, text, user=OWNER, chat=None, kind="private", reply_to=None, age=0, key="message"):
        self.uid += 1
        m = {"message_id": 5000 + self.uid, "date": int(time.time() - age), "text": text,
             "from": {"id": user, "username": "owner"}, "chat": {"id": chat or user, "type": kind}}
        if reply_to:
            m["reply_to_message"] = {"message_id": reply_to}
        self.updates.append({"update_id": self.uid, key: m})

    def button(self, message_id, user=OWNER):
        self.uid += 1
        self.updates.append({"update_id": self.uid, "callback_query": {
            "id": "c", "data": "dismiss", "from": {"id": user},
            "message": {"message_id": message_id, "chat": {"id": OWNER, "type": "private"}}}})

    def sent(self):
        return [b for m, b in self.calls if m == "sendMessage"]


def make(tmp_path):
    n = Notifier(tmp_path, relay="", feeds="")
    bot = FakeBot()
    n.telegram._http = bot
    return n, n.telegram, bot


def pair(n, t, bot):
    t.set_token(TOKEN)
    t.new_code()
    bot.message(t.view()["code"]["code"])
    t.poll_once(wait=0)
    assert t.view()["paired"]
    bot.calls.clear()


@pytest.fixture
def tg(tmp_path):
    n, t, bot = make(tmp_path)
    pair(n, t, bot)
    return n, t, bot


@pytest.fixture
def typed(monkeypatch):
    out = []
    monkeypatch.setattr(service.tmux, "list_sessions", lambda: [
        {"name": x, "claude_id": x, "claude": {"status": "idle"}} for x in ("a", "b")])
    monkeypatch.setattr(service.tmux, "send_message", lambda name, text: out.append((name, text)))
    return out


def waiting(n, name):
    return n.add(f"{name} is waiting for you", "Go on?", source="session", level="needs",
                 target={"kind": "tmux", "name": name, "sid": name}, target_key=f"tmux:{name}")


def test_pairing_and_no_history(tmp_path):
    n, t, bot = make(tmp_path)
    n.add("old")
    pair(n, t, bot)
    assert oct(t.file.stat().st_mode & 0o777) == "0o600"
    assert t.send_pending(gap=0) == 0
    n.add("new")
    n.add("hush", "body", quiet=True)
    n.add("A merge needs your OK", "#12 update", target_key="wait:merge:12")
    assert t.send_pending(gap=0) == 1 and t.send_pending(gap=0) == 0
    a, = bot.sent()
    assert (a["text"], a["disable_notification"]) == ("A merge needs your OK\n\n#12 update", False)
    assert "parse_mode" not in a


def test_only_owner_approvals_and_actual_questions_go_to_telegram(tg):
    n, t, bot = tg
    n.add("Finished", "You could approve this later")
    n.add("Backup failed", "warning details", level="error")
    n.add("Task info", "ordinary update", source="worker", level="warn")
    n.add("Review requested", "Waiting on you: which option?", source="session", level="needs",
          target={"kind": "tmux", "name": "work", "sid": "abc"})
    n.add("Hire request: Technical writer", "review", target_key="wait:hire:1")
    assert t.send_pending(gap=0) == 2
    messages = [m["text"] for m in bot.sent()]
    assert any("which option?" in m for m in messages)
    assert any("Hire request: Technical writer" in m for m in messages)
    assert not any("Finished" in m or "Backup failed" in m or "Task info" in m for m in messages)


def test_setting_can_disable_restricted_telegram_mode(tg):
    n, t, bot = tg
    n.add("Finished", "ordinary reply")
    assert t.send_pending(gap=0) == 0
    n.set_setting("telegram_approvals_waiting", False)
    n.add("Finished", "ordinary reply")
    assert t.send_pending(gap=0) == 1


def test_wrong_code_guess_limit_expiry_and_group(tmp_path):
    n, t, bot = make(tmp_path)
    t.set_token(TOKEN)
    t.new_code()
    code = t.view()["code"]["code"]
    bot.message(code, chat=-5, kind="group")
    for _ in range(5):
        bot.message("WRONG", user=7)
    bot.message(code)
    t.poll_once(wait=0)
    assert not t.view()["paired"] and t.view()["code"] is None
    t.new_code()
    n.q(ndb.kv_set, "tg.code_expires", str(time.time() - 1))
    bot.message(n.q(ndb.kv_get, "tg.code"))
    t.poll_once(wait=0)
    assert not t.view()["paired"] and bot.sent() == []


def test_reply_reaches_the_right_target(tg, typed):
    n, t, bot = tg
    a, b = waiting(n, "a"), waiting(n, "b")
    t.send_pending(gap=0)                                  # message ids 102, 103
    bot.message("approve", reply_to=bot.next_id)
    t.poll_once(wait=0)
    assert typed == [("b", "approve")] and bot.sent()[-1]["text"] == "Sent."
    assert n.q(ndb.get, b)["state"] == "answered" and n.q(ndb.get, a)["state"] == "open"
    bot.message("again", reply_to=bot.next_id)             # the confirmation, not a notification
    t.poll_once(wait=0)
    assert len(typed) == 1 and "Nothing was sent" in bot.sent()[-1]["text"]


def test_ignored_and_non_reply_messages(tg, typed):
    n, t, bot = tg
    i = waiting(n, "a")
    t.send_pending(gap=0)
    mid = bot.next_id
    bot.calls.clear()
    bot.message("x", user=7, reply_to=mid)
    bot.message("x", user=7, chat=OWNER, reply_to=mid)
    bot.message("x", chat=-5, kind="group", reply_to=mid)
    bot.message("x", reply_to=mid, age=3600)
    bot.message("x", reply_to=mid, key="edited_message")
    bot.button(mid, user=7)
    t.poll_once(wait=0)
    assert typed == [] and bot.sent() == [] and n.q(ndb.get, i)["state"] == "open"
    bot.message("just text")
    t.poll_once(wait=0)
    assert typed == [] and "Reply to a specific" in bot.sent()[-1]["text"]
    bot.button(mid)
    t.poll_once(wait=0)
    assert n.q(ndb.get, i)["state"] == "closed"


def test_offset_and_sent_notes_survive_restart(tg, typed, tmp_path):
    n, t, bot = tg
    waiting(n, "a")
    t.send_pending(gap=0)
    bot.message("yes", reply_to=bot.next_id)
    t.poll_once(wait=0)
    n2, t2, _ = make(tmp_path)
    t2._http = bot
    bot.calls.clear()
    t2.poll_once(wait=0)
    assert t2.send_pending(gap=0) == 0 and len(typed) == 1
    assert bot.calls[0][1]["offset"] == bot.uid + 1 and bot.sent() == []


def test_429_waits_then_retries(tg):
    n, t, bot = tg
    n.set_setting("telegram_approvals_waiting", False)
    n.add("one")
    bot.fail = (429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 17}})
    with pytest.raises(Exception) as e:
        t.send_pending(gap=0)
    assert e.value.retry_after == 17
    bot.fail = None
    assert t.send_pending(gap=0) == 0 and bot.calls == []  # no request while told to wait
    t.blocked_until = 0
    assert t.send_pending(gap=0) == 1


def test_relay_unaffected_when_telegram_is_down(tg, monkeypatch):
    n, t, bot = tg
    n.set_setting("telegram_approvals_waiting", False)
    n.relay = "https://relay.test"
    monkeypatch.setattr(n, "_http", lambda url, body=None, timeout=15: {"last": 0})
    n.pair()
    bot.fail = urllib.error.URLError("down")
    n.add("x")
    with pytest.raises(Exception):
        t.send_pending(gap=0)
    assert n.send_pending() == 1


def test_secrets_are_hidden():
    for s in (TOKEN, "sk-ant-abcdefghijklmnopqrstuvwx", "ghp_abcdefghij1234567890", "password=hunter2secret",
              "0123456789abcdef0123456789abcdef"):
        assert s.split("=")[-1] not in scrub(f"see {s} now")
    plain = "Fix /opt/sidus_data/worktrees/task-13/sidus/notify/service.py, then approve proposal 024"
    assert scrub(plain) == plain


@pytest.mark.parametrize("text, secret", [
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
    ("SECRET_KEY=abc123def456ghi789", "abc123def456ghi789"),
    ("--password hunter2secret", "hunter2secret"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
    ("password=hunter2secret", "hunter2secret"),
    ("ACCESS_KEY=abcd1234efgh", "abcd1234efgh"),
    ("access-key: abcd1234efgh", "abcd1234efgh"),
    ('"token": "abc123def456"', "abc123def456"),
    ("Authorization: Bearer abc.def/ghi+jkl=", "abc.def/ghi+jkl="),
])
def test_listed_secrets_are_redacted(text, secret):
    out = scrub(f"see {text} now")
    assert secret not in out and "[hidden]" in out and out.endswith(" now")


@pytest.mark.parametrize("text", ["the token expired", "git log --format oneline", "run with --level error",
                                  "you need the access key before deploying", "the access_key setting is required"])
def test_plain_text_is_unchanged(text):
    assert scrub(text) == text


@pytest.mark.parametrize("unit", ["-", "1", "a-", "a+", "a=", "--", "eyJ-", "token", "secret_", "--token-", "Aa1-",
                                  "-----BEGIN ", "://a", "a:", "Bearer ", "sk-", " ", "token= "])
def test_hostile_input_is_scrubbed_quickly(unit):
    text = (unit * 100_000)[:100_000]
    start = time.perf_counter()
    scrub(text)
    assert time.perf_counter() - start < 1


def test_secret_in_the_middle_of_a_run_is_still_hidden():
    jwt = "eyJhbGciOiJI.eyJzdWIiOiIx.sig"
    for text, secret in ((f"x-{jwt}", jwt), ("my--db-password hunter2secret", "hunter2secret"),
                         ("_x+" + "ab12" * 10, "ab12" * 10), ("MY_TOKEN_TOKEN=hunter2secret", "hunter2secret")):
        assert secret not in scrub(text)


def test_poll_clears_poll_error_but_not_send_error(tg):
    n, t, bot = tg
    t._error("poll", "poll failed")
    t.poll_once(wait=0)
    assert t.status["error"] is None
    t._error("send", "send failed")
    t._error("poll", "poll failed")
    t.poll_once(wait=0)
    assert t.status["error"] == "send failed"


def test_token_never_leaves(client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    t, bot = service.notifier.telegram, FakeBot()
    monkeypatch.setattr(t, "_http", bot)
    seen = []
    url = f"https://api.telegram.org/bot{TOKEN}/getMe"
    for fail in (urllib.error.URLError(url), ValueError(url), (401, {"ok": False, "description": f"bad {url}"})):
        bot.fail = fail
        r = client.put("/api/notify/telegram/token", json={"token": TOKEN})
        assert r.status_code == 502
        seen.append(r.text)
    bot.fail = None
    for body in ({"tokn": TOKEN}, {"token": [TOKEN]}, [TOKEN]):
        r = client.put("/api/notify/telegram/token", json=body)
        assert r.status_code == 422
        seen.append(r.text)
    seen.append(client.put("/api/notify/telegram/token", json={"token": TOKEN}).text)
    seen.append(client.post("/api/notify/telegram/code").text)
    bot.fail = urllib.error.URLError(url)
    with pytest.raises(Exception) as e:
        t.poll_once(wait=0)
    t.status["error"] = str(e.value)
    seen += [str(e.value), client.get("/api/notify").text, caplog.text]
    assert TOKEN not in "".join(seen)
    path = str(token_path(settings.data_dir))
    monkeypatch.setattr(settings, "workspaces", [str(settings.data_dir)])
    with pytest.raises(files.FileError):
        files.download_path(path)
    bot.fail = None
    assert client.post("/api/notify/telegram/unpair").status_code == 200
    assert client.delete("/api/notify/telegram/token").json()["configured"] is False
    assert not token_path(settings.data_dir).exists()


def test_worker_sandbox_hides_token(monkeypatch, tmp_path):
    from sidus.pm import sandbox
    monkeypatch.setenv("SIDUS_SANDBOX_READ", str(tmp_path))
    box = sandbox.Box(home=tmp_path / "h", cwd="/", state=tmp_path)
    box.hide(tmp_path / "data")
    assert ("hide", "", str(tmp_path / "data")) in box.mounts


# ---------- what pings when limited to approvals and questions ----------

def session(n, monkeypatch, text, status="idle", now=1000.0):
    """A session that worked for a while and stopped with `text`. Returns the new note ids."""
    monkeypatch.setattr(service, "last_reply", lambda sid: text)
    for state, at in (("idle", 0), ("busy", 1), (status, 60)):
        made = n.sessions_tick([tab(state)], now + at)
    return made or n.sessions_tick([tab(status)], now + 80)


def tab(status):
    return {"name": "work", "claude_id": "abc", "label": "Fix", "claude": {"status": status}}


@pytest.mark.parametrize("text", [
    "Done.\n\nApproval needed: drop the table\n\nDetails follow.",
    "**NEEDS BLAKE**: rotate the key\n\nThe rest is done.",
    "## Approval needed\nproposal 24",
    "- **Approval needed:** merge",
    "I need your approval to delete the volume.",
])
def test_approval_lines_ping(tg, monkeypatch, text):
    n, t, bot = tg
    session(n, monkeypatch, text)
    assert t.send_pending(gap=0) == 1
    assert bot.sent()[0]["text"].startswith("Fix needs your approval\n\n")


@pytest.mark.parametrize("text", ["Should I delete it?\n\nLet me know.", "Should I delete it? Let me know.",
                                  "**Should I delete it?**"])
def test_questions_ping(tg, monkeypatch, text):
    n, t, bot = tg
    session(n, monkeypatch, text)
    assert t.send_pending(gap=0) == 1 and "Should I delete it?" in bot.sent()[0]["text"]


def test_long_paragraph_keeps_the_question(tg, monkeypatch):
    n, t, bot = tg
    session(n, monkeypatch, "I looked at it. " * 100 + "Should I delete it?")
    assert t.send_pending(gap=0) == 1
    text = bot.sent()[0]["text"]
    assert text.endswith("Should I delete it?") and len(text) < 600


def test_finished_reply_is_kept_but_not_sent(tg, monkeypatch):
    n, t, bot = tg
    [i] = session(n, monkeypatch, "All done. You could approve it later.")
    assert n.q(ndb.get, i)["body"] == "All done. You could approve it later."   # web list and phone, as before
    assert n.q(ndb.unpushed)[0]["id"] == i
    assert t.send_pending(gap=0) == 0


def test_setting_off_sends_as_before(tg, monkeypatch):
    n, t, bot = tg
    n.set_setting("telegram_approvals_waiting", False)
    monkeypatch.setattr(service, "last_reply", lambda sid: "x" * 2000)
    assert n.sessions_tick([tab("waiting")], 0) == []                          # first sight: learn only
    session(n, monkeypatch, "x" * 2000)
    assert t.send_pending(gap=0) == 1
    assert bot.sent()[0]["text"] == "Fix is waiting for you\n\n…" + "x" * 1500
    n.sessions_tick([tab("busy")], 2000)
    assert n.sessions_tick([tab("waiting")], 2005) == []                       # no shortcut for prompts


def test_waiting_at_startup_pings_once(tg, monkeypatch, tmp_path):
    n, t, bot = tg
    monkeypatch.setattr(service, "last_reply", lambda sid: "Which one?")
    assert len(n.sessions_tick([tab("waiting")], 0)) == 1
    again = make(tmp_path)[0]
    assert again.sessions_tick([tab("waiting") | {"attached": 1}], 10) == []
    assert again.sessions_tick([tab("waiting")], 20) == []                     # also after being looked at
    monkeypatch.setattr(service, "last_reply", lambda sid: "Another one?")     # a new wait while Sidus was down
    assert len(make(tmp_path)[0].sessions_tick([tab("waiting")], 30)) == 1
    assert [x["state"] for x in n.q(ndb.recent)] == ["open", "closed"]


def test_open_question_pings_the_question_not_the_reply(tg, monkeypatch):
    n, t, bot = tg
    monkeypatch.setattr(service.asks, "pending", lambda: {"abc": [
        {"id": "1", "kind": "question", "input": {"questions": [{"question": "Which database?"}]}}]})
    session(n, monkeypatch, "Shall I start?", status="waiting")
    assert t.send_pending(gap=0) == 1
    assert bot.sent()[0]["text"] == "Fix is waiting for you\n\nWhich database?"


def test_test_note_needs_level_and_short_agent_pings(tg):
    import asyncio

    from sidus.notify import api
    n, t, bot = tg
    old, api.notifier = api.notifier, n
    try:
        asyncio.run(api.test())
    finally:
        api.notifier = old
    n.add("Disk swap", "swap it", source="backups", level="needs")
    n.add("bot: long", "x" * 2000 + " Proceed?", source="bot", level="needs",
          target={"kind": "agent", "event": 1}, target_key="agent-event:1")
    assert t.send_pending(gap=0) == 3
    test, needs, agent = [m["text"] for m in bot.sent()]
    assert test.startswith("Test from Sidus") and needs.startswith("Disk swap")
    assert agent.endswith("Proceed?") and len(agent) < 350


@pytest.mark.parametrize("on, sent", [(True, 0), (False, 1)])
def test_failed_deploy_message_follows_the_setting(tg, monkeypatch, on, sent):
    from sidus.pm import deploy
    n, t, bot = tg
    n.set_setting("telegram_approvals_waiting", on)
    calls = []
    monkeypatch.setattr(deploy.urllib.request, "urlopen", lambda *a, **k: calls.append(a) or n.stop)
    monkeypatch.setattr(n.stop, "close", lambda: None, raising=False)
    deploy.send_telegram({"telegram_token": str(t.file), "data_dir": str(n.path.parent)}, "Deploy failed")
    assert len(calls) == sent
