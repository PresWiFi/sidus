"""The project manager on platforms other than Claude Code: started through the web API in a real tmux, with stand-ins for
the CLIs. A stand-in does what its real one does as far as Sidus sees it: arguments, files, output, MCP calls."""
import json
import os
import shutil
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus import tmux
from sidus.config import settings
from sidus.pm import adapters, api as pmapi, authority, backer, manager_box, policy, runner as pmrunner, sandbox, turns
from sidus.providers import codex, gemini, ollama
from test_pm_gemini import BWRAP, script, team, until  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_pm_sandbox import on  # noqa: F401

# A message "TOOL name {json}" makes it call that tool, and a request for a handoff note makes it write one.
FAKE = '''#!{python}
import json, os, re, subprocess, sys, time, uuid
from pathlib import Path
args, name = sys.argv[1:], Path(sys.argv[0]).name
with open({seen!r} if os.path.isdir(os.path.dirname({seen!r})) else "/dev/null", "a") as f:
    f.write(json.dumps({{"cli": name, "args": args, "env": dict(os.environ), "home": sorted(os.listdir(Path.home()))}}) + "\\n")

def tool(server, name, arguments):
    p = subprocess.Popen([server["command"], *server["args"]], env={{**os.environ, **server["env"]}}, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    def ask(i, method, **params):
        p.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": i, "method": method, "params": params}}) + "\\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())["result"]
    ask(1, "initialize")
    out = ask(2, "tools/call", name=name, arguments=arguments)["content"][0]["text"]
    p.kill()
    return out

def turn(message, server):
    """(tool name, arguments, result) or None, and the reply."""
    if "write_handoff" in message and "This chat is ending" in message:
        return ("write_handoff", {{"text": "Handoff: remember the blue door."}}), "Handoff written."
    if m := re.search(r"TOOL (\\w+) (.*)$", message, re.S):
        return (m[1].removeprefix("sidus_"), json.loads(m[2])), "Done."
    return None, "You said: " + message[-200:]

if name == "codex":
    conf = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-c")
    sidus = {{"command": json.loads(conf["mcp_servers.sidus.command"]), "args": json.loads(conf["mcp_servers.sidus.args"]),
             "env": {{k.rsplit(".", 1)[1]: json.loads(v) for k, v in conf.items() if ".sidus.env." in k}}}}
    home = Path(os.environ["CODEX_HOME"])
    if not (home / "auth.json").is_file():
        sys.exit("not signed in")
    log, sid = None, args[args.index("--") + 1] if args[0] == "resume" else ""
    if sid:
        log = open(next((home / "sessions").rglob(f"rollout-*{{sid}}.jsonl")), "a")
    def put(kind, **payload):
        log.write(json.dumps({{"type": kind, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "payload": payload}}) + "\\n")
        log.flush()
    print("\\x1b[?2004hcodex", flush=True)
    for line in sys.stdin:
        line = re.sub(r"\\x1b\\[20[01]~", "", line).strip()
        if not line:
            continue
        if not log:
            ms = int(time.time() * 1000)
            sid = f"{{ms >> 16:08x}}-{{ms & 0xffff:04x}}-7000-8000-{{uuid.uuid4().hex[:12]}}"
            folder = home / "sessions/2026/12/27"
            folder.mkdir(parents=True, exist_ok=True)
            log = open(folder / f"rollout-2026-12-27T10-00-00-{{sid}}.jsonl", "a")
            put("session_meta", id=sid, cwd=os.getcwd())
        put("event_msg", type="task_started")
        put("response_item", type="message", role="user", content=[{{"text": line}}])
        call, reply = turn(line, sidus)
        if call:
            put("response_item", type="function_call", name="mcp__sidus__" + call[0], arguments=json.dumps(call[1]), call_id="c")
            put("response_item", type="function_call_output", call_id="c", output=tool(sidus, *call))
        put("response_item", type="message", role="assistant", content=[{{"text": reply}}])
        put("event_msg", type="token_count", info={{"total_token_usage": {{"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
                                                  "last_token_usage": {{"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}}})
        put("event_msg", type="task_complete")
elif name == "opencode":
    import base64, queue, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    assert args == ["serve", "--hostname", "127.0.0.1", "--port", "0"]
    conf, may = json.loads(Path(os.environ["OPENCODE_CONFIG"]).read_text()), json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])["permission"]
    s = conf["mcp"]["sidus"]
    sidus = {{"command": s["command"][0], "args": s["command"][1:], "env": s["environment"]}}
    kept = Path(os.environ["OPENCODE_CONFIG"]).parents[1] / "fake-sessions"   # the ids it knows
    auth = "Basic " + base64.b64encode(("opencode:" + os.environ["OPENCODE_SERVER_PASSWORD"]).encode()).decode()
    listeners, waiting, given, aborted = [], queue.Queue(), {{}}, threading.Event()
    state = {{"busy": False}}
    def event(type, **p):
        for q in listeners:
            q.put({{"type": type, "properties": p}})
    def new(kind):
        return kind + "_" + uuid.uuid4().hex
    def ask(kind, sid, **p):
        i = new(kind)
        given[i] = queue.Queue()
        event(kind + ".asked", id=i, sessionID=sid, **p)
        return given[i].get()
    def work():
        while True:
            sid, message = waiting.get()
            event("session.status", sessionID=sid, status={{"type": "busy"}})
            aborted.clear()
            mid = new("msg")
            event("message.updated", sessionID=sid, info={{"id": mid, "role": "assistant"}})
            def part(**p):
                event("message.part.updated", sessionID=sid, part={{"id": new("prt"), "messageID": mid, **p}})
            def used(tool, given, **state):
                part(type="tool", tool=tool, state={{"input": given, **state}})
            call, reply = turn(message, None)
            if call and call[0] == "question":
                a = ask("question", sid, questions=call[1]["questions"])
                used("question", call[1], status="completed", output=str(a["answers"]), metadata=a)
                reply = "You said: " + str(a["answers"])
            elif call and call[0] in ("bash", "write", "task"):
                name = {{"write": "edit"}}.get(call[0], call[0])
                rule = may.get(name, may["*"])
                a = ask("permission", sid, permission=name, patterns=["x"], always=["*"],
                        metadata={{"filepath": call[1].get("filePath"), "diff": call[1].get("content")}}) if rule == "ask" else {{}}
                if rule == "deny" or a.get("reply") == "reject":
                    used(call[0], call[1], status="error", error="refused " + a.get("message", ""))
                else:
                    if name == "edit":
                        Path(call[1]["filePath"]).write_text(call[1]["content"])
                    else:
                        subprocess.run(["bash", "-c", call[1]["command"]])
                    used(call[0], call[1], status="completed", output="ok")
            elif call:
                used(call[0], call[1], status="completed", output=tool(sidus, call[0].removeprefix("sidus_"), call[1]))
            if "slow" in message and aborted.wait(3):
                event("session.error", sessionID=sid, error={{"name": "MessageAbortedError", "data": {{"message": "Aborted"}}}})
            else:
                part(type="text", text=reply, time={{"start": 1, "end": 2}})
            part(type="step-finish", tokens={{"input": 10, "output": 5, "reasoning": 0, "cache": {{"read": 0, "write": 0}}}}, cost=0.01)
            state["busy"] = not waiting.empty()
            if waiting.empty():
                event("session.status", sessionID=sid, status={{"type": "idle"}})
    class Api(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def answer(self, body, code=200):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            assert self.headers["authorization"] == auth
            if self.path == "/event":
                self.send_response(200)
                self.end_headers()
                q = queue.Queue()
                listeners.append(q)
                while True:
                    self.wfile.write(b"data: " + json.dumps(q.get()).encode() + b"\\n\\n")
                    self.wfile.flush()
            known = kept.read_text().split() if kept.exists() else []
            if self.path == "/session/status":
                self.answer({{i: {{"type": "busy"}} for i in known}} if state["busy"] else {{}})
        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            assert body["permission"]
            known = kept.read_text().split() if kept.exists() else []
            self.answer({{}}, 200 if self.path.split("/")[2] in known else 404)
        def do_POST(self):
            assert self.headers["authorization"] == auth
            body = json.loads(self.rfile.read(int(self.headers["content-length"] or 0)) or b"null")
            at = self.path.split("/")
            if self.path == "/session":
                sid = new("ses")
                with open(kept, "a") as f:
                    f.write(sid + "\\n")
                return self.answer({{"id": sid}})
            if at[1] in ("question", "permission"):
                given[at[2]].put(body)
                event(at[1] + ".replied", sessionID="x", requestID=at[2])
            elif at[3] == "abort":
                aborted.set()
            elif not kept.exists() or at[2] not in kept.read_text().split():
                return self.answer({{"data": {{"message": "Session not found"}}}}, 404)
            else:
                state["busy"] = True
                waiting.put((at[2], body["parts"][0]["text"] + "".join(" FILE " + p["filename"] for p in body["parts"][1:])))
            self.answer(True)
    threading.Thread(target=work, daemon=True).start()
    api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    print(f"opencode server listening on http://127.0.0.1:{{api.server_port}}", flush=True)
    api.serve_forever()
else:
    if args == ["login", "--status"]:
        sys.exit(0)
    home = Path.home() / ".gemini"
    sidus = json.loads((home / "config/mcp_config.json").read_text())["mcpServers"]["sidus"]
    assert (home / "antigravity-cli/antigravity-oauth-token-unified").is_file()
    def event(kind, **body):
        print(json.dumps({{"event": kind, kind: body}}), flush=True)
    prompt = args[args.index("-p") + 1]
    call, reply = turn(prompt.split("answer now\\n\\n")[-1].split("\\n\\n---\\n\\n")[-1], None)
    if call:
        out = tool(sidus, *call)
        event("step_update", state="DONE", step_type="tool", tool_name="sidus/" + call[0], tool_info={{"parameters": call[1], "output": out}})
    event("step_update", state="DONE", step_type="agent_response", text_delta=reply, usage={{"input_tokens": 10, "output_tokens": 5}})
    event("result", status="SUCCESS", response=reply, usage={{"input_tokens": 10, "output_tokens": 5}})
'''
# As in test_pm_gemini, where bubblewrap can't run: links instead of mounts, for every platform.
STAND_IN = BWRAP.replace('inner + "/.gemini"', 'inner + "/"').replace("        if os.path.lexists(at):", """        os.makedirs(os.path.dirname(at), exist_ok=True)
        if os.path.lexists(at):""").replace('os.environ["HOME"] = home', """os.environ.update({{k: home + v[len(inner):] for k, v in os.environ.items() if v.startswith(inner + "/.codex")}})
os.environ["HOME"] = home""")
PICKS = {"codex": {}, "gemini": {}, "local": {"model": "qwen3.5:9b-32k", "server": "srv"},
         "openrouter": {"model": "deepseek/deepseek-v4.1-flash"}}


