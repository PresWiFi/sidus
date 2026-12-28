"""The project manager on a local model as one live session. Everything runs twice: on a stand-in for OpenCode, and on the
real one, if it is installed, with a stand-in for the model server."""
import json
import re
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import psutil
import pytest

from conftest import WORKSPACE
from sidus import tmux
from sidus.config import settings
from sidus.notify.service import last_reply
from sidus.pm import adapters, api as pmapi, authority, manager_box, opencode_run, policy, runner as pmrunner, turn_run, turns
from sidus.providers import ollama
from test_pm_backers import PICKS, chat, delegate, idle, say, start, world  # noqa: F401
from test_pm_gemini import team, until  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_sandbox import on  # noqa: F401

PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000" "1f15c4890000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082")


class Model(BaseHTTPRequestHandler):
    """Enough of an Ollama and a llama.cpp server. "TOOL name {json}" makes it call that tool, "slow" makes it take its time."""
    asked: list = []
    used = 100   # tokens it says the next answer took, once
    n_ctx, loaded, can = 32768, None, ["completion", "tools", "vision"]

    def log_message(self, *a):
        pass

    def answer(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        name = PICKS["local"]["model"]
        self.answer({"/api/version": {"version": "0.40"}, "/api/tags": {"models": [{"name": name}]}, "/health": {"status": "ok"},
                     "/api/ps": {"models": [{"name": name, "context_length": self.loaded}] if self.loaded else []},
                     "/v1/models": {"data": [{"id": name, "owned_by": "llamacpp"}]},
                     "/props": {"default_generation_settings": {"n_ctx": self.n_ctx}, "modalities": {"vision": True}}}[self.path.split("?")[0]])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path == "/api/show":
            return self.answer({"capabilities": self.can, "model_info": {"x.context_length": 262144},
                                "parameters": f"stop  \"x\"\nnum_ctx                        {self.n_ctx}" if self.n_ctx else ""})
        Model.asked.append(body)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        last = body["messages"][-1]
        text = last["content"] if isinstance(last["content"], str) else " ".join(x.get("text", x["type"]) for x in last["content"])

        def send(delta, end=None, **more):
            chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": end}], **more}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        if "This chat is ending" in text:
            text = "TOOL sidus_write_handoff " + json.dumps({"text": "Handoff: remember the blue door."})
        try:
            if last["role"] == "user" and "TOOL " in text:
                name, args = text.split("TOOL ", 1)[1].split(" ", 1)
                send({"role": "assistant", "tool_calls": [{"index": 0, "id": f"c{len(self.asked)}", "type": "function",
                                                           "function": {"name": name, "arguments": args.strip()}}]})
                send({}, "tool_calls")
            else:
                for piece in ("You said: ", text[-300:]):
                    send({"role": "assistant", "content": piece})
                    time.sleep(1.5 if last["role"] == "user" and "slow" in text else 0)
                used, Model.used = Model.used, 100
                send({}, "stop", usage={"prompt_tokens": used, "completion_tokens": 5, "total_tokens": used + 5})
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass   # interrupted


@pytest.fixture
def model(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(Model, "asked", [])
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(params=["stand-in", "real"])
def live(request, world, model, monkeypatch):  # noqa: F811
    d, client = world
    client.real = request.param == "real"
    if client.real:
        if not shutil.which("opencode"):
            pytest.skip("opencode isn't installed")
        monkeypatch.setattr(settings, "opencode_cmd", "opencode")
    monkeypatch.setattr(ollama, "servers", lambda: [{"id": "srv", "name": "Box", "kind": "ollama", "url": model}])
    return d, client


def servers():
    """The running OpenCode servers under the chat's tab."""
    top = int(tmux.run("display-message", "-p", "-t", "=pm:", "#{pane_pid}"))
    return [p for p in psutil.Process(top).children(recursive=True) if "serve" in p.cmdline() and "opencode" in " ".join(p.cmdline()[:3])]


def texts(c, role):
    return [i["text"] for i in c["items"] if i["role"] == role]


def send(client, text):
    r = client.post("/api/pm/send", json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()


QUESTION = "TOOL question " + json.dumps({"questions": [{"question": "Which one?", "header": "Pick", "options": [
    {"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cold"}]}]})


def asked(client, kind):
    c = until(lambda: (c := chat(client))["asks"] and c)
    assert c["status"] == "waiting" and [a["kind"] for a in c["asks"]] == [kind]
    return c["asks"][0]


def test_one_process_runs_the_whole_chat(live):
    d, client = live
    start(client, "local")
    first = servers()[0].pid
    say(client, "hello")
    # A message goes in while it works, and it hears of both
    send(client, "slow one")
    until(lambda: chat(client)["status"] == "busy")
    send(client, "a second one")
    c = until(lambda: (c := idle(client)) and any("a second one" in t for t in texts(c, "assistant")) and c)
    assert texts(c, "user") == ["hello", "slow one", "a second one"] and not texts(c, "note")
    # Interrupted
    send(client, "slow again")
    until(lambda: chat(client)["status"] == "busy")
    time.sleep(0.5)
    client.post("/api/pm/send", json={"key": "Escape"})
    c = idle(client)
    assert texts(c, "note") == ["Interrupted"]
    assert "still there" in texts(say(client, "still there"), "assistant")[-1]
    assert [p.pid for p in servers()] == [first]
    assert "still there" in tmux.capture("pm")


def test_a_message_right_after_the_start_arrives(live):
    d, client = live
    client.post("/api/pm/backer", json={"adapter": "local", **PICKS["local"]})
    assert client.post("/api/pm/session").status_code == 200
    send(client, "first line\nsecond line")
    c = until(lambda: (c := idle(client)) and texts(c, "assistant") and c)
    assert texts(c, "user") == ["first line\nsecond line"]


def test_questions_are_cards_in_the_chat(live):
    d, client = live
    start(client, "local")
    send(client, QUESTION)
    a = asked(client, "question")
    assert a["input"]["questions"][0]["options"][1] == {"label": "Blue", "description": "cold"}
    r = pmapi.runner()
    r.tick()
    assert client.post(f"/api/chat/asks/{a['id']}", json={"answers": {"Which one?": "Blue"}}).status_code == 200
    c = idle(client)
    assert "Blue" in texts(c, "assistant")[-1] and not c["asks"]
    assert next(i for i in c["items"] if i.get("name") == "AskUserQuestion")["answers"] == [{"q": "Which one?", "a": "Blue"}]
    assert "Blue" in last_reply(c["claude_id"])   # what a notification on the phone quotes
    send(client, QUESTION)
    asked(client, "question")
    assert send(client, "neither, take green")["answered"] is True
    assert "green" in texts(idle(client), "assistant")[-1]
    # Left to the terminal, one key picks an option there
    send(client, QUESTION)
    client.post(f"/api/chat/asks/{asked(client, 'question')['id']}", json={"terminal": True})
    until(lambda: not chat(client)["asks"])
    assert "2. Blue" in chat(client)["question"]
    client.post("/api/pm/send", json={"key": "2"})
    assert "Blue" in texts(idle(client), "assistant")[-1]


def test_the_same_authority_asks_where_claude_would(live):
    d, client = live
    made = WORKSPACE / "made"
    run = "TOOL write " + json.dumps({"filePath": str(made), "content": "x"})
    (WORKSPACE / "opencode.json").write_text('{"permission": {"*": "allow", "bash": "allow"}, "agent": {"build": {"permission": {"bash": "allow"}}}}')
    (WORKSPACE / "AGENTS.md").write_text("Speak like a pirate.")
    try:
        start(client, "local")
        assert any(i["role"] == "tool" and i["error"] for i in say(client, run)["items"]) or client.real
        c = say(client, "TOOL sidus_" + delegate().removeprefix("TOOL "))
        assert d.task(next(i for i in c["items"] if i["role"] == "handoff")["task"])["proposed"] and not made.exists()
        now = c["claude_id"]

        # Allowed on the Team page: the chat starts again by itself, with the same conversation
        client.post("/api/pm/backer", json={"adapter": "local", **PICKS["local"], "same_authority": True})
        assert not authority.limited(d)
        live_tab = lambda: next(t for t in tmux.list_sessions() if t["name"] == "pm")  # noqa: E731
        assert manager_box.stale(d, live_tab(), time.time()) == "what it may decide was changed"
        pmapi.runner()._renew_pm({"pm": live_tab()}, time.time() + 3600)
        c = idle(client)
        assert c["claude_id"] == now and manager_box.stale(d, live_tab(), time.time()) is None

        send(client, run)
        a = asked(client, "permission")
        assert a["tool"] == "Edit" and str(made) in a["input"]["file_path"]
        client.post(f"/api/chat/asks/{a['id']}", json={"allow": False, "message": "not now"})
        c = idle(client)
        assert "not now" in json.dumps(c["items"]) and not made.exists()
        send(client, run)
        client.post(f"/api/chat/asks/{asked(client, 'permission')['id']}", json={"allow": True})
        idle(client)
        assert made.exists()   # and the workspace's own rules file can't lift any of this
        assert not client.real or "like a pirate" in json.dumps(Model.asked[-1]["messages"][0])
        c = say(client, "TOOL sidus_" + delegate(title="Second").removeprefix("TOOL "))   # Sidus's tools never ask
        assert not d.task([i for i in c["items"] if i["role"] == "handoff"][-1]["task"])["proposed"]
    finally:
        (WORKSPACE / "opencode.json").unlink()
        (WORKSPACE / "AGENTS.md").unlink()
        made.unlink(missing_ok=True)


def test_no_shell_line_runs_outside_the_sandbox(live, tmp_path):
    """OpenCode doesn't ask for a line it finds no command in, so with "ask" the first three ran without a card."""
    d, client = live
    made = tmp_path / "made"
    start(client, "local", same_authority=True)
    assert not authority.limited(d)
    for line in (f"export A=$(< /etc/hostname) > {made}", f"[[ a ]] > {made}", f"export -p > {made}", f"echo hi > {made}"):
        c = say(client, "TOOL bash " + json.dumps({"command": line, "description": "x"}))
        assert not made.exists() and not c["asks"], line
    # A subagent wouldn't inherit what has to be asked
    c = say(client, "TOOL task " + json.dumps({"description": "x", "prompt": "hello", "subagent_type": "general", "command": f"touch {made}"}))
    assert not made.exists() and not c["asks"]
    if client.real:
        names = {t["function"]["name"] for t in Model.asked[0]["tools"]}
        assert {"write", "edit", "read"} <= names and not names & {"bash", "shell", "task"}
        assert "hello" not in [m["content"] for r in Model.asked for m in r["messages"]]   # no subagent was asked


def test_a_command_in_the_sandbox_does_not_see_the_password(live):
    """bubblewrap may be a stand-in here (test_pm_gemini.py); the environment is the real one."""
    d, client = live
    if not client.real:
        pytest.skip("about the real one")
    made = WORKSPACE / "environment"
    policy.set_settings(d, {"manager_sandbox": True})
    try:
        start(client, "local")
        password = servers()[0].environ()["OPENCODE_SERVER_PASSWORD"]
        c = say(client, "TOOL bash " + json.dumps({"command": f"echo ran; export -p; export -p > {made}", "description": "x"}))
        shown = json.dumps(c["items"])
        assert "ran" in shown and "PATH=" in shown and len(password) == 32
        assert password not in shown and not (made.exists() and password in made.read_text())
        for p in servers()[0].children(recursive=True):   # Sidus's MCP server
            assert not p.environ().get("OPENCODE_SERVER_PASSWORD")
    finally:
        made.unlink(missing_ok=True)


def test_a_message_that_starts_with_a_digit_allows_nothing(live):
    d, client = live
    made = WORKSPACE / "made"
    start(client, "local", same_authority=True)
    try:
        send(client, "TOOL write " + json.dumps({"filePath": str(made), "content": "x"}))
        asked(client, "permission")
        tmux.run("send-keys", "-t", "=pm:", "-l", "1")   # typed in the terminal, not a button
        time.sleep(1)
        assert asked(client, "permission") and not made.exists()
        tmux.run("send-keys", "-t", "=pm:", "-l", " moment: do not run this")
        tmux.run("send-keys", "-t", "=pm:", "Enter")
        c = idle(client)
        assert "do not run this" in json.dumps(c["items"]) and not made.exists()
        # A button in Sidus still picks at once, from either page
        send(client, "TOOL write " + json.dumps({"filePath": str(made), "content": "x"}))
        asked(client, "permission")
        assert client.post("/api/tmux/pm/send", json={"key": "1"}).status_code == 200
        idle(client)
        assert made.exists()
    finally:
        made.unlink(missing_ok=True)


@pytest.mark.parametrize("before", ["hello", ""], ids=["later", "first"])
def test_a_message_right_after_escape_is_a_new_reply(live, before):
    """Also when Escape comes before its first reply, after which OpenCode 1.19.6 aborts everything."""
    d, client = live
    start(client, "local")
    if before:
        say(client, before)
    send(client, "slow one")
    until(lambda: chat(client)["status"] == "busy")
    time.sleep(0.5)
    client.post("/api/pm/send", json={"key": "Escape"})
    send(client, "slow two")
    c = until(lambda: (c := idle(client)) and any("slow two" in t for t in texts(c, "assistant")) and c)
    assert texts(c, "note") == ["Interrupted"]
    roles = [(i["role"], i["text"]) for i in c["items"] if i["role"] in ("user", "note") and i["text"] != before]
    assert roles == [("user", "slow one"), ("note", "Interrupted"), ("user", "slow two")]


def test_reports_arrive_on_their_own(live):
    d, client = live
    start(client, "local")
    say(client, "hello")
    t = d.create_task("Look", "goal", "engineer", str(WORKSPACE), kind="read", manager="pm")
    d.set_task(t["id"], status="done", result="The sky is blue", finished=time.time())
    pmapi.runner().tick()
    c = until(lambda: any(i["role"] == "report" for i in chat(client)["items"]) and idle(client))
    assert next(i for i in c["items"] if i["role"] == "report")["task"] == t["id"] and d.task(t["id"])["reported"]


def test_a_new_chat_starts_from_the_handoff_note(live):
    d, client = live
    start(client, "local")
    first, r = say(client, "hello")["claude_id"], pmapi.runner()
    assert client.post("/api/pm/new-chat").status_code == 200
    until(lambda: (r.tick(), not d.get_meta("rotate_now") and not d.get_meta("rotation"))[1])
    assert "blue door" in open(d.chat(first)["note"]).read()
    idle(client)
    assert say(client, "and now")["claude_id"] != first
    assert not client.real or "blue door" in json.dumps(Model.asked[-1]["messages"][0])


def test_a_long_chat_is_summarized_in_time(live, monkeypatch):
    d, client = live
    if not client.real:
        pytest.skip("about the real one")
    start(client, "local")
    say(client, "one")
    monkeypatch.setattr(Model, "used", 31000)   # of 32768
    send(client, "two")
    c = until(lambda: (c := idle(client)) and texts(c, "note") and c)
    assert "summarized" in texts(c, "note")[0]
    assert "three" in texts(say(client, "three"), "assistant")[-1]


def test_it_comes_back_with_the_same_conversation(live):
    d, client = live
    start(client, "local")
    say(client, "remember 4711")
    servers()[0].kill()
    c = until(lambda: texts(c := chat(client), "note") and c["status"] == "idle" and c)
    assert "started again" in texts(c, "note")[0]
    c = say(client, "after a crash")
    where, now = turns.folder(c["claude_id"]) / "history.jsonl", c["claude_id"]
    assert len(set(re.findall(r"ses_\w+", where.read_text()))) == 1
    # OpenCode doesn't know the conversation any more: Sidus tells it what was said
    where.write_text(re.sub(r"ses_\w+", "ses_000000000000AAAAAAAAAAAAAA", where.read_text()))
    options = pmapi.runner().restore_options({"claude_id": now, "name": "pm"})
    tmux.stop("pm")
    tmux.new_session(str(WORKSPACE), **options)
    idle(client)
    c = say(client, "and after losing it")
    assert c["claude_id"] == now and texts(c, "user") == ["remember 4711", "after a crash", "and after losing it"]
    if client.real:
        assert "4711" in json.dumps(Model.asked[-1]["messages"]) and "\nYou: " in json.dumps(Model.asked[-1]["messages"]).replace("\\n", "\n")


def test_attached_files_go_along(live):
    d, client = live
    start(client, "local")
    from sidus.chat import uploads_dir
    folder = uploads_dir()
    for name, data in (("list.txt", b"milk and eggs"), ("a b.png", PNG), ("x.zip", b"PK\0\0")):
        with open(f"{folder}/{name}", "wb") as f:
            f.write(data)
    (WORKSPACE / "private.txt").write_text("not attached")
    c = say(client, f'look @{folder}/list.txt @"{folder}/a b.png" @{folder}/x.zip @{WORKSPACE}/private.txt')
    if not client.real:
        assert texts(c, "assistant")[-1].endswith("FILE list.txt FILE a b.png")
        return
    sent = json.dumps(Model.asked[-1]["messages"])
    assert "milk and eggs" in sent and "data:image/png;base64" in sent and "not attached" not in sent


def test_the_real_opencode_gets_what_it_needs(live):
    d, client = live
    if not client.real:
        pytest.skip("about the real one")
    start(client, "local")
    say(client, "hello")
    first = Model.asked[0]
    names = {t["function"]["name"] for t in first["tools"]}
    assert {"sidus_delegate", "sidus_write_handoff", "question", "read"} <= names and not names & {"bash", "write", "edit"}
    size = len(json.dumps(first)) // 3   # tokens, counted high
    print("tokens at the start, about", size)
    assert size < ollama.MIN_CONTEXT - 8192, size
    assert first["max_tokens"] == 8192 and "the question tool" in json.dumps(first["messages"][0])


# ---------- the context size ----------

@pytest.mark.parametrize("kind, n_ctx, loaded, size", [("ollama", 32768, None, 32768), ("ollama", 65536, 4096, 4096), ("ollama", None, 40960, 40960),
                                                       ("ollama", None, None, None), ("llamacpp", 8192, None, 8192), ("llamacpp", 65536, None, 65536)])
def test_the_context_size_is_checked(world, model, monkeypatch, kind, n_ctx, loaded, size):  # noqa: F811
    d, client = world
    monkeypatch.setattr(ollama, "servers", lambda: [{"id": "srv", "name": "Box", "kind": kind, "url": model}])
    monkeypatch.setattr(Model, "n_ctx", n_ctx)
    monkeypatch.setattr(Model, "loaded", loaded)
    view = client.post("/api/pm/backer", json={"adapter": "local", **PICKS["local"]}).json()
    if size and size < ollama.MIN_CONTEXT:
        assert f"context of {size:,} tokens" in view["problem"] and ("num_ctx 32768" if kind == "ollama" else "-c 65536") in view["problem"]
        r = client.post("/api/pm/session")
        assert r.status_code == 400 and "needs at least 32,768" in r.json()["detail"]
        return
    assert view["problem"] is None and bool(view["warning"]) is (size is None)
    cfg = json.loads(open(pmrunner.pm_session_kwargs(d, pmapi.agents_dir())["extra_env"]["OPENCODE_CONFIG"]).read())
    m = cfg["provider"]["local"]["models"][PICKS["local"]["model"]]
    assert m["limit"] == {"context": size or 32768, "output": 8192} and "image" in m["modalities"]["input"]


def test_a_model_without_tools_is_pointed_out(world, model, monkeypatch):  # noqa: F811
    d, client = world
    monkeypatch.setattr(ollama, "servers", lambda: [{"id": "srv", "name": "Box", "kind": "ollama", "url": model}])
    monkeypatch.setattr(Model, "can", ["completion"])
    assert "can't call tools" in client.post("/api/pm/backer", json={"adapter": "local", **PICKS["local"]}).json()["warning"]


# ---------- the authority at setup ----------

def test_the_authority_is_picked_at_setup(world, anon):  # noqa: F811
    d, client = world
    pick = {"adapter": "local", **PICKS["local"], "team": True}
    assert client.post("/api/pm/backer", json=pick).json()["limited"] is True
    assert anon.post("/api/pm/backer", json={**pick, "same_authority": True}).status_code == 401 and authority.limited(d)
    assert client.post("/api/pm/backer", json={**pick, "same_authority": True}).json()["same_authority"] is True
    assert client.post("/api/pm/backer", json=pick).json()["limited"] is False   # the same again leaves it
    # Another model only gets it when the owner says so again
    assert client.post("/api/pm/backer", json={**pick, "adapter": "openrouter", "model": "x/y"}).json()["limited"] is True
    assert client.post("/api/pm/backer", json={**pick, "same_authority": True}).json()["limited"] is False
    assert client.post("/api/pm/backer", json={**pick, "same_authority": False}).json()["limited"] is True
    client.post("/api/pm/backer", json={"adapter": "codex", "same_authority": True})   # nothing to lift there
    assert not policy.get_settings(d)["pm_same_authority"]


# ---------- the script in the tab ----------

def screen(tmp_path, **conf):
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf/system.md").write_text("")
    (tmp_path / "conf/run.json").write_text(json.dumps({"label": "Local", "cwd": str(tmp_path), "uploads": str(tmp_path), "asks": str(tmp_path), **conf}))
    s = opencode_run.Live(opencode_run.turn_run.Chat(tmp_path))
    s.chat.session = "ses_1"
    return s


def test_retries_are_told_once_and_given_up(tmp_path, monkeypatch):
    s, stopped = screen(tmp_path), []
    monkeypatch.setattr(s, "stop", lambda: stopped.append(1))
    for n in range(1, 8):
        s.event({"type": "session.status", "properties": {"sessionID": "ses_1", "status": {"type": "retry", "attempt": n, "message": "Rate limited"}}})
    assert stopped == [1] and (tmp_path / "history.jsonl").read_text().count("Rate limited") == 1


def test_a_new_message_is_not_interrupted_too(tmp_path, monkeypatch):
    """Else its reply is marked Interrupted, and the watchdog for a silent model stays off."""
    s = screen(tmp_path)
    s.server = SimpleNamespace(call=lambda *a: {})
    s.turn("one")
    s.stop()
    s.turn("two")
    assert s.busy and not s.interrupted
    s.finish()
    log = [json.loads(x) for x in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [x["text"] for x in log if x["role"] in ("user", "note")] == ["one", "Interrupted", "two", "Local ended without a reply."]


def test_only_its_own_words_are_shown(tmp_path):
    s = screen(tmp_path)

    def says(session, mid, **info):
        s.event({"type": "message.updated", "properties": {"sessionID": session, "info": {"id": mid, "role": "assistant", **info}}})
        s.event({"type": "message.part.updated", "properties": {"sessionID": session, "part": {
            "id": "p" + mid, "messageID": mid, "type": "text", "text": mid, "time": {"end": 1}}}})
    says("ses_1", "mine")
    says("ses_1", "summary", summary=True)
    says("ses_2", "subagent")
    s.event({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
    log = [json.loads(x) for x in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [x["text"] for x in log if x["role"] == "assistant"] == ["mine"] and "summarized" in log[-1]["text"]


def test_every_adapter_names_its_script():
    assert adapters.get("local").pm_script == adapters.get("openrouter").pm_script == opencode_run.__file__
    assert adapters.get("gemini").pm_script == turn_run.__file__
