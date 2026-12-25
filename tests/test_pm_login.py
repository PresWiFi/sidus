"""Sidus renews the Claude sign-in itself. Claude Code is a fake that writes a new token, or doesn't."""
import subprocess
import time

import pytest

from sidus.config import settings
from sidus.pm import login as renewal, sandbox
from test_pm_runner import env  # noqa: F401
from test_pm_sandbox import login, on  # noqa: F401


@pytest.fixture
def renewing(on, env, login, monkeypatch):
    d, r, fake, pct, notes = env
    monkeypatch.setattr(sandbox, "_ok", True)
    jobs, runs = [], []
    r.automate, r.spawn = True, jobs.append
    r.renew = lambda: runs.append(1) or ""
    return d, r, fake, notes, login, jobs, runs


def test_runs_only_near_expiry(renewing):
    d, r, fake, notes, login, jobs, runs = renewing
    now = time.time()
    login(1)
    r.tick(now)
    assert not jobs
    login(4 / 60)
    r.renew = lambda: runs.append(1) or login(8, "tok-2") or ""
    r.tick(now)
    r.tick(now + 5)
    assert len(jobs) == 1                    # one at a time
    jobs.pop()()
    r.tick(now + 10)
    assert runs == [1] and not jobs and not r.sign_in.busy and r.sign_in.fails == 0
    told = [n for n in notes if n != "Morning briefing"]   # goes out if the test runs in its morning window
    assert any("renewed the Claude sign-in" in e["text"] for e in d.events()) and not told


def test_not_without_a_sign_in_or_the_sandbox(renewing, monkeypatch):
    d, r, fake, notes, login, jobs, runs = renewing
    login(-1)
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    r.tick()
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    (settings.claude_dir / ".credentials.json").unlink()
    r.tick()
    assert not jobs


def test_a_failure_is_retried_less_and_less_and_told_once(renewing):
    d, r, fake, notes, login, jobs, runs = renewing
    login(-1)
    now = time.time()
    for after in (0, 59, 61, 100, 182, 100_000):
        r.tick(now + after)
        while jobs:
            jobs.pop()()
    # The last tick is a day later, so the morning briefing may go out too, depending on the time of day.
    told = [n for n in notes if n != "Morning briefing"]
    assert len(runs) == 4 and told == ["Warning: the Claude sign-in wasn't renewed"]


def test_tasks_wait_for_a_renewal(renewing, monkeypatch):
    d, r, fake, notes, login, jobs, runs = renewing
    monkeypatch.setattr(r, "timeout", lambda: None)
    login(-1)
    r.renew = lambda: login(8, "tok-2") or ""
    t = d.create_task("T", "t", "engineer", "/usr")
    r.tick()
    assert d.task(t["id"])["status"] == "queued" and not fake.started
    jobs.pop()()
    r.tick()
    assert fake.started[0][1]["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-2"
    later = d.task(t["id"])["login_until"] + 10
    fake.live[f"task-{t['id']}"]["claude"]["status"] = "idle"
    r.tick(later)
    assert d.task(t["id"])["status"] == "running" and len(fake.started) == 1   # not restarted with the old token
    r.renew = lambda: login(24, "tok-3") or ""
    jobs.pop()()
    r.tick(later + 5)
    assert fake.started[1][1]["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-3"


def test_the_command(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(kw, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "bad token sk-ant-oat01-abcdefghijklmnop123")
    monkeypatch.setattr(renewal.subprocess, "run", run)
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "SIDUS_PASSWORD"):
        monkeypatch.setenv(name, "SECRET")
    assert "sk-ant" not in renewal.run_claude()
    assert seen["cmd"][:2] == [settings.claude_cmd, "-p"] and seen["cmd"][seen["cmd"].index("--tools") + 1] == ""
    assert "SECRET" not in seen["env"].values() and seen["env"]["CLAUDE_CONFIG_DIR"] == str(settings.claude_dir)