@pytest.fixture
def world(team, tmp_path, monkeypatch, client):  # noqa: F811
    """Sidus on a machine where Claude Code never signed in. Every fake CLI logs how it was started."""
    d, _ = team
    if os.environ.get("SIDUS_BWRAP") == str(tmp_path / "bwrap"):
        script(tmp_path / "bwrap", STAND_IN)
    # memory/ is one of the few folders the project manager's sandbox can write, and the stand-ins write their log there
    seen = WORKSPACE / "memory" / "seen" / tmp_path.name
    seen.mkdir(parents=True)
    fake = {n: str(script(tmp_path / n, FAKE, seen=str(seen / "log"))) for n in ("codex", "opencode", "agy", "claude")}
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "opencode_cmd", fake["opencode"])
    monkeypatch.setattr(settings, "agy_cmd", fake["agy"])
    monkeypatch.setattr(settings, "claude_cmd", fake["claude"])
    monkeypatch.setattr(codex, "binary", lambda: fake["codex"])
    monkeypatch.setattr(settings, "codex_home", tmp_path / "codex-home")
    (tmp_path / "codex-home").mkdir()
    (tmp_path / "codex-home" / "auth.json").write_text("{}")
    monkeypatch.setattr(settings, "gemini_home", tmp_path / "owner" / ".gemini")
    gemini.token_file().parent.mkdir(parents=True)
    gemini.token_file().write_text("GEMINI")
    monkeypatch.setenv("SIDUS_OPENROUTER_KEY", "or-key")
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    server = {"id": "srv", "name": "Box", "url": "http://127.0.0.1:%d" % settings.port, "kind": "ollama"}
    monkeypatch.setattr(ollama, "servers", lambda: [server])
    monkeypatch.setattr(ollama, "probe", lambda *a, **k: {"ok": True, "models": [{"name": "qwen3.5:9b-32k"}]})
    monkeypatch.setattr("sidus.pm.adapters.codex.STARTS", 0.5)
    d.set_meta("paused", True)   # tasks are handed out, not started
    client.seen = lambda: [json.loads(x) for x in (seen / "log").read_text().splitlines()] if (seen / "log").exists() else []
    yield d, client
    shutil.rmtree(seen)


