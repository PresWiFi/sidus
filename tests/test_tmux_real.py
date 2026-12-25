"""Against a real tmux server on the test socket."""
import shutil
import time

import psutil
import pytest

from sidus import tmux
from conftest import WORKSPACE

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux isn't installed")


def until(fn, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := fn():
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture
def tab(tmp_path, monkeypatch):
    def start(script, name="real-1"):
        exe = tmp_path / "fake-agent"
        exe.write_text("#!/bin/bash\n" + script)
        exe.chmod(0o755)
        monkeypatch.setattr(tmux.settings, "opencode_cmd", str(exe))
        tmux.new_session(str(WORKSPACE), agent="opencode", name=name, prompt="hi", unattended=True)
        return name
    yield start
    tmux.run("kill-server", check=False)


@pytest.mark.parametrize("code", [0, 1])
def test_exit_code_is_recorded(tab, code):
    name = tab(f"exit {code}\n")
    s = until(lambda: next((s for s in tmux.list_sessions() if s["name"] == name and s["exit"] is not None), None))
    assert s["exit"] == code and s["agent"] == "opencode"


def test_stop_ends_what_the_agent_started(tab, tmp_path):
    pid = tmp_path / "pid"
    # A command that ignores the hangup a closing tab sends.
    name = tab(f"(trap '' HUP; echo $BASHPID > {pid}.t; mv {pid}.t {pid}; while :; do sleep 0.2; done) &\nwait\n")
    child = int(until(lambda: pid.exists() and pid.read_text()))
    assert psutil.pid_exists(child)
    tmux.stop(name, wait=1)
    until(lambda: not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE)
    assert name not in {s["name"] for s in tmux.list_sessions()}


@pytest.mark.parametrize("send", [lambda n: tmux.send_text(n, "hello"),
                                  lambda n: tmux.send_message(n, "hello"),
                                  lambda n: tmux.send_key(n, "Escape")], ids=["text", "message", "key"])
def test_sent_input_counts_as_activity(tab, send):
    name = tab("sleep 60\n")

    def activity():
        return next(s for s in tmux.list_sessions() if s["name"] == name)["activity"]

    before = activity()
    time.sleep(1.1)   # tmux times are whole seconds
    send(name)
    assert activity() > before
