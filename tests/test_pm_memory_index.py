"""The memory indexer: memory.tick()."""
import time
from types import SimpleNamespace

import pytest

from sidus.config import settings
from sidus.pm import automation, db as pmdb, goals, memory
from sidus.pm.memory import OWNER


@pytest.fixture
def env(tmp_path, monkeypatch):
    ctx = tmp_path / "context"
    ctx.mkdir()
    monkeypatch.setattr(settings, "context_dir", str(ctx))
    d = pmdb.DB(tmp_path / "pm.db")
    r = SimpleNamespace(d=d, base=tmp_path / "agents", ctx=ctx, path=tmp_path / "pm.db")
    automation.set_settings(d, {"memory": True})
    return r


def run(r, ticks=10):
    for _ in range(ticks):
        memory.tick(r, time.time())


def texts(r, word):
    return [x["text"] for x in memory.search(r.d, OWNER, word, 200)]


def records(r):
    return r.d.q("SELECT COUNT(*) AS n FROM mem_records")[0]["n"]


def test_off_by_default(env):
    r = env
    automation.set_settings(r.d, {"memory": False})
    assert automation.DEFAULTS["memory"] is False
    (r.ctx / "general.md").write_text("## A\nalpha")
    r.d.create_task("T", "brief", "engineer", "/tmp")
    r.d.log("deploy", "deployed")
    run(r)
    assert records(r) == 0 and r.d.get_meta(memory.KEY) is None


def test_sources_and_secrets(env):
    r, d = env, env.d
    t = d.create_task("Fix zebra", "password=hunter2hunter2", "engineer", "/tmp", homelab=True)
    d.log("routing", "giraffe chosen", task=t["id"])
    d.log("chat", "walrus chat")
    g = goals.create_goal(d, "Ostrich goal")
    goals.create_milestone(d, g["id"], "Pelican milestone")
    (r.ctx / "general.md").write_text("# G\n\n## One\nkoala\n```\n## not a heading\n```\n## Two\nlemur\n")
    (r.ctx / "proj.md").write_text("## P\ntapir")
    notes = r.base / d.pm()["id"] / "handoffs"
    notes.mkdir(parents=True)
    (notes / "2026-01-01.md").write_text("ibex handoff")
    d.x("INSERT INTO threads (opener, subject, task, status, created, updated) VALUES ('engineer','Q',?,'closed',1,1)",
        (t["id"],))
    for kind, text in (("question", "newt?"), ("answer", "yes newt")):
        d.x("INSERT INTO thread_messages (thread, sender, recipient, kind, text, ts) VALUES (1,'pm','engineer',?,?,1)",
            (kind, text))
    d.x("INSERT INTO hire_requests (requester, task, role, why, workload, tier, status, config, created) "
        "VALUES ('engineer',?,'Writer','need yak','daily','local','review','{}',1)", (t["id"],))
    run(r)
    for word in ("zebra", "giraffe", "ostrich", "pelican", "koala", "lemur", "tapir", "ibex", "newt", "yak"):
        assert texts(r, word), word
    assert not texts(r, "walrus") and not texts(r, "hunter2hunter2")
    assert len(texts(r, "heading")) == 1 and "koala" in texts(r, "heading")[0]
    general = d.q("SELECT DISTINCT channel, source_id, folder FROM mem_records WHERE source_id LIKE '%general%'")
    assert general == [{"channel": "shared file", "source_id": "context/general.md", "folder": ""}]
    task = d.q("SELECT * FROM mem_records WHERE source_id=?", (f"task/{t['id']}",))[0]
    assert task["homelab"] == 1 and task["task"] == t["id"] and task["folder"].endswith("tmp")
    assert d.q("SELECT folder, task FROM mem_records WHERE source_id LIKE 'handoffs/%'") == [{"folder": "", "task": None}]


def test_restart_edit_delete_and_redact(env):
    r, d = env, env.d
    f = r.ctx / "general.md"
    f.write_text("## A\nalpha\n## B\nbravo\n## C\ncharlie")
    d.log("deploy", "shipped echo")
    run(r)
    n = records(r)
    r.d = pmdb.DB(r.path)   # a restart
    run(r)
    r.d.set_meta(memory.KEY, None)   # even a lost cursor repeats nothing
    run(r)
    assert records(r) == n == 4
    memory.redact(r.d, memory.search(r.d, OWNER, "charlie")[0]["id"], who="owner")
    f.write_text("## A\ndelta\n## C\ncharlie again")
    run(r)
    assert texts(r, "delta") and not texts(r, "alpha") and not texts(r, "bravo") and not texts(r, "charlie")
    states = [x["state"] for x in r.d.q("SELECT state FROM mem_states WHERE why LIKE 'The source%' ORDER BY state")]
    assert states == ["superseded", "withdrawn"]
    f.unlink()
    run(r)
    assert not texts(r, "delta") and texts(r, "echo")