def chat(client):
    return client.get("/api/pm/chat").json()


def idle(client):
    return until(lambda: (c := chat(client))["status"] == "idle" and c)


def say(client, text):
    """Send a message; the chat once the reply is in."""
    n = sum(i["role"] == "assistant" for i in chat(client)["items"])
    r = client.post("/api/pm/send", json={"text": text})
    assert r.status_code == 200, r.text
    return until(lambda: (c := chat(client))["status"] == "idle" and sum(i["role"] == "assistant" for i in c["items"]) > n and c)


def start(client, adapter, **more):
    r = client.post("/api/pm/backer", json={"adapter": adapter, **PICKS[adapter], **more})
    assert r.status_code == 200, r.text
    r2 = client.post("/api/pm/session")
    assert r2.status_code == 200, r2.text
    idle(client)
    return r.json()


def delegate(**more):
    return "TOOL delegate " + json.dumps({"title": "Look", "goal": "Look at it", "folder": str(WORKSPACE), "kind": "read",
                                          "why": "asked", "worker": "engineer", **more})


@pytest.mark.parametrize("boxed", [False, True], ids=["open", "boxed"])
@pytest.mark.parametrize("adapter", list(PICKS))
def test_the_picked_backer_runs_the_project_manager(world, adapter, boxed, monkeypatch):
    if adapter == "gemini" and not boxed:
        pytest.skip("only runs in the sandbox, see test_gemini_turns_the_sandbox_on")
    if boxed and sandbox.problem():
        pytest.skip("bubblewrap can't run here")
    d, client = world
    if boxed:
        policy.set_settings(d, {"manager_sandbox": True})
    view = start(client, adapter, team=True)
    assert view["current"]["adapter"] == adapter and view["problem"] is None

    c = say(client, "hello there")
    assert [i["role"] for i in c["items"]] == ["user", "assistant"] and "hello there" in c["items"][1]["text"]
    assert c["platform"]["id"] == adapter and c["platform"]["tested"] is False and c["sandboxed"] is boxed

    # A Sidus tool, without a prompt, and who decides that the task starts
    d.update_agent("engineer", {"auto": "auto"})
    c = say(client, delegate())
    card = next(i for i in c["items"] if i["role"] == "handoff")
    limited = adapter in ("local", "openrouter")
    assert d.task(card["task"])["proposed"] == int(limited) and c["platform"]["limited"] is limited
    r = pmapi.runner()
    r.tick()
    assert d.task(card["task"])["status"] == ("needs_ok" if limited else "queued")

    # A new chat, with the handoff note the old one saved
    first = c["claude_id"]
    assert client.post("/api/pm/new-chat").status_code == 200
    until(lambda: (r.tick(), not d.get_meta("rotate_now") and not d.get_meta("rotation"))[1])
    assert d.chat(first)["ended"] and "blue door" in Path(d.chat(first)["note"]).read_text()
    c = say(client, "and now")
    assert c["claude_id"] != first and [i["role"] for i in c["items"]] == ["user", "assistant"]
    kw = pmrunner.pm_session_kwargs(d, pmapi.agents_dir())
    assert "blue door" in kw["pm"].system
    past = client.get(f"/api/pm/chats/{first}?platform={adapter}").json()
    assert "hello there" in past["items"][0]["text"] and "blue door" in past["note"]
    r.tick()   # notes the new conversation
    assert client.get("/api/pm/chats").json()["chats"][0]["title"] == "and now"
    assert d.chat(first)["title"] == "hello there"
    assert until(lambda: pmapi._chat_tokens(first)) and client.get("/api/pm/costs").status_code == 200

    # Closed and opened again after a restart, it goes on with the same conversation
    now = c["claude_id"]
    options = r.restore_options({"claude_id": now, "name": "pm"})
    tmux.stop("pm")
    tmux.new_session(str(WORKSPACE), **options)
    idle(client)
    c = say(client, "still there")
    assert c["claude_id"] == now and [i["text"] for i in c["items"] if i["role"] == "user"] == ["and now", "still there"]

    # Nothing of Claude's ran, and nothing of Claude's was passed on
    runs = [x for x in client.seen() if x["args"] != ["login", "--status"]]   # Sidus looks whether agy is signed in
    assert runs and {x["cli"] for x in runs} == {{"codex": "codex", "gemini": "agy"}.get(adapter, "opencode")}
    for x in runs:
        assert not [k for k in x["env"] if "CLAUDE_CODE_OAUTH" in k or k.startswith("ANTHROPIC")]
        if boxed:
            assert ".claude" not in x["home"]


