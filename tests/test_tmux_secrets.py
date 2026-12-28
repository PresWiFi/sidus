"""Secrets reach a tab without appearing on any command line."""
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import psutil
import pytest

from sidus import tmux
from sidus.config import settings
from sidus.pm import sandbox

DUMMY = "dummy-secret-5b1f 'q' $HOME"
MARK = "dummy-secret-5b1f"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux isn't installed")
def test_secret_reaches_the_tab_but_no_command_line(tmp_path, monkeypatch):
    base = ["tmux", "-S", str(tmp_path / "t.sock"), "-f", "/dev/null"]   # its own server, not yet started
    monkeypatch.setattr(tmux, "base_cmd", lambda: base)
    seen, lines = tmp_path / "seen", []
    real = subprocess.run

    def record(args, *a, **kw):
        lines.append(" ".join(args))
        return real(args, *a, **kw)

    monkeypatch.setattr(tmux.subprocess, "run", record)
    monkeypatch.setattr(tmux, "claude_command",
                        lambda *a, **kw: f'printf %s "$CLAUDE_CODE_OAUTH_TOKEN" > {shlex.quote(str(seen))}; sleep 30')
    folder = settings.data_dir / "secrets"
    before = set(folder.glob("*"))   # other tests mock tmux, so theirs are never read
    try:
        tmux.new_session(str(tmp_path), extra_env={"CLAUDE_CODE_OAUTH_TOKEN": DUMMY})
        end = time.time() + 10
        while not (seen.exists() and seen.read_text() == DUMMY) and time.time() < end:
            time.sleep(0.05)
        assert seen.read_text() == DUMMY
        running = [" ".join(p.info["cmdline"] or []) for p in psutil.process_iter(["cmdline"])]
        assert any(str(tmp_path / "t.sock") in c for c in running)   # the server is among them
        assert not [c for c in [*lines, *running] if MARK in c]
        assert set(folder.glob("*")) == before
    finally:
        real([*base, "kill-server"], capture_output=True)


def test_box_prefix_passes_values_without_arguments(tmp_path, monkeypatch):
    """env's own arguments hold the name only; the value still arrives."""
    box = sandbox.Box(home=tmp_path, state=tmp_path, cwd=str(tmp_path))
    monkeypatch.setattr(box, "args", lambda: ["/usr/bin/env"])
    text = box.prefix(["SOME_KEY", "UNSET_KEY"])
    # Print env's arguments as bash expands them, then run it.
    env = {**os.environ, "SOME_KEY": DUMMY, "OTHER": "x"}
    shown = subprocess.run(["bash", "-c", f"printf '%s\\n' {text}"], env=env, capture_output=True, text=True, check=True).stdout
    assert MARK not in shown
    out = subprocess.run(["bash", "-c", text], env=env, capture_output=True, text=True, check=True).stdout
    got = out.splitlines()
    assert f"SOME_KEY={DUMMY}" in got and "UNSET_KEY=" in got and not any(x.startswith("OTHER=") for x in got)
