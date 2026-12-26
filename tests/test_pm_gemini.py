"""Gemini workers, with a stand-in for Google's Antigravity CLI."""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from conftest import WORKSPACE
from sidus import tmux
from sidus.app import app
from sidus.config import settings
from sidus.pm import adapters, api as pmapi, db as pmdb, gemini_run, manager_box, routing, runner as pmrunner, sandbox
from sidus.providers import gemini
from test_pm_runner import env  # noqa: F401
from test_pm_sandbox import on, real, run  # noqa: F401

TOKEN = "GEMINI-SECRET"

# Signed in unless SIGNED_OUT is there. For a task it does what a model would: starts the MCP server from its config and
# calls finish.
AGY = """#!{python}
import json, os, subprocess, sys
from pathlib import Path
args, home = sys.argv[1:], Path.home() / ".gemini"
if args == ["login", "--status"]:
    sys.exit(int(os.path.exists({signed_out!r})))
def event(kind, **body):
    print(json.dumps({{"event": kind, kind: body}}), flush=True)
if not (home / "antigravity-cli/antigravity-oauth-token-unified").is_file():
    sys.exit("authentication required")
if "--fail" in args[args.index("-p") + 1]:
    event("result", status="ERROR", error="quota exceeded for this model")
    sys.exit(1)
sidus = json.loads((home / "config/mcp_config.json").read_text())["mcpServers"]["sidus"]
mcp = subprocess.Popen([sidus["command"], *sidus["args"]], env={{**os.environ, **sidus["env"]}}, stdin=subprocess.PIPE,
                       stdout=subprocess.PIPE, text=True)
def call(i, method, **params):
    mcp.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": i, "method": method, "params": params}}) + "\\n")
    mcp.stdin.flush()
    return json.loads(mcp.stdout.readline())["result"]
event("init", cwd=os.getcwd())
call(1, "initialize")
tools = [t["name"] for t in call(2, "tools/list")["tools"]]
event("step_update", state="DONE", step_type="agent_response", text_delta="Looking.", usage={{"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 900}})
said = {{"args": args, "env": sorted(os.environ), "tools": tools}}
call(3, "tools/call", name="finish", arguments={{"summary": json.dumps(said)}})
event("step_update", state="DONE", step_type="tool", tool_name="finish", tool_info={{"parameters": {{"summary": "x"}}}})
event("result", status="SUCCESS", response="Looking.", usage={{"input_tokens": 120, "output_tokens": 10}})
"""

# Where bubblewrap can't run: links instead of mounts, so it isolates nothing. It only shows that the pieces fit.
BWRAP = """#!{python}
import os, sys
args = sys.argv[1:]
if "--" not in args:
    sys.exit(0)
i = args.index("--")
box, command = args[:i], args[i + 1:]
binds = [(box[n + 1], box[n + 2]) for n, a in enumerate(box) if a in ("--bind", "--ro-bind")]
inner = os.environ["HOME"]
home = next(src for src, dst in binds if dst == inner)
for src, dst in binds:
    if dst.startswith(inner + "/.gemini"):
        at = home + dst[len(inner):]
        if os.path.lexists(at):
            os.unlink(at)
        os.symlink(src, at)
os.environ["HOME"] = home
os.chdir(box[box.index("--chdir") + 1])
os.execvp(command[0], command)
"""


def script(path, text, **fill):
    path.write_text(text.format(python=sys.executable, **fill))
    path.chmod(0o755)
    return path


@pytest.fixture
def agy(tmp_path, monkeypatch):
    """An installed, signed-in agy. Returns the file that signs it out."""
    out = tmp_path / "signed-out"
    monkeypatch.setattr(settings, "agy_cmd", str(script(tmp_path / "agy", AGY, signed_out=str(out))))
    monkeypatch.setattr(settings, "gemini_home", tmp_path / "owner" / ".gemini")
    gemini.token_file().parent.mkdir(parents=True)
    gemini.token_file().write_text(TOKEN)
    return out


@pytest.fixture
def works(on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sandbox, "_ok", True)


def add(d, **fields):
    return d.add_agent("gem", {"nick": "Gem", "adapter": "gemini", "auto": "auto", **fields})