def test_the_starter_team_follows_the_pick(world):
    d, client = world
    d.update_agent("reviewer", {"model": "opus"}, owner=True)   # the owner's own change stays
    client.post("/api/pm/backer", json={"adapter": "local", **PICKS["local"], "team": True})
    for i in ("principal-engineer", "engineer", "refactorer"):
        a = d.agent(i)
        assert (a["adapter"], a["model"], a["server"], a["tier"], a["auto"]) == ("local", "qwen3.5:9b-32k", "srv", "local", "auto")
    assert d.agent("reviewer")["adapter"] == "claude" and d.agent("operator")["adapter"] == "claude"
    client.post("/api/pm/backer", json={"adapter": "codex", "team": True})
    assert (d.agent("engineer")["adapter"], d.agent("engineer")["model"], d.agent("engineer")["auto"]) == ("codex", "", "under")
    client.post("/api/pm/backer", json={"adapter": "claude", "team": True})
    a = d.agent("engineer")
    assert (a["adapter"], a["model"], a["limits"]) == ("claude", "sonnet", "Uses Sonnet on your Claude plan, much lighter than Opus.")
    assert d.agent("refactorer")["adapter"] == "codex" and d.pm()["model"] == "sonnet"


def test_presets_and_hires_use_the_pick(world):
    from sidus.pm import hires
    d, _ = world
    assert hires.tier_option(d, "plan") == "sonnet" and "same" not in hires.options(d)
    backer.pick(d, "openrouter", "x/y")
    config = dict(hires.TEMPLATE)
    hires.set_option(d, config, hires.tier_option(d, "plan"))
    assert (config["adapter"], config["model"], config["tier"]) == ("openrouter", "x/y", "paid") and "same" in hires.options(d)


