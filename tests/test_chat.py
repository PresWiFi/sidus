import json
import os
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from sidus import asks, chat, tmux
from sidus.config import settings
from sidus.sessions import transcript

SID = "11111111-2222-3333-4444-555555555555"
QUESTION = {"questions": [{"question": "Colour?", "header": "Colour", "multiSelect": False,
                           "options": [{"label": "Red", "description": ""}, {"label": "Blue", "description": ""}]}]}


def wait_for(fn, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        r = fn()
        if r:
            return r
        time.sleep(0.02)
    pytest.fail("timed out")


@pytest.fixture
def hook():
    """Runs the real hook script the way Claude Code does."""
    procs = []

    def start(event, tool, tool_input, **extra):
        p = subprocess.Popen([sys.executable, str(asks.HOOK), str(asks.folder())], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        procs.append(p)
        p.stdin.write(json.dumps({"session_id": SID, "hook_event_name": event, "tool_name": tool,
                                  "tool_input": tool_input, **extra}))
        p.stdin.close()
        ask = wait_for(lambda: next((a for a in asks.pending().get(SID, []) if a["pid"] == p.pid), None))
        return p, ask
    yield start
    for p in procs:
        p.kill()
        p.wait()
    asks.pending()  # clears what the killed ones left


def output(p):
    p.wait(10)
    text = p.stdout.read()
    return json.loads(text)["hookSpecificOutput"] if text.strip() else None


def live(status="idle", name="hg-x", **kw):
    return {"name": name, "claude_id": SID, "created": 0, "cwd": "/w", "agent": "claude", "command": "bash",
            "claude": {"status": status} if status else None, "screen_status": status, **kw}


# ---------- questions and permissions ----------

def test_question_round_trip(client, hook):
    p, ask = hook("PreToolUse", "AskUserQuestion", QUESTION)
    assert ask["kind"] == "question" and ask["input"] == QUESTION
    assert client.post(f"/api/chat/asks/{ask['id']}", json={"answers": {}}).status_code == 400
    assert client.post(f"/api/chat/asks/{ask['id']}", json={"answers": {"Colour?": "Blue"}}).status_code == 200
    out = output(p)
    assert out["permissionDecision"] == "allow" and out["updatedInput"] == {**QUESTION, "answers": {"Colour?": "Blue"}}
    assert not list(asks.folder().iterdir())
    r = client.post(f"/api/chat/asks/{ask['id']}", json={"answers": {"Colour?": "Red"}})
    assert r.status_code == 400 and "already" in r.json()["detail"]


def test_reply_to_several_questions_goes_back_as_a_message(hook):
    two = {"questions": QUESTION["questions"] + [{**QUESTION["questions"][0], "question": "Size?"}]}
    p, ask = hook("PreToolUse", "AskUserQuestion", two)
    asks.reply(ask, "you pick")
    out = output(p)
    assert out["permissionDecision"] == "deny" and "you pick" in out["permissionDecisionReason"]


def test_permission_choices(client, hook):
    always = [{"type": "setMode", "mode": "acceptEdits", "destination": "session"}]
    for body, want in [({"allow": True}, {"behavior": "allow"}),
                       ({"allow": True, "suggestion": 0}, {"behavior": "allow", "updatedPermissions": always}),
                       ({"allow": False, "message": "Use uv"}, {"behavior": "deny", "message": "The user declined this in Sidus and typed this message to you: Use uv"})]:
        p, ask = hook("PermissionRequest", "Bash", {"command": "ls"}, permission_suggestions=always)
        assert client.post(f"/api/chat/asks/{ask['id']}", json={"allow": True, "suggestion": 5}).status_code == 400
        assert client.post(f"/api/chat/asks/{ask['id']}", json=body).status_code == 200
        assert output(p)["decision"] == want


def test_leave_it_to_the_terminal(client, hook):
    p, ask = hook("PreToolUse", "AskUserQuestion", QUESTION)
    client.post(f"/api/chat/asks/{ask['id']}", json={"terminal": True})
    assert output(p) is None and p.returncode == 0


def test_permission_answered_in_the_terminal_ends_the_hook(hook, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    status = tmp_path / "sessions" / f"{os.getpid()}.json"   # this test stands in for Claude Code
    status.parent.mkdir()

    def put(value):
        tmp = status.with_suffix(".tmp")
        tmp.write_text(json.dumps({"status": value}))
        tmp.rename(status)
    put("busy")
    p, ask = hook("PermissionRequest", "Bash", {"command": "ls"})
    time.sleep(1)
    assert p.poll() is None       # the prompt isn't up yet
    put("waiting")
    time.sleep(1)
    assert p.poll() is None
    put("busy")
    assert output(p) is None and asks.pending() == {}


def test_question_left_to_the_terminal_is_not_a_permission_request():
    r = subprocess.run([sys.executable, str(asks.HOOK), str(asks.folder())], capture_output=True, text=True, timeout=10,
                       input=json.dumps({"session_id": SID, "hook_event_name": "PermissionRequest",
                                         "tool_name": "AskUserQuestion", "tool_input": QUESTION}))
    assert r.returncode == 0 and not r.stdout and asks.pending() == {}


def test_dead_hooks_are_dropped_and_ids_are_checked(hook):
    p, ask = hook("PreToolUse", "AskUserQuestion", QUESTION)
    p.kill(); p.wait()
    assert asks.pending() == {} and not list(asks.folder().iterdir())
    for bad in (ask["id"], "../../etc/passwd", ""):
        with pytest.raises(KeyError):
            asks.get(bad)


def test_asks_need_sign_in(anon):
    assert anon.get("/api/chat").status_code == 401
    assert anon.post("/api/chat/send", json={"text": "x"}).status_code == 401
    assert anon.post("/api/chat/asks/" + "a" * 32, json={"allow": True}).status_code == 401


# ---------- arguments ----------

def test_hooks_merge_with_other_settings(tmp_path):
    f = tmp_path / "s.json"
    f.write_text('{"permissions": {"ask": ["Bash(sudo:*)"]}, "hooks": {"PermissionRequest": [{"matcher": "X"}]}}')
    out = asks.with_hooks(["--settings", str(f), "--model", "opus", "--settings", '{"a": true}'])
    assert out[:2] == ["--model", "opus"] and out.count("--settings") == 1
    s = json.loads(out[-1])
    assert s["permissions"] == {"ask": ["Bash(sudo:*)"]} and s["a"] is True
    assert [h["matcher"] for h in s["hooks"]["PermissionRequest"]] == ["X", "*"]
    assert asks.with_hooks(["--settings", "/nope.json"]) == ["--settings", "/nope.json"]


def test_long_prompt_goes_through_a_file(monkeypatch, tmp_path):
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/bash\nprintf %s "${@: -1}" > "$OUT"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(settings, "claude_cmd", str(fake))
    for prompt in ("-- it's \"short\" $HOME", "it's \"long\" $(whoami) `id`\n" * 1000 + "end"):
        cmd = tmux.claude_command(["--model", "opus"], prompt)
        assert len(cmd) < 16_000
        env = {**os.environ, "OUT": str(tmp_path / "out"), "SHELL": "/bin/true"}
        subprocess.run(["bash", "-c", cmd], env=env, check=True, capture_output=True)
        assert (tmp_path / "out").read_text() == prompt
    assert not list((settings.data_dir / "prompts").iterdir())


# ---------- sending ----------

@pytest.fixture
def tabs(monkeypatch):
    calls = SimpleNamespace(live=[], sent=[], killed=[], new=[], screen="")
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: calls.live)
    monkeypatch.setattr(tmux, "send_message", lambda n, t: calls.sent.append((n, t)))
    monkeypatch.setattr(tmux, "kill", calls.killed.append)
    monkeypatch.setattr(tmux, "capture", lambda n, lines=60: calls.screen)
    monkeypatch.setattr(tmux, "new_session", lambda cwd, **kw: calls.new.append((cwd, kw)) or {"name": "hg-new"})
    return calls


@pytest.fixture
def saved(monkeypatch, tmp_path):
    log = tmp_path / f"{SID}.jsonl"
    log.write_text(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")
    s = SimpleNamespace(path=log, cwd="/w", agent="claude", custom_title=None, ai_title="My chat")
    monkeypatch.setattr(chat, "_find", lambda sid: s if sid == SID else None)
    return s


def test_send_types_into_a_running_agent(client, tabs):
    tabs.live = [live("busy")]
    assert client.post("/api/chat/send", json={"sid": SID, "text": " hi "}).status_code == 200
    assert tabs.sent == [("hg-x", "hi")]


def test_send_answers_an_open_question(client, tabs, hook):
    p, _ = hook("PreToolUse", "AskUserQuestion", QUESTION)
    tabs.live = [live("waiting", screen_status="busy")]
    assert client.post("/api/chat/send", json={"sid": SID, "text": "Green"}).json()["answered"] is True
    assert output(p)["updatedInput"]["answers"] == {"Colour?": "Green"} and not tabs.sent


def test_send_never_types_into_a_prompt_or_shell(client, tabs, saved, monkeypatch):
    monkeypatch.setattr(chat, "SETTLE", 0.2)
    tabs.live = [live("waiting")]
    assert client.post("/api/chat/send", json={"sid": SID, "text": "rm -rf x"}).status_code == 400
    tabs.live = [live(None, command="vim")]
    assert client.post("/api/chat/send", json={"sid": SID, "text": "rm -rf x"}).status_code == 400
    tabs.live = [live(None, created=time.time())]
    assert "starting" in client.post("/api/chat/send", json={"sid": SID, "text": "x"}).json()["detail"]
    assert not tabs.sent and not tabs.killed and not tabs.new


def test_a_message_waits_for_a_tab_whose_agent_is_not_there_yet(tabs, monkeypatch):
    """A slow login shell, before the agent's process exists."""
    new = live(None, created=time.time(), exit=None)
    tabs.live = [new]
    listed = []
    monkeypatch.setattr(chat, "_live", lambda sid, name: listed.append(1) or (live("idle") if len(listed) > 2 else new))
    assert chat.deliver(new, "hi") is False and tabs.sent == [("hg-x", "hi")] and len(listed) == 3
    # Not one that ended, is old, or never gets there
    for gone in (live(None, created=time.time(), exit=1), live(None, created=time.time() - 60)):
        with pytest.raises(ValueError, match="isn't running"):
            chat.deliver(gone, "x")
    monkeypatch.setattr(chat, "READY", 0.2)
    monkeypatch.setattr(chat, "_live", lambda sid, name: new)
    with pytest.raises(ValueError, match="still starting"):
        chat.deliver(new, "x")
    monkeypatch.setattr(chat, "_live", lambda sid, name: live(None, created=time.time(), exit=1))
    with pytest.raises(ValueError, match="has stopped"):
        chat.deliver(new, "x")
    assert len(tabs.sent) == 1


def test_send_right_after_an_answer_waits_for_the_status(client, tabs, monkeypatch):
    seen = iter(["waiting", "waiting", "busy"])
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: [live(next(seen))])
    assert client.post("/api/chat/send", json={"sid": SID, "text": "also"}).status_code == 200
    assert tabs.sent == [("hg-x", "also")]


def test_send_resumes_a_stopped_chat(client, tabs, saved):
    r = client.post("/api/chat/send", json={"sid": SID, "text": "carry on"}).json()
    assert r == {"name": "hg-new", "sid": SID, "resumed": True}
    cwd, kw = tabs.new[0]
    assert cwd == "/w" and kw["resume"] == SID and kw["prompt"] == "carry on" and kw["label"] == "My chat"
    tabs.live = [live(None)]   # the agent exited and left its shell
    client.post("/api/chat/send", json={"sid": SID, "text": "again"})
    assert tabs.killed == ["hg-x"] and len(tabs.new) == 2 and not tabs.sent


def test_stop_takes_back_an_unsent_message(client, tabs, saved, monkeypatch):
    monkeypatch.setattr(chat, "SETTLE", 0.5)
    keys, rule = [], "─" * 20
    monkeypatch.setattr(tmux, "send_key", lambda n, k: keys.append(k))
    tabs.live = [live("idle")]
    for box, want in (("hello", "hello"), ("a draft from the terminal", ""), ("", "")):
        keys.clear()
        tabs.screen = f"❯ hello\n● Hi\n{rule}\n❯ {box}\n{rule}\n  auto mode on"
        assert client.post("/api/chat/stop", json={"name": "hg-x"}).json() == {"unsent": want}
        assert keys == (["Escape", "C-c"] if want else ["Escape"])
    assert chat._input_box(f"{rule}\n❯ one\n  two\n{rule}\n  hint") == "one two"


def test_chat_view_and_unchanged(client, tabs, saved):
    assert client.get("/api/chat", params={"sid": "nope"}).status_code == 404
    r = client.get("/api/chat", params={"sid": SID}).json()
    assert r["status"] == "stopped" and [i["text"] for i in r["items"]] == ["hello"]
    again = client.get("/api/chat", params={"sid": SID, "rev": r["rev"]}).json()
    assert again["unchanged"] and "items" not in again
    tabs.live = [live("idle")]
    r = client.get("/api/chat", params={"name": "hg-x", "rev": r["rev"]}).json()
    assert r["status"] == "idle" and r["sid"] == SID and "items" in r


def test_trust_moves_to_yes_before_enter(client, tabs, monkeypatch):
    keys = []
    screens = {"no": " Trust this folder?\n ❯ No, exit\n   Yes, I trust this folder\n enter to confirm",
               "yes": " Trust this folder?\n   No, exit\n ❯ Yes, I trust this folder\n enter to confirm"}
    tabs.screen = screens["no"]

    def key(name, k):
        keys.append(k)
        tabs.screen = screens["yes"] if k == "Down" else ""
    monkeypatch.setattr(tmux, "send_key", key)
    tabs.live = [live(None)]
    assert client.get("/api/chat", params={"name": "hg-x"}).json()["status"] == "trust"
    assert client.post("/api/chat/trust", json={"name": "hg-x", "trust": True}).status_code == 200
    assert keys == ["Down", "Enter"]


def test_long_messages_to_claude_are_typed(monkeypatch):
    calls, agent = [], "claude"
    monkeypatch.setattr(tmux, "run", lambda *a, **k: calls.append(a) or (agent if a[0] == "display-message" else ""))
    kinds = lambda: [c[0] for c in calls if c[0] not in ("display-message", "set-option")]  # noqa: E731
    tmux.send_message("x", "short")
    assert kinds() == ["load-buffer", "paste-buffer", "send-keys"]
    calls.clear()
    text = "a" * 500 + "\n-b;\n\nsee @notes.txt"
    tmux.send_message("x", text)
    typed = "".join("\n" if c[-1] == "C-j" else c[-1] if "-l" in c else "" for c in calls)
    assert typed.replace("\\;", ";") == text and "-b\\;" in typed and set(kinds()) == {"send-keys"}
    assert [c[-1] for c in calls if c[0] == "send-keys"][-2:] == ["Space", "Enter"]
    calls.clear()
    agent = "codex"
    tmux.send_message("x", text)
    assert "paste-buffer" in kinds()


# ---------- transcript ----------

def test_paste_marks_are_not_shown(tmp_path):
    p = tmp_path / "p.jsonl"
    p.write_text(json.dumps({"type": "user", "message": {"content":
        '\n\n<pasted_content id="ab12">\n[Sidus] Task #3 done\nline\n</pasted_content id="ab12">\n'}}) + "\n")
    assert transcript(SimpleNamespace(path=p))[0]["text"] == "[Sidus] Task #3 done\nline"



def test_transcript_follows_the_log(tmp_path):
    p = tmp_path / "t.jsonl"
    s = SimpleNamespace(path=p)

    def add(o, end="\n"):
        with p.open("a") as fh:
            fh.write(json.dumps(o) + end)
    add({"type": "user", "message": {"content": "one"}})
    add({"type": "assistant", "message": {"id": "m", "content": [
        {"type": "tool_use", "id": "t1", "name": "AskUserQuestion", "input": QUESTION}]}})
    first = transcript(s)
    assert [i["role"] for i in first] == ["user", "tool"] and first[1]["result"] is None
    first[0]["role"] = "changed"   # callers may edit what they get
    add({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
         "toolUseResult": {"answers": {"Colour?": "Blue"}}})
    add({"type": "attachment", "attachment": {"type": "queued_command", "prompt": "also this", "commandMode": "prompt",
                                              "origin": {"kind": "human"}}})
    add({"type": "attachment", "attachment": {"type": "queued_command", "prompt": "task done",
                                              "commandMode": "task-notification"}})
    add({"type": "user", "isCompactSummary": True, "message": {"content": "This session is being continued"}})
    add({"type": "system", "subtype": "compact_boundary"})
    add({"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
    add({"type": "user", "message": {"content": "half"}}, end="")
    items = transcript(s)
    assert [i["role"] for i in items] == ["user", "tool", "user", "note", "note"]
    assert items[1]["answers"] == [{"q": "Colour?", "a": "Blue"}] and items[2]["text"] == "also this"
    with p.open("a") as fh:
        fh.write("\n")
    assert transcript(s)[-1]["text"] == "half"
    p.write_text(json.dumps({"type": "user", "message": {"content": "new"}}) + "\n")
    assert [i["text"] for i in transcript(s)] == ["new"]