def until(fn, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := fn():
            return v
        time.sleep(0.1)
    raise AssertionError("timed out")


@pytest.fixture
def team(tmp_path, monkeypatch, on):  # noqa: F811
    """Sidus answering on a port, and a runner that opens real tabs. loop: uvicorn's own choice would stay for other tests."""
    if not shutil.which("tmux"):
        pytest.skip("tmux isn't installed")
    if sandbox.problem():
        monkeypatch.setenv("SIDUS_BWRAP", str(script(tmp_path / "bwrap", BWRAP)))
    (tmp_path / "data").mkdir()
    d = pmdb.DB(tmp_path / "data" / "pm.db")
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setattr(pmapi, "_runner", None)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(settings, "host", "127.0.0.1")
    monkeypatch.setattr(settings, "port", port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off", loop="asyncio"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started)
    yield d, pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", timeout=lambda: 600)
    server.should_exit = True
    thread.join(5)
    tmux.run("kill-server", check=False)


def test_runs_a_task_and_calls_finish(team, agy):
    d, r = team
    add(d, model="gemini-helium-high")
    t = d.create_task("Look", "Look around.", "gem", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] in ("running", "done"), d.task(t["id"])["result"]
    until(lambda: d.task(t["id"])["status"] == "done")
    said = json.loads(d.task(t["id"])["result"])
    args = said["args"]
    prompt = args[args.index("-p") + 1]
    assert "# Gem" in prompt and "Look around." in prompt and "{" not in prompt[:1]
    assert args[args.index("--model") + 1] == "gemini-helium-high" and args[args.index("--output-format") + 1] == "stream-json"
    assert {"--no-server", "--dangerously-skip-permissions"} <= set(args)
    assert "finish" in said["tools"] and "AGY_CLI_DISABLE_AUTO_UPDATE" in said["env"]
    assert not {"SIDUS_TOKEN", "SIDUS_PASSWORD", "CLAUDE_CONFIG_DIR"} & set(said["env"])
    name = d.task(t["id"])["session"]
    tab = until(lambda: next((s for s in tmux.list_sessions() if s["name"] == name and s["exit"] is not None), None))
    assert tab["exit"] == 0 and tab["claude"] is None
    screen = tmux.capture(name)
    assert "Looking." in screen and "> finish" in screen and "Look around." not in screen
    assert r.used(d.task(t["id"])) == {"tokens": 130, "cost_usd": None}
    assert gemini.token_file().read_text() == TOKEN


def test_a_limit_moves_the_task_on(team, agy):
    d, r = team
    add(d, fallback=["engineer"])
    t = d.create_task("Look", "--fail", "gem", str(WORKSPACE))
    r.tick()
    name = d.task(t["id"])["session"]
    until(lambda: any(s["name"] == name and s["exit"] == 1 for s in tmux.list_sessions()))
    a = adapters.get("gemini")
    assert a.trouble(tmux.capture(name), "exited") == "Gemini: agy stopped: quota exceeded for this model"
    r.tick(now=time.time() + 15)
    got = d.task(t["id"])
    assert got["agent"] == "engineer" and "quota exceeded" in got["attempts"][0]["why"]
    assert routing.unavailable(d, d.agent("gem"))   # and nothing new goes there for a while


@pytest.mark.parametrize("break_it,why", [
    (lambda out, mp: mp.setattr(settings, "agy_cmd", "/no/agy"), "isn't installed"),
    (lambda out, mp: out.touch(), "agy login --no-browser"),
    (lambda out, mp: gemini.token_file().unlink(), "isn't signed in|keyring"),
    (lambda out, mp: mp.setenv("SIDUS_SANDBOX", "off"), "need the worker sandbox")], ids=["missing", "signed-out", "keyring", "no-sandbox"])
def test_says_why_it_cannot_start(works, env, agy, monkeypatch, break_it, why):  # noqa: F811
    d, r, fake, pct, notes = env
    add(d)
    break_it(agy, monkeypatch)
    with pytest.raises(ValueError, match=why):
        adapters.get("gemini").check(d.agent("gem"))
    t = d.create_task("T", "t", "gem", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] == "failed" and d.task(t["id"])["result"].startswith("Couldn't start: ") and not fake.started


def test_settings_page(client, agy, monkeypatch):
    got = client.get("/api/providers/gemini")
    assert got.json()["linked"] and TOKEN not in got.text
    agy.touch()
    got = client.get("/api/providers").json()["gemini"]
    assert got["installed"] and not got["linked"] and "agy login" in got["error"]
    monkeypatch.setattr(settings, "agy_cmd", "/no/agy")
    assert not client.get("/api/providers/gemini").json()["installed"]


def outside(box, path):
    """The file that `path` in the box really is, or None: the last mount over it counts."""
    args, found, i = box.args(), None, 0
    path = str(path)
    while i < len(args):
        size = {"--bind": 3, "--ro-bind": 3, "--ro-bind-try": 3, "--tmpfs": 2}.get(args[i], 1)
        if size > 1 and (path + "/").startswith(args[i + size - 1].rstrip("/") + "/"):
            found = args[i + 1] + path[len(args[i + 2]):] if size == 3 else None
        i += size
    return found if found and os.path.exists(found) else None


@pytest.fixture
def logins(tmp_path, monkeypatch, agy):
    """The owner's home folder with every platform's sign-in, all inside a folder that workers get to read."""
    home = tmp_path / "owner"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(settings, "claude_dir", home / ".claude")
    monkeypatch.setattr(settings, "codex_home", home / ".codex")
    files = {"gemini": gemini.token_file(), "claude": home / ".claude" / ".credentials.json", "codex": home / ".codex" / "auth.json"}
    for p in files.values():
        p.parent.mkdir(exist_ok=True, parents=True)
    files["claude"].write_text(json.dumps({"claudeAiOauth": {"accessToken": "CLAUDE-SECRET", "expiresAt": (time.time() + 9e4) * 1000}}))
    files["codex"].write_text("CODEX-SECRET")
    (home / ".gemini" / "GEMINI.md").write_text(TOKEN)
    (home / "plain.txt").write_text("PLAIN")
    for hidden in (".ssh", ".config"):
        (home / hidden).mkdir(parents=True, exist_ok=True)   # the box covers these, and can't create them read-only
    return home, files


def box_for(d, platform, home, tmp_path):
    a = d.add_agent(f"w-{platform}", {"adapter": platform, "folders": [str(home)], "server": "z", "model": "m"})
    t = d.create_task("T", "t", a["id"], str(home))
    box = pmrunner.make_box(t, a, str(home), tmp_path / "data")
    job = adapters.Job(task=t, agent=a, prompt="p", soul="s", soul_path=str(tmp_path / "SOUL.md"), mcp={"command": "sh", "args": [], "env": {}},
                       data_dir=tmp_path / "data", cwd=str(home), box=box)
    adapters.get(platform).furnish(job)
    return box, job


PLATFORMS = ["claude", "codex", "gemini", "local", "openrouter", "opencode"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_each_box_has_only_its_own_sign_in(works, logins, tmp_path, platform):
    home, files = logins
    box, _ = box_for(pmdb.DB(tmp_path / "pm.db"), platform, home, tmp_path)
    assert outside(box, home / "plain.txt")                          # the folder itself is there
    # Claude workers get a token in the environment, never the file.
    assert {k for k, p in files.items() if outside(box, p)} == ({platform} & {"gemini", "codex"})
    assert not outside(box, home / ".gemini" / "GEMINI.md")          # not even a Gemini worker gets the rest
    if platform == "gemini":
        assert outside(box, files["gemini"]) == str(files["gemini"])
        marker = files["gemini"].with_name(files["gemini"].name + "-session")
        marker.touch()
        box, _ = box_for(pmdb.DB(tmp_path / "pm2.db"), platform, home, tmp_path)
        assert outside(box, marker) == str(marker)


@pytest.mark.parametrize("platform", ["claude", "codex", "gemini"])
def test_sign_ins_in_a_real_box(real, logins, tmp_path, platform):  # noqa: F811
    home, files = logins
    (tmp_path / "SOUL.md").touch()
    box, _ = box_for(pmdb.DB(tmp_path / "pm.db"), platform, home, tmp_path)
    out = run(box, f"cat {home}/plain.txt; grep -rhs SECRET {home}/.gemini {home}/.claude {home}/.codex; true")
    assert "PLAIN" in out
    assert {k for k in files if f"{k.upper()}-SECRET" in out} == ({platform} & {"gemini", "codex"})


def test_the_project_managers_box_hides_it(logins, tmp_path):
    assert str(settings.gemini_home) in manager_box.private_paths(pmdb.DB(tmp_path / "pm.db"))


def test_each_task_gets_a_clean_folder(works, logins, tmp_path):
    home, files = logins
    box, job = box_for(pmdb.DB(tmp_path / "pm.db"), "gemini", home, tmp_path)
    config = box.state / "gemini-mcp.json"
    assert config.stat().st_mode & 0o77 == 0 and json.loads(config.read_text())["mcpServers"]["sidus"]["command"] == "sh"
    (box.state / "gemini" / "config" / "hooks.json").write_text("{}")
    (box.home / ".gemini").symlink_to(home)                          # traps left by an earlier task
    adapters.get("gemini").furnish(job)
    assert not (box.home / ".gemini").is_symlink() and not list((box.state / "gemini" / "config").iterdir())
    assert files["gemini"].read_text() == TOKEN


def test_only_as_a_boxed_worker(agy):
    for kw in ({}, {"resume": "x"}):
        with pytest.raises(tmux.TmuxError):
            tmux.new_session(str(WORKSPACE), agent="gemini", **kw)


def test_stream():
    out, counted = io.StringIO(), io.StringIO()
    s = gemini_run.Stream(counted, out)
    step = {"event": "step_update", "step_update": {"state": "DONE", "text_delta": "a\x1b[31mb", "usage": {"input_tokens": 5, "output_tokens": 2}}}
    failed = {"event": "step_update", "step_update": {"state": "DONE", "step_type": "tool", "tool_name": "run_command",
                                                      "tool_info": {"parameters": {"CommandLine": "ls"}, "error": {"message": "no"}}}}
    for e in (step, failed, {"event": "new-kind"}, {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 9, "output_tokens": 2}}}):
        s.line(json.dumps(e) + "\n")
    for bad in ("plain\n", "[1]\n", '{"event": "step_update", "step_update": [1]}\n'):
        s.line(bad)
    assert "\x1b" not in out.getvalue() and '> run_command {"CommandLine": "ls"}' in out.getvalue() and "failed: no" in out.getvalue()
    assert "plain" in out.getvalue() and s.result["status"] == "SUCCESS"
    assert sum(json.loads(x)["tokens"] for x in counted.getvalue().splitlines()) == 11


def test_usage_file_is_not_trusted(tmp_path):
    usage, folder = adapters.get("gemini").usage, tmp_path / "pm" / "tasks" / "task-7" / "gemini"
    task = {"id": 7, "home": str(tmp_path / "worker-homes" / "gem")}
    folder.mkdir(parents=True)
    f = folder / gemini_run.USAGE
    assert usage(task) is None and usage({"id": 7}) is None
    for bad in ("[1]", '{"tokens": "x"}', '{"tokens": 1e999}', "nope", "[" * 100_000):
        f.write_text(bad)
        assert usage(task) is None
    f.unlink()
    f.symlink_to("/etc/passwd")
    assert usage(task) is None


def test_signal_kill_is_not_platform_trouble(tmp_path):
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / gemini_run.PROMPT).write_text("hi", encoding="utf-8")
    killed = script(tmp_path / "agy-killed", "#!{python}\nimport os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    errored = script(tmp_path / "agy-err",
                     "#!{python}\nimport json, sys\n"
                     "print(json.dumps({{'event': 'result', 'result': {{'status': 'ERROR', 'error': 'boom'}}}}), flush=True)\n"
                     "sys.exit(1)\n")
    env = {**os.environ, "HOME": str(tmp_path)}
    p_kill = subprocess.run([sys.executable, gemini_run.__file__, str(killed)], env=env, capture_output=True, text=True)
    assert p_kill.returncode == 137
    assert gemini_run.STOPPED not in p_kill.stdout and "signal 9" in p_kill.stdout
    assert adapters.get("gemini").trouble(p_kill.stdout, "exited") is None

    p_err = subprocess.run([sys.executable, gemini_run.__file__, str(errored)], env=env, capture_output=True, text=True)
    assert p_err.returncode == 1
    assert adapters.get("gemini").trouble(p_err.stdout, "exited") == "Gemini: agy stopped: boom"
