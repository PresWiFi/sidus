"""Agents: the sidus-run wrapper, crontab reading, and /api/agents."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sidus.agents import api, cron
from sidus.agents import db as adb
from sidus.agents.run import _Output
from sidus.config import settings

ROOT = Path(__file__).resolve().parents[1]


def sidus_run(*args, cwd=None, extra_env=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SIDUS_")}
    env.update({"SIDUS_DATA_DIR": str(settings.data_dir), "PYTHONPATH": str(ROOT), **(extra_env or {})})
    return subprocess.run([sys.executable, "-m", "sidus.agents.run", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30)


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    for t in ("runs", "events", "agents", "replies"):
        api.x(f"DELETE FROM {t}")
    cron.clear_cache()
    # Never read the machine's real crontab; tests that need one use the crontab fixture.
    monkeypatch.setattr(cron, "jobs", lambda max_age=0: [])
    yield


@pytest.fixture
def crontab(monkeypatch):
    """Replace the machine's crontab with lines the test gives."""
    def use(text):
        monkeypatch.setattr(cron, "jobs", lambda max_age=0: cron.parse(text, "crontab"))
    return use


PY = sys.executable


def test_wrapper_records_run_output_and_events(tmp_path):
    script = ("import subprocess, sys; print('hello'); sys.stdout.flush(); "
              f"subprocess.run([{PY!r}, '-m', 'sidus.agents.run', 'event', '--level', 'done', 'Made 2 cards']); "
              "from sidus.agents.report import report; report('Order 7 needs a reply', level='attention', link='https://x.test/7')")
    r = sidus_run("cards", "--", PY, "-c", script, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "hello" in r.stdout  # passed through, so `>> job.log` still gets it
    run = api.q("SELECT * FROM runs")[0]
    assert run["agent"] == "cards" and run["status"] == "ok" and run["exit_code"] == 0
    assert run["cwd"] == str(tmp_path) and run["events"] == 2 and run["output_bytes"] == 6
    assert run["trigger"] == "schedule"
    detail = api.run_detail(run["id"])
    assert detail["output"] == "hello\n"
    assert [(e["level"], e["text"]) for e in detail["events"]] == [("done", "Made 2 cards"), ("attention", "Order 7 needs a reply")]
    agent = api.q("SELECT * FROM agents")[0]
    assert agent["cwd"] == str(tmp_path) and agent["command"].startswith(PY)


def test_wrapper_failure_exit_code_and_missing_command(tmp_path):
    r = sidus_run("broken", PY, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)", cwd=tmp_path)
    assert r.returncode == 3
    run = api.q("SELECT * FROM runs")[0]
    assert run["status"] == "failed" and run["exit_code"] == 3
    assert api.run_detail(run["id"])["output"] == "boom\n"  # stderr is kept too
    r = sidus_run("broken", "--", "/no/such/program", cwd=tmp_path)
    assert r.returncode == 127
    assert api.q("SELECT exit_code FROM runs ORDER BY id DESC LIMIT 1")[0]["exit_code"] == 127


def test_bad_names_and_usage():
    assert sidus_run("Bad Name", "true").returncode == 2
    assert sidus_run("event", "--agent", "x").returncode == 2   # no text
    assert sidus_run("solo").returncode == 2
    assert sidus_run("--help").returncode == 0
    assert api.q("SELECT COUNT(*) AS n FROM runs")[0]["n"] == 0


def test_paused_skips_scheduled_runs_but_not_manual(tmp_path):
    api.set_paused("nightly", True)
    marker = tmp_path / "ran"
    r = sidus_run("nightly", "--", "touch", str(marker))
    assert r.returncode == 0 and not marker.exists()
    a = api.q("SELECT * FROM agents")[0]
    assert a["skipped"] == 1 and a["last_skipped"]
    r = sidus_run("nightly", "--", "touch", str(marker), extra_env={"SIDUS_TRIGGER": "manual"})
    assert r.returncode == 0 and marker.exists()
    assert api.q("SELECT trigger FROM runs")[0]["trigger"] == "manual"
    api.set_paused("nightly", False)
    assert api.q("SELECT paused, skipped FROM agents")[0] == {"paused": 0, "skipped": 1}


def test_event_outside_a_run():
    assert sidus_run("event", "--agent", "bookkeeper", "Weekly report ready").returncode == 0
    e = api.q("SELECT * FROM events")[0]
    assert e["agent"] == "bookkeeper" and e["run_id"] is None and e["level"] == "info"
    assert sidus_run("event", "No agent").returncode == 2


def test_report_is_a_no_op_outside_sidus_run(monkeypatch):
    from sidus.agents.report import report
    monkeypatch.delenv("SIDUS_AGENTS_DB", raising=False)
    assert report("hi") is False


def test_output_keeps_head_and_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(adb, "OUTPUT_CAP", 100)
    monkeypatch.setattr(adb, "OUTPUT_HEAD", 20)
    out = _Output(tmp_path / "o.log")
    for i in range(50):
        out.write(f"line {i:03d}\n".encode())
    out.close()
    text = (tmp_path / "o.log").read_text()
    assert out.total == 450
    assert text.startswith("line 000\nline 001\n")
    assert text.endswith("line 049\n") and "bytes not kept" in text
    assert len(text) < 200


def test_prune_deletes_old_runs_and_output():
    old = time.time() - 40 * 86400
    rid = api.con().execute("INSERT INTO runs (agent, started, ended, status) VALUES ('a', ?, ?, 'ok')", (old, old)).lastrowid
    api.con().execute("INSERT INTO events (ts, agent, level, text) VALUES (?, 'a', 'info', 'old')", (old,))
    adb.output_dir(settings.data_dir).mkdir(parents=True, exist_ok=True)
    log = adb.output_dir(settings.data_dir) / f"{rid}.log"
    log.write_text("x")
    assert adb.prune(api.con(), settings.data_dir) == 1
    assert not log.exists() and not api.q("SELECT * FROM events")


# ---------- crontab ----------

CRONTAB = """
# comment
MAILTO=""
*/10 * * * * /root/claude/scripts/context-sync.sh sync >/dev/null 2>&1
*/15 * * * * cd /root/claude/etsy/cardshop && flock -n data/personalizer.lock sidus-run personalizer -- .venv/bin/python personalizer.py >> data/personalizer.log 2>&1
0 7 * * 1 cd /root/claude/etsy/cardshop && flock -n data/foreman.lock .venv/bin/python foreman.py >> data/foreman.log 2>&1
@daily /opt/sidus_data/bin/sidus-run backup -- /usr/local/bin/backup.sh
@reboot sidus-run event --agent x hi
"""


def test_parse_crontab():
    jobs = cron.parse(CRONTAB, "crontab")
    assert [j.agent for j in jobs] == [None, "personalizer", None, "backup", None]
    assert jobs[1].env == {"MAILTO": ""} and jobs[3].schedule == "0 0 * * *" and jobs[4].schedule == "@reboot"
    sysjobs = cron.parse("SHELL=/bin/sh\n30 2 * * * root sidus-run nightly -- /bin/true\n", "/etc/cron.d/x", system=True)
    assert sysjobs[0].user == "root" and sysjobs[0].agent == "nightly" and sysjobs[0].command == "sidus-run nightly -- /bin/true"


@pytest.mark.parametrize("expr,text", [
    ("*/15 * * * *", "Every 15 min"), ("* * * * *", "Every minute"), ("5 * * * *", "Every hour at :05"),
    ("0 */6 * * *", "Every 6 hours at :00"), ("0 7 * * 1", "Every Mon at 07:00"), ("30 9 * * 1-5", "Every weekdays at 09:30"),
    ("0 0 * * *", "Every day at 00:00"), ("0 8,20 * * *", "Every day at 08:00, 20:00"), ("0 0 1 * *", "Cron: 0 0 1 * *"),
    ("@reboot", "At startup"),
])
def test_describe(expr, text):
    assert cron.describe(expr) == text


def test_suggested_line_keeps_cd_and_flock_outside(monkeypatch):
    monkeypatch.setattr(api, "on_path", lambda: "/usr/local/bin/sidus-run")
    foreman = cron.parse(CRONTAB, "crontab")[2]
    assert api._suggest(foreman) == ("0 7 * * 1 cd /root/claude/etsy/cardshop && flock -n data/foreman.lock "
                                     "/usr/local/bin/sidus-run foreman -- .venv/bin/python foreman.py >> data/foreman.log 2>&1")
    sync = cron.parse(CRONTAB, "crontab")[0]
    assert "sidus-run context-sync -- /root/claude/scripts/context-sync.sh" in api._suggest(sync)


def test_start_uses_a_clean_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SIDUS_PASSWORD", "secret")
    out = tmp_path / "env"
    pid = cron.start(f"env > {out}", {"FOO": "bar"})
    deadline = time.time() + 10
    while time.time() < deadline and not (out.exists() and "FOO" in out.read_text()):
        time.sleep(0.05)
    env = out.read_text()
    assert pid and "FOO=bar" in env and "SIDUS_TRIGGER=manual" in env and "secret" not in env


# ---------- API ----------

def test_list_needs_and_badge(client, crontab, tmp_path):
    crontab(CRONTAB)
    sidus_run("personalizer", PY, "-c", "import sys; sys.exit(1)", cwd=tmp_path)
    sidus_run("personalizer", PY, "-c", "import sys; sys.exit(2)", cwd=tmp_path)
    sidus_run("bookkeeper", "--", PY, "-m", "sidus.agents.run", "event", "--level", "attention", "Refund request", cwd=tmp_path)
    d = client.get("/api/agents").json()
    by = {a["name"]: a for a in d["agents"]}
    assert set(by) == {"personalizer", "backup", "bookkeeper"}
    p = by["personalizer"]
    assert p["state"] == "failed" and p["failing"] == 2 and p["runs_24h"] == 2 and p["failed_24h"] == 2
    assert p["schedule"]["summary"] == "Every 15 min" and p["schedule"]["next_run"] > time.time()
    assert p["project"] == tmp_path.name
    assert by["backup"]["state"] == "new" and not by["backup"]["seen"]
    assert by["bookkeeper"]["schedule"] is None and by["bookkeeper"]["last_event"]["text"] == "Refund request"
    kinds = sorted((n["kind"], n["agent"]) for n in d["needs"])
    assert kinds == [("event", "bookkeeper"), ("failing", "personalizer")]
    assert [j["command"].split()[0] for j in d["other_jobs"]] == ["/root/claude/scripts/context-sync.sh", "cd", "sidus-run"]
    assert client.get("/api/overview").json()["agents"] == {"attention": 1, "failing": 1}

    ev = next(n for n in d["needs"] if n["kind"] == "event")
    assert client.post(f"/api/agents/events/{ev['id']}/dismiss").json() == {"dismissed": 1}
    sidus_run("personalizer", "true", cwd=tmp_path)  # a success clears the failing state
    assert client.get("/api/agents").json()["needs"] == []
    assert api.counts() == {"attention": 0, "failing": 0}


def test_runs_hide_quiet_and_detail(client, tmp_path):
    for _ in range(3):
        sidus_run("quiet-job", "true", cwd=tmp_path)
    sidus_run("quiet-job", PY, "-c", "print('something')", cwd=tmp_path)
    r = client.get("/api/agents/a/quiet-job/runs").json()
    assert len(r["runs"]) == 1 and r["quiet_count"] == 3
    assert len(client.get("/api/agents/a/quiet-job/runs?quiet=true").json()["runs"]) == 4
    rid = r["runs"][0]["id"]
    d = client.get(f"/api/agents/runs/{rid}").json()
    assert d["output"] == "something\n" and d["sessions"] == []
    assert client.get("/api/agents/runs/999999").status_code == 404
    assert client.get("/api/agents/a/Bad!/runs").status_code == 400


def test_activity_merges_events_and_failed_runs(client, tmp_path):
    sidus_run("a1", PY, "-c", "import sys; sys.exit(1)", cwd=tmp_path)
    sidus_run("event", "--agent", "a2", "hello")
    items = client.get("/api/agents/activity").json()["items"]
    assert [i["kind"] for i in items] == ["event", "run"]
    assert {a["name"] for a in client.get("/api/agents").json()["agents"]} == {"a1", "a2"}  # a2 only reported
    assert [i["agent"] for i in client.get("/api/agents/activity?agent=a1").json()["items"]] == ["a1"]


def test_lost_runs(client):
    api.con().execute("INSERT INTO runs (agent, started, status, pid) VALUES ('ghost', ?, 'running', 999999)", (time.time(),))
    d = client.get("/api/agents").json()
    ghost = next(a for a in d["agents"] if a["name"] == "ghost")
    assert ghost["state"] == "failed" and ghost["last_run"]["status"] == "lost"


def test_run_now_and_pause(client, crontab, monkeypatch, tmp_path):
    crontab(CRONTAB)
    started = []
    monkeypatch.setattr(cron, "start", lambda command, env=None, cwd=None: started.append((command, env)) or 1)
    assert client.post("/api/agents/a/personalizer/run").json()["how"] == "crontab"
    assert "sidus-run personalizer" in started[0][0] and started[0][1] == {"MAILTO": ""}
    # Not in the crontab: repeat its last command under the wrapper.
    sidus_run("by-hand", "echo", "hi there", cwd=tmp_path)
    assert client.post("/api/agents/a/by-hand/run").json()["how"] == "last command"
    assert started[1][0].endswith("sidus-run by-hand -- echo 'hi there'") and f"cd {tmp_path}" in started[1][0]
    assert client.post("/api/agents/a/nobody/run").status_code == 404
    api.con().execute("INSERT INTO runs (agent, started, status, pid) VALUES ('busy', ?, 'running', ?)", (time.time(), os.getpid()))
    api.con().execute("INSERT INTO agents (name, command, first_seen, last_seen) VALUES ('busy', 'true', 0, 0)")
    assert client.post("/api/agents/a/busy/run").status_code == 409

    assert client.post("/api/agents/a/personalizer/pause", json={"paused": True}).json() == {"paused": True}
    assert next(a for a in client.get("/api/agents").json()["agents"] if a["name"] == "personalizer")["state"] == "paused"


def test_forget(client, crontab, tmp_path):
    crontab(CRONTAB)
    sidus_run("old-job", PY, "-c", "print(1)", cwd=tmp_path)
    rid = api.q("SELECT id FROM runs")[0]["id"]
    assert (adb.output_dir(settings.data_dir) / f"{rid}.log").exists()
    assert client.delete("/api/agents/a/personalizer").status_code == 409  # still scheduled
    assert client.delete("/api/agents/a/old-job").json() == {"ok": True}
    assert not api.q("SELECT * FROM runs") and not (adb.output_dir(settings.data_dir) / f"{rid}.log").exists()


def test_shim_runs_the_wrapper(tmp_path):
    shim = api.write_shim()
    assert os.access(shim, os.X_OK)
    r = subprocess.run([str(shim), "shim-test", "--", "echo", "via shim"], capture_output=True, text=True, timeout=30,
                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    assert r.returncode == 0 and r.stdout == "via shim\n"
    assert api.q("SELECT agent FROM runs") == [{"agent": "shim-test"}]


def test_needs_sign_in(anon):
    assert anon.get("/api/agents").status_code == 401
    assert anon.post("/api/agents/a/x/run").status_code == 401


# ---------- replies ----------

ASK = ("from sidus.agents.report import report, replies; import json; "
       "print(json.dumps([(r['text'], r['question']) for r in replies()])); "
       "report('GTM ready. Approve or say what to change.', reply=True, link='/tmp/gtm.md')")


def test_reply_to_a_question_wakes_the_agent_and_is_read_once(client, monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(cron, "start", lambda command, env=None, cwd=None: started.append(command) or 1)
    r = sidus_run("startup", "--", PY, "-c", ASK, cwd=tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "[]"
    ask = client.get("/api/agents").json()["needs"][0]
    assert ask["reply"] == 1 and ask["level"] == "attention" and ask["link"] == "/tmp/gtm.md"
    assert next(a for a in client.get("/api/agents").json()["agents"] if a["name"] == "startup")["accepts_replies"]

    assert client.post(f"/api/agents/events/{ask['id']}/reply", json={"text": "  "}).status_code == 409
    out = client.post(f"/api/agents/events/{ask['id']}/reply", json={"text": "Drop Reddit."}).json()
    assert out == {"agent": "startup", "status": "started"}
    assert started and "sidus-run startup" in started[0]
    assert client.get("/api/agents").json()["needs"] == []           # answered = no longer waiting
    assert client.post(f"/api/agents/events/{ask['id']}/reply", json={"text": "again"}).status_code == 409
    items = client.get("/api/agents/activity?agent=startup").json()["items"]
    assert items[0]["kind"] == "reply" and items[0]["text"] == "Drop Reddit." and items[0]["taken"] is None

    r = sidus_run("startup", "--", PY, "-c", ASK, cwd=tmp_path)       # the next run reads it, once
    assert json.loads(r.stdout.splitlines()[0]) == [["Drop Reddit.", "GTM ready. Approve or say what to change."]]
    r = sidus_run("startup", "--", PY, "-c", ASK, cwd=tmp_path)
    assert r.stdout.strip() == "[]"


def test_plain_events_take_no_reply_and_messages_need_opt_in(client, monkeypatch, tmp_path):
    monkeypatch.setattr(cron, "start", lambda command, env=None, cwd=None: 1)
    sidus_run("event", "--agent", "plain", "--level", "attention", "Refund request")
    ev = client.get("/api/agents").json()["needs"][0]
    assert client.post(f"/api/agents/events/{ev['id']}/reply", json={"text": "hi"}).status_code == 409
    assert client.post("/api/agents/a/plain/message", json={"text": "hi"}).status_code == 409
    assert client.post("/api/agents/events/999999/reply", json={"text": "hi"}).status_code == 404

    sidus_run("event", "--agent", "talker", "--reply", "Which niche?")
    api.con().execute("INSERT INTO runs (agent, started, status, pid) VALUES ('talker', ?, 'running', ?)", (time.time(), os.getpid()))
    assert client.post("/api/agents/a/talker/message", json={"text": "Keep going"}).json()["status"] == "running"
    r = sidus_run("replies", "--agent", "talker")
    assert [json.loads(line)["text"] for line in r.stdout.splitlines()] == ["Keep going"]
    assert sidus_run("replies", "--agent", "talker").stdout == ""


def test_old_database_gains_the_reply_column(tmp_path):
    import sqlite3
    path = tmp_path / "agents.db"
    old = sqlite3.connect(path)
    old.executescript("""CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent TEXT NOT NULL,
                         run_id INTEGER, level TEXT NOT NULL, text TEXT NOT NULL, link TEXT, dismissed REAL);
                         INSERT INTO events (ts, agent, level, text) VALUES (1, 'a', 'info', 'old');""")
    old.close()
    db = adb.connect(path)
    assert db.execute("SELECT reply FROM events").fetchone()[0] == 0
    adb.add_event(db, "a", "new?", reply=True)
    assert tuple(db.execute("SELECT level, reply FROM events WHERE text = 'new?'").fetchone()) == ("attention", 1)


# ---------- editing the crontab ----------

@pytest.fixture
def fake_crontab(tmp_path, monkeypatch):
    """A `crontab` command on PATH that keeps the crontab in a file, and cron.jobs reading it."""
    store = tmp_path / "crontab.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "crontab").write_text(f"""#!/bin/sh
if [ "$1" = "-l" ]; then [ -f {store} ] && cat {store} && exit 0; echo "no crontab for test" >&2; exit 1; fi
if [ "$1" = "-" ]; then cat > {store}; exit 0; fi
exit 2
""")
    (bin_dir / "crontab").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(cron, "jobs", lambda max_age=0: cron.parse(store.read_text() if store.exists() else "", "crontab"))
    monkeypatch.setattr(api, "on_path", lambda: "/usr/local/bin/sidus-run")
    return store


def test_add_edit_remove_job(client, fake_crontab, workspace):
    fake_crontab.write_text("MAILTO=\"\"\n0 1 * * * /usr/bin/other\n")
    r = client.post("/api/agents/jobs", json={"name": "nightly", "schedule": {"type": "daily", "time": "02:30"},
                                              "cwd": str(workspace), "command": "python job.py --all"})
    assert r.status_code == 200, r.text
    line = r.json()["line"]
    assert line.startswith(f"30 2 * * * cd {workspace} && ") and "/usr/local/bin/sidus-run nightly -- python job.py --all >/dev/null 2>&1" in line
    text = fake_crontab.read_text()
    assert text.startswith('MAILTO=""\n0 1 * * * /usr/bin/other\n') and text.endswith(line + "\n")
    job = cron.for_agent("nightly")
    assert job and job.describe() == "Every day at 02:30"

    # the same name twice is refused
    again = client.post("/api/agents/jobs", json={"name": "nightly", "schedule": {"type": "minutes", "every": 15},
                                                  "cwd": str(workspace), "command": "x"})
    assert again.status_code == 409

    r = client.put("/api/agents/a/nightly/job", json={"line": line, "schedule": {"type": "minutes", "every": 15}})
    assert r.status_code == 200, r.text
    line2 = r.json()["line"]
    assert line2.startswith("*/15 * * * * cd ") and cron.for_agent("nightly").line == line2

    # a stale line (page loaded before the change) is refused
    assert client.put("/api/agents/a/nightly/job", json={"line": line, "schedule": {"type": "hourly", "minute": 5}}).status_code == 409
    # the command must keep sidus-run <name>
    bad = client.put("/api/agents/a/nightly/job", json={"line": line2, "command": "python job.py"})
    assert bad.status_code == 409 and "sidus-run nightly" in bad.json()["detail"]

    assert client.post("/api/agents/a/nightly/job/remove", json={"line": line2}).status_code == 200
    assert fake_crontab.read_text() == 'MAILTO=""\n0 1 * * * /usr/bin/other\n'
    backups = sorted((settings.data_dir / "agents" / "crontab-backups").iterdir())
    assert backups and backups[-1].read_text().endswith(line2 + "\n")


def test_add_job_checks_input(client, fake_crontab, workspace, tmp_path):
    def add(**kw):
        body = {"name": "j", "schedule": {"type": "hourly", "minute": 0}, "cwd": str(workspace), "command": "true", **kw}
        return client.post("/api/agents/jobs", json=body)
    assert add(name="Bad Name").status_code == 400
    assert add(cwd=str(tmp_path)).status_code == 400            # outside the workspaces
    assert add(command="a\nb").status_code == 409
    assert add(schedule={"type": "once", "at": "2030-01-01T00:00"}).status_code == 409
    assert add(schedule={"type": "cron", "expr": "61 * * * *"}).status_code == 409
    assert add(schedule={"type": "minutes", "every": 7}).status_code == 409
    assert not fake_crontab.exists()
    assert add().status_code == 200 and fake_crontab.read_text().count("\n") == 1


def test_track_existing_line(client, fake_crontab):
    fake_crontab.write_text("*/10 * * * * /root/scripts/sync.sh go >/dev/null 2>&1\n")
    other = client.get("/api/agents").json()["other_jobs"]
    assert other[0]["name"] == "sync" and other[0]["editable"]
    r = client.post("/api/agents/track", json={"line": other[0]["line"], "name": "sync"})
    assert r.status_code == 200, r.text
    assert fake_crontab.read_text() == "*/10 * * * * /usr/local/bin/sidus-run sync -- /root/scripts/sync.sh go >/dev/null 2>&1\n"
    assert client.post("/api/agents/track", json={"line": other[0]["line"], "name": "sync"}).status_code == 409


def test_suggestion_tracks_compound_system_lines(monkeypatch):
    monkeypatch.setattr(api, "on_path", lambda: "/usr/local/bin/sidus-run")
    jobs = cron.parse("13 6 * * * root test -x /usr/sbin/anacron || { cd / && run-parts --report /etc/cron.daily; }\n"
                      "7 * * * * root cd / && run-parts --report /etc/cron.hourly\n"
                      "9 3 * * 0 root test -e /run/systemd/system || SERVICE_MODE=1 /sbin/e2scrub_all_cron\n",
                      "/etc/crontab", system=True)
    assert api._suggest(jobs[0]) == ("13 6 * * * root /usr/local/bin/sidus-run cron.daily -- /bin/sh -c "
                                     "'test -x /usr/sbin/anacron || { cd / && run-parts --report /etc/cron.daily; }'")
    assert api._suggest(jobs[1]) == "7 * * * * root cd / && /usr/local/bin/sidus-run cron.hourly -- run-parts --report /etc/cron.hourly"
    assert api._job_name(jobs[2]) == "e2scrub_all_cron"
    assert not cron.parse("x", "f")  # (sanity) a junk line is ignored


def test_scheduled_tasks_show_on_the_page(client, monkeypatch):
    from sidus import schedules
    task = {"id": "t1", "name": "Nightly tests", "agent": "codex", "enabled": True, "cwd": "/x",
            "schedule": {"type": "daily", "time": "09:00"}, "next_run": time.time() + 3600}
    monkeypatch.setattr(schedules, "tasks", lambda: [task])
    monkeypatch.setattr(schedules, "runs", lambda tid: [{"at": time.time() - 60, "result": "error", "detail": "Folder not found: /x"}])
    d = client.get("/api/agents").json()
    assert d["tasks"][0]["summary"] == "Every day at 09:00" and d["tasks"][0]["agent"] == "codex"
    assert [i for i in d["needs"] if i["kind"] == "task"][0]["text"] == "Folder not found: /x"
    assert api.counts()["failing"] == 1
    task["enabled"] = False
    assert api.counts()["failing"] == 0
