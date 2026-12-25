"""Files a sandbox can write and Sidus reads outside it: pipes, links, folders and junk in their place."""
import json
import os
import signal

import pytest

from sidus import files, sessions
from sidus.config import settings
from sidus.pm import api, runner

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def no_hanging():
    def stop(*_):
        raise AssertionError("blocked on a file")
    old = signal.signal(signal.SIGALRM, stop)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "claude_dir", tmp_path / "claude")
    monkeypatch.setattr(sessions, "_open_transcripts", {})
    d = tmp_path / "claude" / "projects" / "p"
    d.mkdir(parents=True)
    return d


def line(text="hi", **more):
    return json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": text}, **more}) + "\n"


def listed():
    idx = sessions.Index()
    return idx, idx.list()


@pytest.mark.parametrize("plant", ["fifo", "folder", "dangling", "outside", "device"])
def test_something_else_named_like_a_log(logs, tmp_path, plant):
    bad = logs / f"{SID}.jsonl"
    outside = tmp_path / "outside.jsonl"
    outside.write_text(line("SECRET"))
    {"fifo": lambda: os.mkfifo(bad), "folder": bad.mkdir, "dangling": lambda: bad.symlink_to(tmp_path / "gone"),
     "outside": lambda: bad.symlink_to(outside), "device": lambda: bad.symlink_to("/dev/zero")}[plant]()
    idx, found = listed()
    assert found == [] and idx.get(SID) is None
    assert sessions.transcript(sessions.Session(SID, bad, "p")) == []
    assert api._transcript_path(SID) is None
    other = logs.parent / "q"   # it doesn't take the real log's place
    other.mkdir()
    (other / f"{SID}.jsonl").write_text(line())
    idx._last_scan = 0
    assert [s["id"] for s in idx.list()] == [SID]
    assert api._transcript_path(SID) == other / f"{SID}.jsonl"


def test_a_log_swapped_for_a_pipe_after_it_was_read(logs):
    p = logs / f"{SID}.jsonl"
    p.write_text(line())
    idx, _ = listed()
    s = idx.get(SID)
    assert sessions.transcript(s)
    p.unlink()
    os.mkfifo(p)
    idx._last_scan = 0
    idx.list()
    assert sessions.transcript(s) == []


def test_junk_in_a_log(logs):
    deep = "[" * 3000 + "]" * 3000
    nested = {}
    for _ in range(900):
        nested = {"a": nested}
    reply = {"type": "assistant", "timestamp": 5, "message": {"id": [1], "model": 7, "usage": {"input_tokens": "x"}, "content": [
        {"type": "text", "text": 3}, {"type": "tool_use", "id": "t", "name": 5, "input": nested}]}}
    (logs / f"{SID}.jsonl").write_text(
        '{"type": "user", "x": %s}\n' % deep + json.dumps(reply) + "\n" + line(cwd=5, gitBranch=["b"])
        + line([{"type": "text", "text": 1}]) + '{"type": "cost-state", "totalCostUSD": NaN}\n'
        + '{"type": "custom-title", "customTitle": 9}\n' + line("half \ud800")
        + json.dumps({"type": "user", "message": [1]}) + "\n" + line("end", timestamp="9999-99"))
    (logs / "bad\udcff.jsonl").write_text(line())
    deep_dir = logs
    for _ in range(200):
        deep_dir = deep_dir / "d"
        deep_dir.mkdir()
    idx, found = listed()
    json.dumps(found, allow_nan=False).encode()
    assert [s["id"] for s in found] == [SID] and found[0]["prompts"] == 3
    items = sessions.transcript(idx.get(SID))
    json.dumps(items, ensure_ascii=False, allow_nan=False).encode()
    assert [i["text"] for i in items if i["role"] == "user"] == ["hi", "half ?", "end"]


def test_long_lines_and_huge_files_are_bounded(logs, monkeypatch):
    monkeypatch.setattr(sessions, "LINE_MAX", 200)
    monkeypatch.setattr(sessions, "LOG_MAX", 1000)
    p = logs / f"{SID}.jsonl"
    p.write_text(line("x" * 500) + line("after"))
    os.truncate(p, 1 << 40)   # a sparse terabyte
    idx, found = listed()
    assert [s["first_prompt"] for s in found] == ["after"]
    assert [i["text"] for i in sessions.transcript(idx.get(SID))] == ["after"]


def test_names_that_arent_utf8(tmp_path, monkeypatch):
    (tmp_path / "bad\udcff.md").write_text("x")
    (tmp_path / "ok.md").write_text("x")
    monkeypatch.setattr(settings, "workspaces", [str(tmp_path)])
    monkeypatch.setattr(settings, "context_dir", str(tmp_path))
    from sidus import context
    assert context.files() == ["ok.md"]
    assert [e["name"] for e in files.listing(str(tmp_path))["entries"]] == ["ok.md"]
    notes = runner.handoff_dir(tmp_path, {"id": "pm"})
    notes.mkdir(parents=True)
    (notes / "z\udcff.md").write_text("x")
    assert runner.latest_note(tmp_path, {"id": "pm"}) is None


def test_a_download_swapped_after_the_check(client, workspace, tmp_path, monkeypatch):
    p = workspace / "swap.txt"
    secret = tmp_path / "secret"
    secret.write_text("SECRET")
    real = files.download_path
    for plant in (lambda: p.symlink_to(secret), lambda: os.mkfifo(p)):
        p.unlink(missing_ok=True)
        p.write_text("fine")

        def swap(path):
            out = real(path)
            p.unlink()
            plant()
            return out
        monkeypatch.setattr(files, "download_path", swap)
        for route in ("view", "download"):
            r = client.get(f"/api/files/{route}", params={"path": str(p)})
            assert r.status_code == 404 and "SECRET" not in r.text
            p.unlink()
            p.write_text("fine")
    p.unlink()