@pytest.mark.parametrize("body, why", [
    ({"adapter": "local"}, "needs a model"), ({"adapter": "local", "model": "m"}, "needs a model server"),
    ({"adapter": "openrouter"}, "needs a model"), ({"adapter": "nope"}, "Platform must be one of")])
def test_a_pick_that_cant_work_is_refused(world, body, why):
    d, client = world
    r = client.post("/api/pm/backer", json=body)
    assert r.status_code == 400 and why in r.json()["detail"] and d.pm()["adapter"] == "claude"


def test_what_is_missing_is_said_and_nothing_falls_back_to_claude(world, monkeypatch):
    d, client = world
    (settings.codex_home / "auth.json").unlink()
    r = client.post("/api/pm/backer", json={"adapter": "codex"})
    assert "Codex isn't signed in" in r.json()["problem"]
    r = client.post("/api/pm/session")
    assert r.status_code == 400 and "Codex isn't signed in" in r.json()["detail"]
    assert not client.seen() and not tmux.list_sessions()


def test_gemini_turns_the_sandbox_on(world, monkeypatch):
    d, client = world
    checked = []
    monkeypatch.setattr(manager_box, "check", lambda *a: checked.append(1))
    assert client.post("/api/pm/backer", json={"adapter": "gemini"}).status_code == 200
    assert checked and policy.get_settings(d)["manager_sandbox"]
    monkeypatch.setenv("SIDUS_MANAGER_SANDBOX", "off")
    d.update_agent(d.pm()["id"], {"adapter": "claude", "model": "sonnet"}, owner=True)
    r = client.post("/api/pm/backer", json={"adapter": "gemini"})
    assert r.status_code == 400 and "SIDUS_MANAGER_SANDBOX" in r.json()["detail"]


