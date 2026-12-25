import shutil
import sqlite3
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from sidus import store, tmux
from sidus.config import settings


@pytest.fixture
def ctx(workspace):
    d = workspace / "context"
    d.mkdir()
    yield d
    shutil.rmtree(d)
    for p in store.projects():
        store.delete_project(p["id"])


def url(name):
    return f"/api/context/file?name={name}"


def test_read_save_conflict(client, anon, ctx):
    assert anon.get(url("general.md")).status_code == 401
    assert client.get(url("general.md")).json() == {"name": "general.md", "text": "", "hash": ""}
    assert client.get(url("no.md")).status_code == 404
    r = client.put(url("general.md"), json={"text": "one\n", "base_hash": ""})
    assert r.status_code == 200
    h = r.json()["hash"]
    assert client.get(url("general.md")).json() == {"name": "general.md", "text": "one\n", "hash": h}
    assert client.put(url("general.md"), json={"text": "x"}).status_code == 422
    (ctx / "general.md").write_text("by an agent\n")
    for base in (h, ""):
        assert client.put(url("general.md"), json={"text": "two", "base_hash": base}).status_code == 409
    assert (ctx / "general.md").read_text() == "by an agent\n"
    h = client.get(url("general.md")).json()["hash"]
    assert client.put(url("general.md"), json={"text": "two", "base_hash": h}).status_code == 200
    assert [p.name for p in ctx.iterdir()] == ["general.md"]


def test_traversal(client, ctx, workspace):
    outside = workspace / "secret.md"
    outside.write_text("secret")
    (ctx / "link.md").symlink_to(outside)
    (ctx / "a.txt").write_text("a")
    try:
        for name in ("../secret.md", str(outside), "link.md", "a.txt", ".x.md", "sub/a.md", "a%00.md", ""):
            assert client.get(url(name)).status_code in (400, 403), name
            r = client.put(url(name), json={"text": "x", "base_hash": ""})
            assert r.status_code in (400, 403), name
        assert outside.read_text() == "secret"
        assert client.get("/api/context").json()["files"] == []
    finally:
        outside.unlink()


def test_project_file(client, ctx):
    (ctx / "_template.md").write_text("## Notes\n")
    (ctx / "INDEX.md").write_text("# Index")
    (ctx / "old.md").write_text("old")
    p = store.add_project("My Lab!")
    assert client.get("/api/context").json()["projects"][0] == {
        "id": p["id"], "name": "My Lab!", "color": "", "file": "my-lab.md", "exists": False}
    api = f"/api/context/project/{p['id']}"
    for _ in range(2):
        assert client.post(api, json={}).json()["file"] == "my-lab.md"
    assert (ctx / "my-lab.md").read_text() == "## Notes\n"
    assert (ctx / "INDEX.md").read_text() == "# Index\n- [My Lab!](my-lab.md)\n"
    store.update_project(p["id"], name="Renamed")
    assert store.project(p["id"])["context_file"] == "my-lab.md"
    assert client.post(api, json={"file": "old.md"}).status_code == 200
    assert store.project(p["id"])["context_file"] == "old.md"
    assert client.post(api, json={"file": "no.md"}).status_code == 404
    assert client.post(api, json={"file": "../x.md"}).status_code == 400
    assert client.post("/api/context/project/999", json={}).status_code == 404


def test_new_chat_is_told_to_read(client, ctx, workspace, monkeypatch):
    calls = []
    monkeypatch.setattr(tmux, "run", lambda *a, **k: calls.append(a) or "")
    (ctx / "general.md").write_text("g")
    (ctx / "alpha.md").write_text("a")
    p = store.add_project("Alpha", instructions="Be brief.")

    def prompt(**kw):
        calls.clear()
        tmux.new_session(str(workspace), **kw)
        words = shlex.split(next(c for c in calls if c[0] == "new-session")[-1].split("; tmux")[0])
        return words[words.index("--append-system-prompt") + 1] if "--append-system-prompt" in words else ""

    text = prompt(project_id=p["id"])
    assert "Be brief." in text
    assert f"Read these first: {(ctx / 'general.md').resolve()}" in text
    assert f"Read these first: {(ctx / 'alpha.md').resolve()}" in text
    assert "general.md" in prompt() and "alpha.md" not in prompt()
    assert "Read these first" not in prompt(unattended=True)


def test_column_is_added(tmp_path):
    db = sqlite3.connect(tmp_path / "sidus.db")
    db.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, instructions TEXT "
               "NOT NULL DEFAULT '', folder TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT '', created REAL NOT NULL)")
    db.commit()
    db.close()
    code = "from sidus import store; assert store.add_project('p')['context_file'] == ''"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parent.parent,
                   env={"SIDUS_DATA_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"})