def test_links_out_are_refused(env, tmp_path):
    r = env
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("## S\nquokka")
    (r.ctx / "general.md").write_text("## A\nalpha")
    run(r)
    (r.ctx / "general.md").unlink()
    (r.ctx / "general.md").symlink_to(outside / "secret.md")
    pm = r.base / r.d.pm()["id"]
    pm.mkdir(parents=True)
    (pm / "handoffs").symlink_to(outside)
    run(r)
    assert not texts(r, "quokka") and not texts(r, "alpha")


def test_large_first_index_is_batched(env, monkeypatch):
    r = env
    monkeypatch.setattr(memory, "BUDGET", 60)
    (r.ctx / "big.md").write_text("".join(f"## S{i}\nword{i}\n" for i in range(50)))
    for i in range(30):
        r.d.log("deploy", f"event{i}")
    seen = [0]
    for _ in range(8):
        run(r, 1)
        seen.append(records(r))
    assert all(b - a <= 2 * memory.BATCH for a, b in zip(seen, seen[1:]))
    assert seen[1] < 80 and seen[-1] == 80


def test_redacted_text_never_returns_under_another_key(env):
    r, d = env, env.d
    f = r.ctx / "general.md"
    f.write_text("## A\nzebra secretword")
    run(r)
    memory.redact(d, memory.search(d, OWNER, "secretword")[0]["id"], who="owner")
    for text in ("## A\nfresh\n## A\nzebra secretword", "## Renamed\nzebra secretword"):
        f.write_text(text)
        run(r)
        assert not texts(r, "secretword")
    f.rename(r.ctx / "other.md")
    run(r)
    assert not texts(r, "secretword")


def test_only_sidus_own_events_are_confirmed(env):
    r, d = env, env.d
    own = "Deploying Sidus after #3"
    agent = ["#1: cheap. Hard: agentrisk", "Deploy of Sidus 1.0 (abcdef0) requested: note",
             "#1 Agent title: merge proposed", "#1 x: Deploying Sidus after #3", own + " and more"]
    for text in (own, *agent):
        d.log("deploy", text)
    t = d.create_task("T", "brief", "engineer", "/tmp")
    run(r)
    rows = d.q("""SELECT x.channel, x.author, t.text, s.state FROM mem_records x JOIN mem_text t ON t.record=x.id
                  JOIN mem_states s ON s.record=x.id""")
    assert [x["text"] for x in rows if x["state"] == "confirmed"] == [own]
    assert all(x["author"] != "Sidus" for x in rows if x["channel"] == "agent" and x["text"] in agent)
    assert t and len(rows) == len(agent) + 2


def test_text_is_scrubbed_once_and_input_per_tick_is_bounded(env, monkeypatch):
    r = env
    from sidus.notify import telegram
    seen, real = [], telegram.scrub
    monkeypatch.setattr(telegram, "scrub", lambda text: seen.append(text) or real(text))
    r.d.create_task("Title1", "onlybrief", "engineer", "/tmp")
    run(r)
    assert len([x for x in seen if "onlybrief" in x]) == len([x for x in seen if x == "onlybrief"]) > 0
    monkeypatch.setattr(memory, "BUDGET", 60)
    monkeypatch.setattr(memory, "INPUT", 10)
    for i in range(3):
        (r.ctx / f"f{i}.md").write_text(f"## S\nbounded{i} " + "x " * 20)
    r.d.set_meta(memory.KEY, {"cursor": 10**9, "after": "context:"})
    run(r, 1)
    assert len(texts(r, "S")) == 1


def test_renaming_the_heading_of_a_truncated_section_keeps_it_redacted(env):
    r, d = env, env.d
    f = r.ctx / "general.md"
    body = "secretword " + "word " * (memory.MAX_TEXT // 4)
    f.write_text("## A\n" + body)
    run(r)
    memory.redact(d, memory.search(d, OWNER, "secretword")[0]["id"], who="owner")
    f.write_text("## A much longer heading\n" + body)
    run(r)
    assert not texts(r, "secretword")