def test_only_the_web_sign_in_picks(world, anon):
    d, _ = world
    assert anon.post("/api/pm/backer", json={"adapter": "codex"}).status_code == 401
    with pytest.raises(ValueError, match="Only the owner"):
        d.update_agent(d.pm()["id"], {"adapter": "codex"})
    assert not {t["name"] for t in server(d).tools()} & {"set_backer", "pick_backer", "set_policy"}


# ---------- switching ----------

def tab(name="pm", platform="claude", status="idle", cid="11111111-1111-4111-8111-111111111111"):
    return {"name": name, "claude_id": cid, "agent": adapters.get(platform).cli, "claude": {"status": status} if status else None,
            "launch": {} if platform == "claude" else {"pm": platform}}


def test_switching_closes_or_hands_over_the_running_chat(world):
    d, _ = world
    stopped = []
    d.update_agent(d.pm()["id"], {"adapter": "codex"}, owner=True)
    backer.switch(d, [tab()], stopped.append)
    assert not stopped and d.get_meta("rotate_now")   # Claude can still write its note
    d.set_meta("rotate_now", None)
    backer.switch(d, [tab(status=None)], stopped.append)   # at Claude's sign-in screen
    assert stopped == ["pm"] and not d.get_meta("rotate_now")
    stopped.clear()
    d.chat_seen("22222222-2222-4222-8222-222222222222", platform="local")
    backer.switch(d, [tab(platform="local", cid="22222222-2222-4222-8222-222222222222"), tab("hg-old", "local"), tab("hg-mine"),
                      tab("other", "codex")], stopped.append)
    assert stopped == ["pm", "hg-old"]   # its token would decide from now on
    assert d.chat("22222222-2222-4222-8222-222222222222")["ended"]


@pytest.mark.parametrize("adapter, change", [("codex", {"model": "other"}), ("local", {"model": "other"}),
                                             ("local", {"server": "srv2"})])
def test_a_new_model_or_server_restarts_the_running_chat(world, adapter, change, monkeypatch):
    d, client = world
    servers = [{**ollama.servers()[0], "id": i} for i in ("srv", "srv2")]
    monkeypatch.setattr(ollama, "servers", lambda: servers)
    monkeypatch.setattr(ollama, "probe", lambda *a, **k: {"ok": True, "models": [{"name": PICKS["local"]["model"]}, {"name": "other"}]})
    start(client, adapter)
    say(client, "hello there")
    old = next(t["claude_id"] for t in tmux.list_sessions() if t["name"] == "pm")
    d.chat_seen(old, platform=adapter)
    backer.pick(d, adapter, **{k: PICKS[adapter].get(k, "") for k in ("model", "server")})   # the same again
    assert not d.get_meta("rotate_now") and any(t["name"] == "pm" for t in tmux.list_sessions())
    new = {**PICKS[adapter], **change}
    assert client.post("/api/pm/backer", json={"adapter": adapter, **new}).status_code == 200
    if adapters.get(adapter).pm_proposes:   # closed at once; opening the chat starts it on the new one
        assert not any(t["name"] == "pm" for t in tmux.list_sessions()) and d.chat(old)["ended"]
    else:
        assert d.get_meta("rotate_now")     # it writes its handoff note first


