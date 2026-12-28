"""An agent's own connections: who gets them, who can change them, and where keys and tokens never show up."""
import base64
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sidus.config import settings
from sidus.pm import api as pmapi, connections, db as pmdb, manager_box, mcp, policy, routing, runner as pmrunner, sandbox, teams, toollog
from test_pm_runner import env  # noqa: F401

TOKEN = "glpat-Zx81-verysecret"
HOST_KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + b"k" * 32).decode()
WORKSPACE = Path(settings.workspaces[0])


@pytest.fixture
def ready(monkeypatch, tmp_path):
    """Both sandboxes on. Nothing starts: only the mounts and commands are looked at."""
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(sandbox, "_net_ok", True)
    monkeypatch.setattr(policy, "get_settings", lambda d, real=policy.get_settings: {**real(d), "manager_sandbox": True})
    monkeypatch.setattr(manager_box, "wanted", lambda d: d.get_meta("chat_unboxed") is None)


@pytest.fixture
def d(ready, tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


@pytest.fixture
def web(d, client, tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", d)
    r = pmrunner.Runner(d, tmp_path / "agents", tmp_path / "data", list_sessions=list, kill=lambda name: None)
    monkeypatch.setattr(pmapi, "_runner", r)
    return client


def connect(d, agent="engineer", name="gitlab", confirmed=True, token=TOKEN, ssh=True, **more):
    fields = {"name": name, "host": "git.lan", "user": "bot", **({"token_env": "GITLAB_TOKEN"} if token else {}), **more}
    c = connections.add(d, agent, fields, ssh=ssh, token=token)
    if ssh and confirmed:
        d.x("UPDATE connections SET offered=? WHERE id=?", (json.dumps([HOST_KEY]), c["id"]))
        c = connections.confirm(d, agent, c["id"], connections.fingerprint(HOST_KEY))
    return c


def task(d, agent, **more):
    return d.create_task("T", "t", agent, str(WORKSPACE), **more)


def start(d, agent, tmp_path, t=None, tabs=list, **more):
    return pmrunner.job(t or task(d, agent, **more), d.agent(agent), d, tmp_path / "agents", tmp_path / "data", tabs)


def files(d, agent="engineer"):
    return sorted(str(p.relative_to(connections._root(d) / agent)) for p in (connections._root(d) / agent).rglob("*") if p.is_file())


def private_key(d, c):
    return (connections._root(d) / c["agent"] / "ssh" / f"key-{c['id']}").read_text()


def secrets_of(d, c):
    return [TOKEN, *[x for x in private_key(d, c).splitlines() if not x.startswith("-----")]]


# ---------- who gets them ----------

def test_only_its_own_agents_box_has_a_connection(d, tmp_path):
    c = connect(d)
    other = connect(d, "refactorer", "server", token="other-token-1", token_env="SERVER_TOKEN", host="10.0.0.5", port=2222)
    root = connections._root(d)
    mine, theirs, none = (start(d, a, tmp_path) for a in ("engineer", "refactorer", "reviewer"))
    home = str(Path.home() / ".ssh")
    for j, agent in ((mine, "engineer"), (theirs, "refactorer")):
        assert [m for m in j.box.mounts if str(root) in m[1]] == [
            ("ro", str(root / agent / "ssh"), home), ("ro", str(root / agent / "env"), "/run/sidus-env")]
    assert not [m for m in none.box.mounts if str(root) in m[1]] and not none.box.load_env
    assert "ssh gitlab" in mine.prompt and "GITLAB_TOKEN" in mine.prompt and "server" not in mine.prompt.split("## Your connections")[1]
    assert "## Your connections" not in none.prompt
    assert private_key(d, c) != private_key(d, other)


@pytest.mark.parametrize("more", [{"homelab": True}, {"thread": 1}, {"review_of": 1}, {"hook": 1}, {"retry_of": 1}])
def test_not_in_tasks_that_others_words_start_or_homelab_ones(d, more):
    connect(d)
    first = task(d, "engineer")
    d.x("UPDATE tasks SET review_of=99 WHERE id=?", (first["id"],))   # so retry_of=1 retries a review
    assert connections.needs(d, d.agent("engineer"), task(d, "engineer"))
    assert not connections.needs(d, d.agent("engineer"), {**task(d, "engineer"), **more})


def test_homelab_tasks_stay_as_they_were(d, tmp_path, monkeypatch):
    key = tmp_path / "lab"
    key.mkdir()
    (key / "config").write_text("Host cc\n  HostName 10.0.0.9\n")
    monkeypatch.setattr(settings, "homelab_ssh", key)
    connect(d)
    box = start(d, "engineer", tmp_path, homelab=True).box
    assert [m[1] for m in box.mounts if m[2] == str(Path.home() / ".ssh") and m[0] == "ro"] == [str(key)] and not box.load_env


def test_ssh_config_as_ssh_reads_it(d):
    a = connect(d)
    b = connect(d, name="box", host="git.lan", port=2222, user="root", token=None)
    folder = connections._root(d) / "engineer" / "ssh"

    def says(name):
        r = subprocess.run(["ssh", "-G", "-F", str(folder / "config"), name], capture_output=True, text=True, check=True)
        return dict(x.split(" ", 1) for x in r.stdout.splitlines() if " " in x)
    for name, c in (("gitlab", a), ("box", b), ("git.lan", a)):   # the real name leads to the first connection there
        s = says(name)
        assert (s["hostname"], s["port"], s["user"]) == ("git.lan", str(c["port"]), c["user"])
        assert s["identityfile"].endswith(f"/.ssh/key-{c['id']}") and s["identitiesonly"] == "yes"
        assert s["stricthostkeychecking"] in ("true", "yes") and s["hostkeyalias"] == f"sidus-{c['id']}"
        assert s["userknownhostsfile"].endswith("/.ssh/known_hosts") and s["globalknownhostsfile"] == "/dev/null"
    assert (folder / "known_hosts").read_text().splitlines() == [f"sidus-{a['id']} {HOST_KEY}", f"sidus-{b['id']} {HOST_KEY}"]
    r = subprocess.run(["ssh-keygen", "-F", f"sidus-{a['id']}", "-f", str(folder / "known_hosts")], capture_output=True, text=True)
    assert r.returncode == 0


def test_network_limits_let_only_that_agent_reach_the_host(d, tmp_path, monkeypatch):
    connect(d)
    policy.set_settings(d, {"network_limits": True})
    sidus = f"127.0.0.1:{settings.port}"
    box = start(d, "engineer", tmp_path).box
    assert box.net.allow == [sidus, "git.lan:22"]
    assert "ProxyCommand" in box.net_ssh.read_text()   # /etc/ssh/ssh_config in the box; ~/.ssh/config sets none of its own
    assert "Proxy" not in (connections._root(d) / "engineer" / "ssh" / "config").read_text()
    inside = box._inside()
    assert inside.index("inside") < inside.index(connections.LOAD_ENV)
    assert start(d, "reviewer", tmp_path).box.net.allow == [sidus]


def test_transcript_folder_stays_when_connections_change(d, tmp_path, monkeypatch):
    from sidus.pm.adapters import claude
    monkeypatch.setattr(settings, "claude_dir", tmp_path / "claude")
    monkeypatch.setattr(claude.ADAPTER, "_login", lambda: {"accessToken": "x"})
    t = task(d, "engineer")

    def logs():
        j = start(d, "engineer", tmp_path, t=d.task(t["id"]))
        claude.ADAPTER.furnish(j)
        return next(Path(o).name for m, o, i in j.box.mounts if "/.claude/projects/" in i)
    before = logs()
    c = connect(d)
    assert logs() == before and before.startswith("sidus-engineer-")   # its own, not the folder others share
    connections.remove(d, "engineer", c["id"])
    assert logs() == before


def test_connected_worker_is_never_picked(d):
    a = d.agent("engineer")
    spec = {"cwd": str(WORKSPACE), "kind": "", "difficulty": "normal"}
    connect(d)
    for role in ("", a["id"], a["role"], a["role"][:4], a["nick"]):
        try:
            assert routing.pick(d, spec, role)[0]["id"] != "engineer", role
        except ValueError:
            pass   # nobody else fits


# ---------- keys and tokens stay out of sight ----------

def test_files_are_private_and_the_database_has_no_secret(d):
    c = connect(d)
    root = connections._root(d)
    for p in [root, *root.rglob("*")]:
        mode = stat.S_IMODE(p.stat().st_mode)
        assert mode == 0o700 if p.is_dir() else mode == 0o600 or p.suffix == ".pub", p
    assert files(d) == ["env/GITLAB_TOKEN", "ssh/config", f"ssh/key-{c['id']}", f"ssh/key-{c['id']}.pub", "ssh/known_hosts"]
    dump = "\n".join(d.con.iterdump())
    assert "gitlab" in dump and not [s for s in secrets_of(d, c) if s in dump]


def test_no_command_has_a_secret(d, tmp_path, monkeypatch):
    c = connect(d)
    ran, real = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw: (ran.append(cmd), real(cmd, *a, **kw))[1])
    connections.change(d, "engineer", c["id"], {"user": "bot2"}, token=TOKEN)
    connect(d, name="two", token="second-token-2", token_env="TWO_TOKEN")
    j = start(d, "engineer", tmp_path)
    text = " ".join([j.box.prefix(["X"]), j.box.with_proxy(j.box.limited_prefix()), json.dumps(j.box.env), j.prompt, j.soul,
                     json.dumps(j.mcp), json.dumps(ran, default=str)])
    assert "ssh-keygen" in text and "/run/sidus-env" in text
    assert not [s for s in [*secrets_of(d, c), "second-token-2"] if s in text]


def test_the_box_turns_the_files_into_variables(d, tmp_path):
    connect(d)
    here = connections._root(d) / "engineer" / "env"
    script = connections.LOAD_ENV.replace(connections.ENV_INSIDE, str(here))
    r = subprocess.run(["/bin/sh", "-c", script, "sidus", "sh", "-c", 'echo "$GITLAB_TOKEN|$1|$v"', "sh", "a b"],
                       env={"PATH": os.environ["PATH"]}, capture_output=True, text=True)
    assert r.stdout == f"{TOKEN}|a b|\n" and not r.stderr


def test_a_real_box_has_the_connection_and_another_agents_hasnt(d, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_ok", False)
    if p := sandbox.problem():
        pytest.skip(p)
    connect(d)

    def out(agent):
        box = start(d, agent, tmp_path).box
        script = 'ssh -G gitlab | grep -i "^identityfile\\|^user "; ls ~/.ssh; echo "[$GITLAB_TOKEN]"; echo x >> ~/.ssh/config || echo RO; ls /run/sidus-env'
        return subprocess.run(["bash", "-c", f"{box.prefix()} bash -c {shlex.quote(script)}"], capture_output=True, text=True,
                              env={**os.environ, "TERM": "xterm"}, timeout=30).stdout
    assert all(x in out("engineer") for x in ("user bot", "known_hosts", f"[{TOKEN}]", "RO"))
    other = out("reviewer")
    assert "[]" in other and not any(x in other for x in ("user bot", "known_hosts", TOKEN))


def test_what_the_worker_says_is_cleaned(d, tmp_path, monkeypatch):
    c = connect(d)
    line = private_key(d, c).splitlines()[2]
    t = task(d, "engineer")
    d.set_task(t["id"], status="running", started=time.time())
    s = mcp.Server("worker", d, t["id"])
    s.call("finish", {"summary": f"Used {TOKEN} and {line}", "tests": [{"command": f"curl -H {TOKEN}", "passed": True, "details": line}]})
    done = d.task(t["id"])
    assert done["result"] == "Used [hidden] and [hidden]" and not [x for x in (TOKEN, line) if x in json.dumps(done, default=str)]
    toollog._store(d, t["id"], [json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": f"echo {TOKEN}; echo {line}"}}]}}).encode()])
    assert d.q("SELECT summary FROM tool_calls WHERE task=?", (t["id"],))[0]["summary"] == "echo [hidden]; echo [hidden]"
    monkeypatch.setattr(pmapi, "_db", d)
    monkeypatch.setattr(pmapi.tmux, "capture", lambda name, lines: f"$ echo {TOKEN}")
    assert pmapi._output({"session": "x", "agent": "engineer"}) == "$ echo [hidden]"


def test_no_tool_shows_a_secret_or_changes_a_connection(d):
    c = connect(d)
    t = task(d, "engineer")
    d.set_task(t["id"], status="running", started=time.time())
    pm = mcp.Server("manager", d, pm_chat=True, manager="pm", runner=lambda: None)
    for s in (pm, mcp.Server("worker", d, t["id"])):
        assert not [x["name"] for x in s.tools() if "connection" in x["name"]]
    assert not [n for n in dir(mcp.Server) if n.startswith("t_") and ("connect" in n or "key" in n or "token" in n)]
    said = json.dumps(pm.call("workers", {}))
    mine = next(w for w in json.loads(said)["workers"] if w["id"] == "engineer")
    assert mine["connections"] == [{"name": "gitlab", "host": "git.lan:22", "account": "bot"}]
    assert not [x for x in [*secrets_of(d, c), "GITLAB_TOKEN", c["public_key"]] if x in said]


def test_only_the_web_sign_in(d, web, anon):
    c = connect(d)
    url = "/api/pm/agents/engineer/connections"
    for f in (pmrunner.pm_token_file, pmrunner.manager_token_file):
        h = {"Authorization": f"Bearer {f(settings.data_dir).read_text().strip()}"}
        for method, path in (("GET", ""), ("POST", ""), ("PATCH", f"/{c['id']}"), ("DELETE", f"/{c['id']}"),
                             ("POST", f"/{c['id']}/scan"), ("POST", f"/{c['id']}/host-key")):
            assert anon.request(method, url + path, json={}, headers=h).status_code == 401
    assert connections.of(d, "engineer") == [c]


def test_no_response_has_a_secret(d, web):
    url, seen = "/api/pm/agents/engineer/connections", []

    def ask(method, path="", ok=True, **body):
        r = web.request(method, url + path, **({"json": body} if body else {}))
        seen.append(r.text)
        assert (r.status_code == 200) == ok, r.text
        return r.json()
    c = ask("POST", name="GitLab", host="git.lan", user="bot", ssh=True, token=TOKEN, token_env="GITLAB_TOKEN")["connections"][0]
    assert c["name"] == "gitlab" and c["has_token"] and c["public_key"].startswith("ssh-ed25519 ") and "token" not in c
    ask("POST", ok=False, name="x", host="git.lan", port="no", token=TOKEN, token_env="X_TOKEN")
    ask("POST", ok=False, name="x", host="git.lan", token=[TOKEN], token_env="X_TOKEN")
    ask("POST", ok=False, name="x", host="git.lan", token=f"{TOKEN} {TOKEN}", token_env="X_TOKEN")
    ask("POST", ok=False, name="x", host="git.lan", token=TOKEN)
    ask("PATCH", f"/{c['id']}", token=TOKEN, user="bot3")
    ask("GET")
    seen += [web.get(p).text for p in ("/api/pm/agents", "/api/pm/tools", "/api/pm/activity", "/api/pm/memory", "/api/pm/tasks")]
    assert "own connections" in seen[-4]
    key = connections._one(d, "engineer", c["id"])
    assert not [s for s in secrets_of(d, key) if any(s in x for x in seen)]


def test_the_file_viewer_refuses_them(monkeypatch):
    from sidus import files as viewer
    data = WORKSPACE / "data"
    p = data / "connections" / "a" / "env" / "T"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(TOKEN)
    monkeypatch.setattr(settings, "data_dir", data)
    for path in (p, p.parent, data / "connections"):
        with pytest.raises(viewer.FileError, match="private"):
            viewer._check(str(path))


# ---------- when it can't be safe ----------

def test_refused_without_the_sandboxes(d, tmp_path, monkeypatch, web):
    c = connect(d)
    page = lambda: web.get("/api/pm/agents/engineer/connections").json()["problem"]  # noqa: E731
    assert page() is None
    open_chat = [{"name": "pm", "claude_id": None, "launch": {}}]
    with pytest.raises(ValueError, match="still runs without its sandbox"):
        start(d, "engineer", tmp_path, tabs=lambda: open_chat)
    start(d, "reviewer", tmp_path, tabs=lambda: open_chat)   # it has none, so nothing changes for it
    d.set_meta("chat_unboxed", True)
    with pytest.raises(ValueError, match="project manager's chat in its sandbox"):
        start(d, "engineer", tmp_path)
    assert "Sandbox the project manager" in page()
    d.set_meta("chat_unboxed", None)
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    with pytest.raises(ValueError, match="SIDUS_SANDBOX"):
        start(d, "engineer", tmp_path)
    assert "SIDUS_SANDBOX" in page()
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    connections.change(d, "engineer", c["id"], {"host": "other.lan"})   # another host: its key isn't known
    with pytest.raises(ValueError, match="host key of gitlab isn't confirmed"):
        start(d, "engineer", tmp_path)


def test_a_refused_task_fails_and_stays_with_its_agent(env, monkeypatch):  # noqa: F811
    d, r, fake, *_ = env
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    connect(d)
    t = task(d, "engineer")
    r.tick()
    t = d.task(t["id"])
    assert t["status"] == "failed" and "SIDUS_SANDBOX" in t["result"] and t["agent"] == "engineer" and not fake.started


def test_never_falls_back(d, monkeypatch):
    now = time.time()
    mine, theirs = task(d, "engineer"), task(d, "refactorer")
    assert routing.successor(d, mine, now)["id"] == "refactorer" and routing.successor(d, theirs, now)["id"] == "engineer"
    connect(d)
    assert routing.successor(d, mine, now) is None
    after = routing.successor(d, theirs, now)
    assert not after or after["id"] != "engineer"
    assert routing.pick(d, {"cwd": str(WORKSPACE), "kind": "read", "difficulty": "normal"})[0]["id"] != "engineer"
    with pytest.raises(ValueError, match="connections of its own"):
        teams._movable(d, mine["id"], ("queued", mine["status"]))
    d.set_task(mine["id"], status="needs_ok")
    monkeypatch.setattr(pmapi, "_db", d)
    with pytest.raises(ValueError, match="connections of its own"):
        pmapi.approve(mine["id"], "refactorer")
    with pytest.raises(ValueError, match="Another worker had this task"):
        connections.furnish(d, {**mine, "attempts": [{"agent": "refactorer"}]}, d.agent("engineer"), SimpleNamespace(), list)


# ---------- the owner's changes ----------

def test_deleting_deletes_the_key(d, web):
    c, keep = connect(d), connect(d, name="two", token="second-token-2", token_env="TWO_TOKEN")
    assert web.delete(f"/api/pm/agents/engineer/connections/{c['id']}").status_code == 200
    assert files(d) == ["env/TWO_TOKEN", "ssh/config", f"ssh/key-{keep['id']}", f"ssh/key-{keep['id']}.pub", "ssh/known_hosts"]
    assert web.delete("/api/pm/agents/engineer").status_code == 200
    assert not (connections._root(d) / "engineer").exists() and not d.q("SELECT * FROM connections")
    d.add_agent("engineer", {})   # a new agent with the old id starts with nothing
    assert connections.of(d, "engineer") == []


def test_nothing_changes_under_an_open_tab(d, web):
    c = connect(d)
    r, stopped = pmapi.runner(), []
    t = task(d, "engineer")
    d.set_task(t["id"], status="running", session="task-1")
    r.list_sessions, r.kill = lambda: [{"name": "task-1"}], stopped.append
    url = f"/api/pm/agents/engineer/connections/{c['id']}"
    assert web.delete(url).status_code == 400 and connections.of(d, "engineer") and not stopped
    d.set_task(t["id"], status="done", finished=time.time())
    assert web.delete(url).status_code == 200 and stopped == ["task-1"]   # its idle tab still held the token


def test_who_cant_have_one(d, monkeypatch):
    for agent in (d.pm()["id"], "operator"):
        with pytest.raises(ValueError, match="connections"):
            connect(d, agent)
    monkeypatch.setattr(settings, "homelab_worker", "engineer")
    with pytest.raises(ValueError, match="only takes homelab tasks"):
        connect(d)
    monkeypatch.setattr(settings, "homelab_worker", "")
    connect(d)
    with pytest.raises(ValueError, match="can't have connections"):
        d.update_agent("engineer", {"operator": True, "homelab": False}, owner=True)


@pytest.mark.parametrize("bad", [
    {"name": "a b"}, {"name": "*"}, {"name": "-x"}, {"host": "-oProxyCommand=x"}, {"host": "a b"}, {"host": "https://git.lan"}, {"host": "a\nb"},
    {"host": "fe80::1%eth0"}, {"host": "%h"}, {"host": ""}, {"port": 0}, {"port": 70000}, {"user": "-l"}, {"user": "a\nProxyCommand x"}, {"user": ""},
    {"token_env": "PATH"}, {"token_env": "LD_PRELOAD"}, {"token_env": "HTTPS_PROXY"}, {"token_env": "a/b"}, {"token_env": ""}, {"token": "short"},
    {"token": "two words here"}])
def test_bad_fields(d, bad):
    with pytest.raises(ValueError) as e:
        connect(d, **bad)
    assert TOKEN not in str(e.value) and connections.of(d, "engineer") == []


def test_addresses_and_names(d):
    assert connect(d, host="[2001:DB8::1]", token=None)["host"] == "2001:db8::1"
    assert connections.summary(d, "engineer")[0]["host"] == "[2001:db8::1]:22"
    with pytest.raises(ValueError, match="already"):
        connect(d, token=None)
    only = connect(d, name="api", ssh=False, user="")   # a token without SSH
    assert only["port"] == 443 and not only["public_key"]


def test_changing_a_token(d):
    c = connect(d)
    at = connections._root(d) / "engineer" / "env"
    connections.change(d, "engineer", c["id"], {"token_env": "GL_TOKEN"})
    assert [p.name for p in at.iterdir()] == ["GL_TOKEN"] and (at / "GL_TOKEN").read_text() == TOKEN + "\n"
    connections.change(d, "engineer", c["id"], {}, token="another-token")
    assert (at / "GL_TOKEN").read_text() == "another-token\n"
    assert connections.change(d, "engineer", c["id"], {"token_env": ""})["host_key"] and not list(at.iterdir())


def test_the_host_key_is_the_owners_to_confirm(d, web, tmp_path, monkeypatch):
    c = connect(d, confirmed=False, port=2222)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "ssh-keyscan").write_text(f'#!/bin/sh\necho "$@" > {fake}/args\necho "# git.lan SSH"\necho "[git.lan]:2222 {HOST_KEY}"\necho "x evil key"\n')
    (fake / "ssh-keyscan").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    url = f"/api/pm/agents/engineer/connections/{c['id']}"
    got = web.post(f"{url}/scan").json()["connections"][0]
    assert got["offered"] == [{"type": "ssh-ed25519", "fingerprint": connections.fingerprint(HOST_KEY)}] and not got["fingerprint"]
    assert (fake / "args").read_text().split()[-1] == "git.lan"
    assert web.post(f"{url}/host-key", json={"fingerprint": "SHA256:other"}).status_code == 400
    got = web.post(f"{url}/host-key", json={"fingerprint": got["offered"][0]["fingerprint"]}).json()
    assert got["connections"][0]["fingerprint"] == connections.fingerprint(HOST_KEY) and got["problem"] is None


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_shows_why_and_escapes(d):
    c = connections.view(d, connect(d, confirmed=False))
    card = re.search(r"  function connectionsCard.*?\n  }\n", (Path(pmapi.__file__).parents[1] / "static" / "team.js").read_text(), re.S)[0]
    data = {"refused": None, "problem": "<b>why</b>", "connections": [{**c, "offered": [{"type": "ssh-rsa", "fingerprint": '"><i>'}]}]}
    script = f"""const esc = (s) => String(s).replace(/[&<>"]/g, (x) => `&#${{x.charCodeAt(0)}};`);\n{card}
        console.log(connectionsCard({{ nick: "<u>" }}, {json.dumps(data)}));"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert "Its tasks don't start. &#60;b&#62;why" in out and "isn't confirmed" in out and c["public_key"] in out
    assert "Saved. Type to replace it" in out and not any(x in out for x in ("<b>", "<i>", "<u>", TOKEN))
