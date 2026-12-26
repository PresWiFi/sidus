import json
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

from conftest import WORKSPACE
from sidus import tmux
from sidus.pm import adapters, api as pmapi, db as pmdb, runner as pmrunner
from sidus.providers import ollama
from test_pm_runner import env  # noqa: F401 - the runner fixture

SERVER = {"id": "z", "name": "ZOMBIE", "url": "http://zombie:11434", "kind": "ollama"}


def test_registry():
    ids = list(adapters.adapters())
    assert ids == ["claude", "codex", "gemini", "local", "openrouter", "opencode"]
    for a in adapters.adapters().values():
        assert a.label and adapters.for_cli(a.cli).id == a.cli      # its CLI has an adapter of its own
    with pytest.raises(ValueError):
        adapters.get("nope")
    assert adapters.for_cli(None) is None


def test_loading_the_database_stays_light():
    """Agents' MCP servers load db.py: it must not read Sidus's settings or need installed packages."""
    code = ("import sys; import sidus.pm.mcp; from sidus.pm import adapters; adapters.adapters(); "
            "bad = [m for m in ('sidus.config', 'sidus.tmux', 'psutil', 'fastapi') if m in sys.modules]; sys.exit(str(bad) if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_new_platform_is_one_module(env, monkeypatch):
    """A platform the core has never heard of: an adapter, a worker that uses it, and a task runs to the end."""
    d, r, fake, pct, notes = env

    class Nova(adapters.Adapter):
        id = cli = "nova"
        label = "Nova CLI"
        provider = "nova"

        def command(self, launch):
            return adapters.Started(tmux.cli_command("nova", ["--go", launch.prompt], "Nova"), {"NOVA": "1"}, "conv-1")

        def session(self, job):
            return {"model": job.agent["model"], "extra_args": ["--mcp", job.mcp["command"]]}

        def usage(self, task):
            return {"tokens": 1234, "cost_usd": 0.02}

    monkeypatch.setitem(adapters.adapters(), "nova", Nova())
    d.add_agent("nova", {"nick": "Nova", "adapter": "nova", "auto": "auto"})
    t = d.create_task("Go", "Do it.", "nova", str(WORKSPACE))
    r.tick()
    assert fake.started[0][1]["agent"] == "nova" and d.task(t["id"])["status"] == "running"
    d.set_task(t["id"], status="done", finished=d.task(t["id"])["started"] + 10)
    r.tick(now=d.task(t["id"])["finished"] + 5)
    assert d.task(t["id"])["tokens"] is None            # its log may still be growing
    r.tick(now=d.task(t["id"])["finished"] + 30)
    assert (d.task(t["id"])["tokens"], d.task(t["id"])["cost_usd"]) == (1234, 0.02)

    calls = []
    monkeypatch.setattr(tmux, "run", lambda *a, **kw: calls.append(a) or "")
    out = tmux.new_session(str(WORKSPACE), agent="nova", prompt="hi there", name="n1")
    new = next(c for c in calls if c[0] == "new-session")
    assert out["claude_id"] == "conv-1" and "NOVA=1" in new and new[-1].startswith("nova --go 'hi there';")


def test_stub_stays_off(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters.get("gemini"), "stub", True)
    d = pmdb.DB(tmp_path / "pm.db")
    d.add_agent("gem", {"adapter": "gemini", "enabled": False})
    with pytest.raises(ValueError, match="isn't available yet"):
        d.update_agent("gem", {"enabled": True})
    with pytest.raises(ValueError, match="isn't available yet"):
        d.add_agent("gem2", {"adapter": "gemini"})
    with pytest.raises(ValueError):
        d.update_agent("reviewer", {"adapter": "gemini"})
    with pytest.raises(tmux.TmuxError):
        tmux.new_session(str(WORKSPACE), agent="gemini")
    with pytest.raises(ValueError):
        d.update_agent("project-manager", {"adapter": "codex"})


def test_status():
    s = adapters.get("claude").status
    assert s(None) == "closed" and s({"claude": {"status": "idle"}}) == "idle"
    assert s({"claude": None, "exit": None}) == "starting" and s({"claude": None, "exit": 0}) == "exited"


def test_claude_workers_get_only_sidus_tools(env):
    d, r, fake, pct, notes = env
    d.create_task("A", "a", "principal-engineer", str(WORKSPACE))
    r.tick()
    kw = fake.started[0][1]
    args = kw["extra_args"]
    assert "--strict-mcp-config" in args
    assert list(json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]) == ["sidus"]
    denied = args[args.index("--disallowedTools") + 1].split()
    assert {"Task", "Agent", "AskUserQuestion", "CronCreate", "CronDelete", "CronList", "RemoteTrigger", "SendMessage",
            "ListAgents", "Artifact"} <= set(denied)
    assert not {"Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch", "ToolSearch"} & set(denied)
    assert not any(t.startswith("mcp__sidus") for t in denied)
    assert kw["extra_env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert kw["extra_env"]["CLAUDE_CODE_DISABLE_ARTIFACT"] == "1"


def test_local_server_is_checked_before_starting(env, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(ollama, "get", lambda sid: SERVER)
    d.update_agent("local-coder", {"enabled": True, "server": "z", "fallback": []})
    answers = iter([{"ok": False, "error": "Can't reach http://zombie:11434: no answer"},
                    {"ok": True, "models": [{"name": "other"}]}])
    monkeypatch.setattr(ollama, "probe", lambda *a: next(answers))
    for why in ("Can't reach", "doesn't have the model"):
        t = d.create_task("Edit", "e", "local-coder", str(WORKSPACE))
        r.tick()
        assert d.task(t["id"])["status"] == "failed" and why in d.task(t["id"])["result"]
    assert not fake.started


def test_keys_stay_out_of_config_files(tmp_path, monkeypatch):
    monkeypatch.setenv("SIDUS_OPENROUTER_KEY", "or-secret")
    monkeypatch.setattr(ollama, "get", lambda sid: {**SERVER, "api_key": "local-secret"})
    for adapter, secret in (("openrouter", "or-secret"), ("local", "local-secret")):
        a = {"nick": "X", "model": "m", "server": "z", "adapter": adapter}
        job = adapters.Job(task={"id": 7, "title": "t", "cwd": "/"}, agent=a, prompt="p", soul="", soul_path="/s",
                           mcp={"command": "py", "args": [], "env": {}}, data_dir=tmp_path)
        kw = adapters.get(adapter).kwargs(job)
        assert secret in kw["extra_env"].values() and kw["agent"] == "opencode"
        assert secret not in Path(kw["extra_env"]["OPENCODE_CONFIG"]).read_text()


def test_openrouter_without_a_key(env, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.delenv("SIDUS_OPENROUTER_KEY", raising=False)
    d.update_agent("tester", {"enabled": True, "fallback": []})
    t = d.create_task("T", "t", "tester", str(WORKSPACE))
    r.tick()
    assert d.task(t["id"])["status"] == "failed" and "OpenRouter key" in d.task(t["id"])["result"]


def test_opencode_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    task = {"id": 7, "title": "Fix", "nick": "Altair", "started": 1000.0}
    usage = adapters.get("openrouter").usage
    assert usage(task) is None
    (tmp_path / "opencode").mkdir()
    con = sqlite3.connect(tmp_path / "opencode" / "opencode.db")
    con.execute("CREATE TABLE session (id, parent_id, title, time_created, cost, tokens_input, tokens_output, "
                "tokens_reasoning, tokens_cache_write)")
    con.executemany("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)", [
        ("a", None, "#7 Altair: Fix", 1_001_000, 0.5, 100, 20, 3, 0),
        ("b", "a", "subagent", 1_002_000, 0.25, 10, 0, 0, 1),
        ("c", None, "#7 Altair: Fix", 1_000, 9, 9, 9, 9, 9),            # an older database's task 7
        ("d", None, "other", 1_001_000, 9, 9, 9, 9, 9)])
    con.commit()
    assert usage(task) == {"tokens": 134, "cost_usd": 0.75}


def test_log_usage(monkeypatch):
    from sidus.codex_sessions import codex_index
    from sidus.sessions import index
    log = types.SimpleNamespace(tokens={"input": 5, "output": 7, "cache_write": 11, "cache_read": 1000})
    for name, idx in (("claude", index), ("codex", codex_index)):
        monkeypatch.setattr(idx, "get", lambda sid: log if sid == "c1" else None)
        assert adapters.get(name).usage({"conversation": "c1"}) == {"tokens": 23, "cost_usd": None}
        assert adapters.get(name).usage({"conversation": None}) is None


def test_allowed_folders_and_concurrency(env):
    d, r, fake, pct, notes = env
    one, two = WORKSPACE / "one", WORKSPACE / "one-more"
    one.mkdir(exist_ok=True), two.mkdir(exist_ok=True)
    d.update_agent("principal-engineer", {"folders": [str(one)], "max_tasks": 2})
    with pytest.raises(ValueError, match="only works in"):
        d.create_task("x", "y", "principal-engineer", str(two))      # a sibling that shares the prefix
    for title in "ABC":
        d.create_task(title, "a", "principal-engineer", str(one))
    r.tick()
    assert [t["status"] for t in d.tasks()] == ["queued", "running", "running"]
    d.update_agent("principal-engineer", {"folders": [str(two)]})
    d.set_task(1, status="done")
    r.tick()
    assert d.task(3)["status"] == "failed" and "only works in" in d.task(3)["result"]
    for bad in ({"max_tasks": 0}, {"folders": ["/no/such"]}):
        with pytest.raises(ValueError):
            d.update_agent("reviewer", bad)


OLD_AGENTS = """CREATE TABLE agents (id TEXT PRIMARY KEY, nick TEXT NOT NULL, role TEXT NOT NULL DEFAULT '',
 color TEXT NOT NULL DEFAULT '#5b4fd6', runtime TEXT NOT NULL DEFAULT 'claude', provider TEXT NOT NULL DEFAULT 'anthropic',
 server TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL DEFAULT 'plan',
 strengths TEXT NOT NULL DEFAULT '', limits TEXT NOT NULL DEFAULT '', auto TEXT NOT NULL DEFAULT 'ask',
 auto_limit INTEGER NOT NULL DEFAULT 60, enabled INTEGER NOT NULL DEFAULT 1, is_pm INTEGER NOT NULL DEFAULT 0,
 sort INTEGER NOT NULL DEFAULT 0)"""


def test_team_from_0_16_moves_over(tmp_path):
    con = sqlite3.connect(tmp_path / "pm.db")
    con.execute(OLD_AGENTS)
    con.executemany("INSERT INTO agents (id, nick, runtime, provider, server, model, tier, auto, is_pm) VALUES (?,?,?,?,?,?,?,?,?)", [
        ("project-manager", "Polaris", "claude", "anthropic", "", "sonnet", "plan", "ask", 1),
        ("principal-engineer", "Sirius", "claude", "anthropic", "", "opus", "plan", "under", 0),
        ("local-coder", "Rigel", "opencode", "local", "81734cad", "qwen", "local", "ask", 0),
        ("builder", "Altair", "opencode", "openrouter", "", "ds", "paid", "ask", 0),
        ("refactorer", "Castor", "codex", "openai", "", "", "plan", "ask", 0)])
    con.commit()
    con.close()
    d = pmdb.DB(tmp_path / "pm.db")
    got = {a["id"]: (a["adapter"], a["auto"], a["folders"], a["max_tasks"]) for a in d.agents()}
    assert got == {"project-manager": ("claude", "ask", [], 1), "principal-engineer": ("claude", "under", [], 1),
                   "local-coder": ("local", "auto", [], 1), "builder": ("openrouter", "ask", [], 1),
                   "refactorer": ("codex", "ask", [], 1), "engineer": ("claude", "under", [], 1),
                   "operator": ("claude", "ask", [], 1)}
    assert not d.agent("operator")["enabled"]
    assert d.agent("local-coder")["server"] == "81734cad"
    d.update_agent("local-coder", {"auto": "ask"})
    d = pmdb.DB(tmp_path / "pm.db")                     # only once: the owner's later choice stays
    assert d.agent("local-coder")["auto"] == "ask" and pmdb.needs_approval(d.agent("local-coder"), 0)
    d.update_agent("builder", {"adapter": "codex"})
    assert (d.agent("builder")["runtime"], d.agent("builder")["provider"]) == ("codex", "openai")


@pytest.fixture
def pm(tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))
    monkeypatch.setenv("SIDUS_AGENTS_DIR", str(tmp_path / "agents"))
    return pmapi.db()


def test_api_worker_config(client, pm):
    r = client.get("/api/pm/agents").json()
    assert {a["id"]: a["stub"] for a in r["adapters"]}["gemini"] is False
    a = client.post("/api/pm/agents", json={"id": "nova", "nick": "Nova", "adapter": "local", "enabled": False}).json()
    assert a["adapter"] == a["tier"] == "local" and not a["enabled"]
    ok = client.patch("/api/pm/agents/nova", json={"folders": [str(WORKSPACE), " "], "max_tasks": 3})
    assert ok.json()["folders"] == [str(WORKSPACE.resolve())] and ok.json()["max_tasks"] == 3
    assert client.patch("/api/pm/agents/nova", json={"nick": "N"}).json()["folders"]     # left alone when not sent
    assert client.patch("/api/pm/agents/nova", json={"folders": []}).json()["folders"] == []
    for bad in ({"folders": ["/etc"]}, {"folders": ["relative"]}, {"adapter": "x"}, {"max_tasks": 99}):
        assert client.patch("/api/pm/agents/nova", json=bad).status_code == 400
    assert client.delete("/api/pm/agents/nova").status_code == 200


def test_open_pm_takes_over_a_chat_restored_without_tools(pm, monkeypatch):
    pm.chat_seen("c-1")
    tabs, stopped, started = [{"name": "hg-pm", "claude_id": "c-1"}], [], []
    monkeypatch.setattr(tmux, "list_sessions", lambda with_live=True: list(tabs))
    monkeypatch.setattr(tmux, "stop", stopped.append)
    monkeypatch.setattr(tmux, "new_session", lambda cwd, **kw: started.append(kw))
    pmapi.open_pm()
    assert stopped == ["hg-pm"] and started[0]["resume"] == "c-1" and started[0]["name"] == "pm"
    tabs.clear()
    pmapi.open_pm()
    assert "resume" not in started[1]                   # nothing to take over: a fresh chat


def test_codex_may_call_finish_without_asking(tmp_path):
    a = {"nick": "X", "model": "", "adapter": "codex"}
    job = adapters.Job(task={"id": 7, "title": "t", "cwd": "/"}, agent=a, prompt="p", soul="Soul", soul_path="/s",
                       mcp={"command": "py", "args": ["-m", "x"], "env": {"A": "b"}}, data_dir=tmp_path)
    kw = adapters.get("codex").kwargs(job)
    assert 'mcp_servers.sidus.default_tools_approval_mode="approve"' in kw["extra_args"]
    assert 'mcp_servers.sidus.env.A="b"' in kw["extra_args"] and kw["prompt"].startswith("Soul")