# ---------- authority ----------

def server(d, **more):
    from sidus.pm.mcp import Server
    return Server("manager", d, **{"manager": "pm", "pm_chat": True, "workspaces": [str(WORKSPACE)], **more})


def on_platform(d, adapter):
    d.update_agent(d.pm()["id"], {"adapter": adapter, **PICKS.get(adapter, {})}, owner=True)


@pytest.mark.parametrize("adapter", ["claude", "codex", "gemini"])
def test_plans_follow_the_same_rules_as_claude(world, adapter):
    d, _ = world
    on_platform(d, adapter)
    policy.set_settings(d, {"pm_team": True, "pm_hires": True})
    s = server(d)
    assert not s.limited and {"cancel", "add_worker", "delegate"} <= {t["name"] for t in s.tools()}
    d.update_agent("engineer", {"auto": "auto"})
    s.call("delegate", {"title": "t", "goal": "g", "folder": str(WORKSPACE), "kind": "read", "why": "w", "worker": "engineer"})
    assert not d.tasks()[0]["proposed"]
    # Only the handoff tool differs
    names = lambda: {t["name"] for t in server(d).tools()}  # noqa: E731
    mine = names()
    on_platform(d, "claude")
    assert mine - names() == (set() if adapter == "claude" else {"write_handoff"}) and not names() - mine


@pytest.mark.parametrize("adapter", ["local", "openrouter"])
def test_other_models_only_propose(world, adapter, monkeypatch):
    d, client = world
    on_platform(d, adapter)
    d.update_agent("engineer", {"auto": "auto"})
    policy.set_settings(d, {"pm_team": True, "pm_hires": True, "deploy_direct": True, "auto_merge": True})
    work = {"title": "t", "goal": "g", "folder": str(WORKSPACE), "kind": "read", "why": "w", "worker": "engineer"}
    for s in (server(d), server(d, manager="someone-else"), server(d, pm_chat=False)):   # the token counts, not the name
        assert s.limited and not {t["name"] for t in s.tools()} & authority.DECIDES
        for name in authority.DECIDES:
            with pytest.raises(ValueError, match="only proposes"):
                s.call(name, {})
        s.call("delegate", dict(work))
        assert d.tasks()[0]["proposed"]
    assert not server(d, manager="mine", pm_chat=False).limited   # another session the owner connected
    with pytest.raises(ValueError, match="only ask the owner"):
        server(d).call("ask_member", {"to": "engineer", "question": "Is it done?"})
    with pytest.raises(ValueError, match="can't decide hire"):
        server(d).call("review_hire", {"id": 1, "verdict": "decline", "notes": "no"})

    from sidus.pm import deploy_request
    monkeypatch.setattr(deploy_request, "start", lambda *a: pytest.fail("deployed without the owner"))
    asked = {"version": "1", "commit": "a" * 40, "live_version": "0"}
    monkeypatch.setattr(deploy_request, "request", lambda *a, **k: asked)
    assert "owner has been asked" in server(d, runner=lambda: None).call("request_deploy", {"note": "x"})

    # Switching later, or allowing more later, starts nothing that was only proposed
    on_platform(d, "claude")
    pmapi.runner().tick()
    assert {t["status"] for t in d.tasks()} == {"needs_ok"}
    prompt = pmrunner.pm_session_kwargs(d, pmapi.agents_dir())["extra_args"][-1]
    assert authority.PROMPT not in prompt


