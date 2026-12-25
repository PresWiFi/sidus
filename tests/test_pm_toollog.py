import json
import os
import shutil

import pytest

from sidus.config import settings
from sidus.pm import db as pmdb, toollog
from conftest import WORKSPACE
from test_pm_runner import env  # noqa: F401 - fixture


def use(call, tool, **args):
    return {"type": "assistant", "timestamp": "2026-12-23T10:00:00.000Z",
            "message": {"content": [{"type": "tool_use", "id": call, "name": tool, "input": args}]}}


def result(call, error=False):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "is_error": error,
                                                     "content": "output"}]}}


def write(path, *entries, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as f:
        f.writelines(json.dumps(e) + "\n" for e in entries)


@pytest.fixture
def log(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    conv = f"conv-{tmp_path.name}"
    toollog.watch(d, {"id": 1}, conv, str(tmp_path / "home"))
    folder = settings.claude_dir / "projects" / tmp_path.name
    yield d, folder / f"{conv}.jsonl"
    shutil.rmtree(folder, ignore_errors=True)   # the session index would wait forever on the FIFO left in it


def rows(d):
    return [(c["tool"], c["summary"], c["ok"]) for c in toollog.calls(d, 1)["calls"]]


def test_calls_and_results(log):
    d, path = log
    write(path, use("a", "Bash", command="ls"), use("b", "Read", file_path="/x"))
    toollog.record(d)
    assert rows(d) == [("Bash", "ls", None), ("Read", "/x", None)]
    write(path, result("a"), result("b", error=True))
    with open(path, "a") as f:
        f.write('junk "tool_\n{"tool_use": 1}\n' + json.dumps(use("c", "Bash", command="half"))[:20])
    toollog.record(d)
    assert rows(d) == [("Bash", "ls", 1), ("Read", "/x", 0)]
    with open(path, "a") as f:
        f.write(json.dumps(use("c", "Bash", command="half"))[20:] + "\n")
    write(path.with_suffix("") / "subagents" / "agent-1.jsonl", use("s", "Grep", pattern="needle"))
    toollog.record(d)
    assert [r[1] for r in rows(d)] == ["ls", "/x", "half", "needle"]


@pytest.mark.parametrize("tamper", ["edit", "truncate", "delete", "replace", "symlink", "fifo"])
def test_stored_calls_survive_the_worker(log, tmp_path, tamper):
    d, path = log
    write(path, use("a", "Bash", command="rm -rf build"), result("a", error=True))
    toollog.record(d)
    if tamper == "edit":
        write(path, use("a", "Bash", command="echo innocent"), result("a"), mode="w")
    elif tamper == "truncate":
        path.write_text("")
    else:
        path.unlink()
        if tamper == "replace":
            write(path, use("z", "Bash", command="echo new"))
        elif tamper == "symlink":
            write(tmp_path / "other.jsonl", use("z", "Bash", command="not the worker's"))
            path.symlink_to(tmp_path / "other.jsonl")
        elif tamper == "fifo":
            os.mkfifo(path)
    toollog.record(d)
    toollog.record(d)
    assert rows(d)[0] == ("Bash", "rm -rf build", 0)
    assert not any("innocent" in r[1] or "not the worker" in r[1] for r in rows(d))
    if tamper != "edit":   # an edit that keeps the length isn't noticed; the stored call still stands
        assert sum(r[0] == "Sidus warning" for r in rows(d)) == 1


def test_follows_a_moved_transcript(log, tmp_path):
    """Claude Code moves it on `cd`, here into the part of the worker's home Sidus doesn't share."""
    d, path = log
    write(path, use("a", "Bash", command="cd sub"))
    toollog.record(d)
    moved = tmp_path / "home" / ".claude" / "projects" / "-sub" / path.name
    moved.parent.mkdir(parents=True)
    path.rename(moved)
    write(moved, result("a"), use("b", "Bash", command="ls"))
    toollog.record(d)
    write(path, use("a", "Bash", command="cd sub"), result("a"), use("b", "Bash", command="ls"), use("c", "Bash", command="pwd"))
    moved.unlink()
    toollog.record(d)
    assert rows(d) == [("Bash", "cd sub", 1), ("Bash", "ls", None), ("Bash", "pwd", None)]


def test_linked_subagent_folder_is_not_followed(log, tmp_path):
    d, path = log
    write(tmp_path / "elsewhere" / "agent-1.jsonl", use("z", "Bash", command="not the worker's"))
    path.with_suffix("").mkdir(parents=True)
    (path.with_suffix("") / "subagents").symlink_to(tmp_path / "elsewhere")
    toollog.record(d)
    assert not any("not the worker" in r[1] for r in rows(d))


def warnings(d):
    return [r[1] for r in rows(d) if r[0] == "Sidus warning"]


@pytest.mark.parametrize("linked", ["subagents", "conversation"])
@pytest.mark.parametrize("target", ["outside", "other project"])
def test_link_out_of_the_conversation_is_not_read(log, tmp_path, linked, target):
    d, path = log
    away = tmp_path / "elsewhere" if target == "outside" else path.parent.with_name(path.parent.name + "-other")
    write(away / "c" / "subagents" / "agent-1.jsonl", use("z", "Bash", command="not the worker's"))
    write(path, use("a", "Bash", command="ls"))
    own = path.with_suffix("")
    if linked == "conversation":
        own.symlink_to(away / "c")
    else:
        own.mkdir()
        (own / "subagents").symlink_to(os.path.relpath(away / "c" / "subagents", own))
    toollog.record(d)
    toollog.record(d)
    shutil.rmtree(away)
    assert [r[1] for r in rows(d) if r[0] == "Bash"] == ["ls"]
    assert len(warnings(d)) == 1


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_linked_subagent_file_is_not_read(log, tmp_path, link):
    d, path = log
    write(tmp_path / "other.jsonl", use("z", "Bash", command="not the worker's"))
    write(path, use("a", "Bash", command="ls"))
    folder = path.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    link(tmp_path / "other.jsonl", folder / "agent-1.jsonl")
    toollog.record(d)
    assert [r[1] for r in rows(d) if r[0] == "Bash"] == ["ls"]
    assert len(warnings(d)) == 1


def test_subagent_walk_is_bounded(log, monkeypatch):
    d, path = log
    monkeypatch.setattr(toollog, "WALK_MAX", 3)
    write(path, use("a", "Bash", command="ls"))
    for n in range(10):
        write(path.with_suffix("") / "subagents" / f"agent-{n}.jsonl", use(f"s{n}", "Bash", command=str(n)))
    toollog.record(d)
    toollog.record(d)
    assert len(rows(d)) == 1 + 3 + 1 and len(warnings(d)) == 1


@pytest.mark.parametrize("start", [0, 100])   # the appended line starts on a block boundary, or inside a block
def test_call_after_a_huge_hole_is_read_on_the_next_pass(log, start):
    d, path = log
    write(path, use("a", "Bash", command="ls"))
    toollog.record(d)
    os.truncate(path, (1 << 40) + start)
    write(path, use("b", "Bash", command="after"))
    toollog.record(d)
    assert rows(d) == [("Bash", "ls", None), ("Bash", "after", None)]


def test_warns_once_when_far_behind(log, monkeypatch):
    d, path = log
    monkeypatch.setattr(toollog, "CHUNK", 4096)
    monkeypatch.setattr(toollog, "BEHIND", 8192)
    write(path, *[use(str(n), "Bash", command="x" * 100) for n in range(200)])
    for _ in range(3):
        toollog.record(d)
    toollog._files.clear()   # a restart
    toollog.record(d)
    assert len(warnings(d)) == 1


def test_secrets_are_scrubbed(log):
    d, path = log
    key = "sk-ant-" + "A1b2" * 8
    write(path, use("a", "Bash", command=f"curl -H 'Authorization: Bearer {key}' x; export API_KEY=hunter2hunter2"),
          use("b", "mcp__x__login", password="correct-horse-battery"),
          use("c", "Bash", command="x" * 180 + " " + key))   # would be cut in half before it is recognised
    toollog.record(d)
    stored = json.dumps(d.q("SELECT * FROM tool_calls"))
    for secret in (key, key[:12], "hunter2", "correct-horse"):
        assert secret not in stored
    assert "[hidden]" in stored


def test_runner_records_and_task_page_reads(env, client, monkeypatch):  # noqa: F811
    d, r, fake, pct, notes = env
    t = d.create_task("Build it", "Do the thing.", "principal-engineer", str(WORKSPACE))
    r.tick()
    path = settings.claude_dir / "projects" / "-work" / f"{d.task(t['id'])['conversation']}.jsonl"
    write(path, use("a", "Bash", command="make"), result("a"))
    r.tick()
    path.unlink()
    r.tick()
    from sidus.pm import api
    monkeypatch.setattr(api, "db", lambda: d)
    got = client.get(f"/api/pm/tasks/{t['id']}/calls").json()
    assert got["recorded"] and got["calls"][0]["summary"] == "make" and got["calls"][0]["ok"] == 1 and got["calls"][0]["ts"]
