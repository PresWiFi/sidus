import json

from sidus.sessions import Index


def _write(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.writelines(json.dumps(e) + "\n" for e in entries)


def _turn(n):
    at = {"timestamp": f"2026-01-01T00:00:0{n}Z"}
    return ({"type": "user", "message": {"content": f"prompt {n}"}, **at},
            {"type": "assistant", "requestId": f"r{n}", **at,
             "message": {"id": f"m{n}", "model": "claude-x", "usage": {"input_tokens": 100, "output_tokens": 100}}})


def test_moved_transcript_keeps_usage_and_history(tmp_path, monkeypatch):
    monkeypatch.setattr(Index, "root", property(lambda self: tmp_path))
    old, new = tmp_path / "shared", tmp_path / "own"
    _write(old / "abc.jsonl", *_turn(1))
    _write(old / "abc" / "subagents" / "agent-1.jsonl", _turn(2)[1])
    index = Index()

    def check(tokens, prompts, replies):
        index.refresh(max_age=0)
        s = index.sessions["abc"]
        assert s.tokens["input"] + s.tokens["output"] == tokens
        assert (s.prompts, s.replies, len(s.search)) == (prompts, replies, prompts)
        assert s.first_prompt == "prompt 1"

    check(400, 1, 1)
    new.mkdir()
    for name in ("abc.jsonl", "abc"):
        (old / name).rename(new / name)
    check(400, 1, 1)
    assert index.sessions["abc"].path == new / "abc.jsonl"
    _write(new / "abc.jsonl", *_turn(3))
    check(600, 2, 2)


def test_move_during_a_scan_keeps_the_session(tmp_path, monkeypatch):
    from sidus import sessions

    monkeypatch.setattr(Index, "root", property(lambda self: tmp_path))
    _write(tmp_path / "shared" / "abc.jsonl", *_turn(1))
    index = Index()
    index.refresh(max_age=0)
    (tmp_path / "own").mkdir()
    (tmp_path / "shared" / "abc.jsonl").rename(tmp_path / "own" / "abc.jsonl")
    with monkeypatch.context() as m:
        m.setattr(sessions, "_logs", lambda root: [])   # the listing missed it at both places
        index.refresh(max_age=0)
    index.refresh(max_age=0)
    assert index.sessions["abc"].tokens["input"] == 100