def test_a_proposed_merge_waits_for_the_owner(world, monkeypatch):
    d, _ = world
    t = d.create_task("t", "g", "engineer", str(WORKSPACE), kind="read")
    d.set_task(t["id"], status="done", repo=str(WORKSPACE), branch="sidus/x", base_branch="main")
    monkeypatch.setattr(policy, "_discarded_in", lambda d, t: [])
    monkeypatch.setattr(policy, "is_sidus", lambda *a: False)
    monkeypatch.setattr(policy.worktrees, "built_on", lambda *a: False)
    on_platform(d, "local")
    s = server(d)
    monkeypatch.setattr(s, "_can_propose", lambda t: None)
    s._propose(t, "good")
    on_platform(d, "claude")
    t = d.task(t["id"])
    assert t["proposed"] and any("only proposes" in x for x in policy.reasons(pmapi.runner(), t))
    s._propose(t, "good")   # Claude looked at it again
    assert not any("only proposes" in x for x in policy.reasons(pmapi.runner(), d.task(t["id"])))


def test_same_authority_is_the_owners_and_ends_with_a_new_pick(world, anon):
    d, client = world
    on_platform(d, "local")
    assert anon.put("/api/pm/policy", json={"pm_same_authority": True}).status_code == 401 and authority.limited(d)
    assert client.put("/api/pm/policy", json={"pm_same_authority": True}).status_code == 200
    s = server(d)
    assert not s.limited and "cancel" in {t["name"] for t in s.tools()}
    d.update_agent(d.pm()["id"], {"nick": "Nova"}, owner=True)
    assert not authority.limited(d)
    d.update_agent(d.pm()["id"], {"model": "gemma4:12b-32k"}, owner=True)
    assert authority.limited(d) and not policy.get_settings(d)["pm_same_authority"]


def test_the_prompt_says_what_it_may_do(world):
    d, _ = world
    policy.set_settings(d, {"pm_team": True, "pm_approves": True, "deploy_direct": True})
    on_platform(d, "openrouter")
    kw = pmrunner.pm_session_kwargs(d, pmapi.agents_dir())
    text = kw["pm"].system
    assert authority.PROMPT in text and pmrunner.CANT_WRITE in text and "write_handoff" in text
    assert "deploy without a click" not in text and pmrunner.PM_TEAM not in text and pmrunner.PM_MAY_APPROVE not in text
    assert "or-key" not in json.dumps(kw["extra_args"] if "extra_args" in kw else []) and kw["extra_env"]["OPENROUTER_API_KEY"] == "or-key"
    assert json.loads(kw["extra_env"]["OPENCODE_CONFIG_CONTENT"])["permission"]["*"] == "deny"
    assert "or-key" not in Path(kw["extra_env"]["OPENCODE_CONFIG"]).read_text()


def test_the_handoff_note_is_only_written_when_asked(world, tmp_path):
    d, _ = world
    on_platform(d, "codex")
    with pytest.raises(ValueError, match="hasn't asked"):
        server(d).call("write_handoff", {"text": "x"})
    target = tmp_path / "secret"
    target.write_text("keep")
    link = tmp_path / "note.md"
    link.symlink_to(target)
    d.set_meta("rotation", {"path": str(link), "since": 0, "platform": "codex"})
    on_platform(d, "claude")   # picked while the Codex chat still writes its note
    with pytest.raises(ValueError, match="already written"):
        server(d).call("write_handoff", {"text": "x"})
    assert target.read_text() == "keep"


def test_logs_the_sandbox_wrote_are_read_with_care(world):
    d, _ = world
    where = turns.folder("33333333-3333-4333-8333-333333333333")
    where.mkdir(parents=True)
    (where / "history.jsonl").write_text('[1]\n{"role": "user", "text": 5}\n{"role": "usage", "tokens": -4, "cost_usd": "x"}\nnope\n'
                                         '{"role": "tool", "name": null}\n{"role": "assistant", "text": "ok"}\n')
    assert [i["role"] for i in turns.items(where.name, 50)] == ["user", "tool", "assistant"] and turns.usage(where.name) is None
    (where / "history.jsonl").unlink()
    (where / "history.jsonl").symlink_to("/etc/passwd")
    assert turns.items(where.name, 50) == [] and turns.folder("../../x") is None
