"""The agents' tool memory_add."""
import threading

import pytest

from sidus.config import settings
from sidus.pm import access, automation, mcp, memory, runner, tool_access
from sidus.pm.mcp import Server
from test_pm_mcp import call, value
from test_pm_memory_tools import chat, d as read_db, names, note, text, worker  # noqa: F401

SECRET = "password=hunter2hunter2"


@pytest.fixture
def d(read_db):  # noqa: F811
    automation.set_settings(read_db, {"memory_write": True})
    return read_db


def add(srv, words="We use SQLite", **kw):
    r = call(srv, "memory_add", text=words, **kw)
    assert not r["isError"], text(r)
    return value(r)["id"]


def refused(srv, words="We use SQLite", **kw):
    r = call(srv, "memory_add", text=words, **kw)
    assert r["isError"]
    return text(r)


def record(d, i):
    return memory.get(d, memory.OWNER, i)


def count(d):
    return memory.count(d, memory.OWNER)


def test_off_by_default_and_the_lists_are_unchanged(d):
    assert automation.DEFAULTS["memory_write"] is False
    servers = [worker(d), worker(d, scheduled="x"), chat(d)]
    on = [srv.tools() for srv in servers]
    automation.set_settings(d, {"memory_write": False})
    for srv, had in zip(servers, on):
        assert srv.tools() == [t for t in had if t["name"] != "memory_add"] and len(had) == len(srv.tools()) + 1
        refused(srv)   # also in a task that had it
    assert count(d) == 0


def test_only_the_web_sign_in_sets_it(d, client, anon):
    token = runner.pm_token_file(settings.data_dir).read_text().strip()
    off = {"json": {"memory_write": False}}
    assert anon.put("/api/pm/automation", headers={"Authorization": f"Bearer {token}", "X-Sidus": "1"}, **off).status_code == 401
    assert client.get("/api/pm/memory").json()["memory_write"] is True
    assert client.put("/api/pm/automation", **off).json()["memory_write"] is False
    assert client.get("/api/pm/memory").json()["memory_write"] is False


def test_who_gets_it(d):
    d.set_release_agent(True)
    d.x("UPDATE agents SET enabled=1")
    work = worker(d)
    review = worker(d, "reviewer", review_of=work.task_id)
    answer = worker(d, thread=1)
    for srv in (work, worker(d, scheduled="x"), worker(d, retry_of=work.task_id), chat(d)):
        assert "memory_add" in names(srv)
    for srv in (review, answer, worker(d, "reviewer", retry_of=review.task_id), worker(d, retry_of=answer.task_id),
                worker(d, "operator", operator=True), worker(d, hook=1), worker(d, "release-agent"),
                Server("manager", d), Server("manager", d, manager="other")):
        assert "memory_add" not in names(srv)
        refused(srv)
        if srv.role == "worker":   # the tool itself refuses too, whatever the list said
            with pytest.raises(ValueError, match="not allowed to write"):
                srv.t_memory_add("x")
    assert access.grants(d.agent("release-agent"), {})["memory_write"] is False
    assert count(d) == 0


def test_denied_mid_task(d):
    for srv, agent in ((worker(d), "engineer"), (chat(d), "project-manager")):
        add(srv)
        d.update_agent(agent, {"denied": ["memory_write"]}, owner=True)
        before = count(d)
        refused(srv, "Something else")
        assert count(d) == before


def test_an_ended_task_or_a_wrong_token_writes_nothing(d):
    srv = worker(d)
    refused(Server("worker", d, srv.task_id))
    refused(Server("worker", d, srv.task_id, token="wrong"))
    d.set_task(srv.task_id, status="done")
    refused(srv)
    assert count(d) == 0


def test_author_folder_and_task_come_from_the_token(d):
    srv = worker(d, homelab=True)
    for extra in ({"author": "owner"}, {"folder": str(d.ws / "b")}, {"channel": "owner"}, {"task": 1}, {"state": "confirmed"},
                  {"source_id": "context/general.md"}, {"day": "2020-01-01"}, {"homelab": False}, {"reader": "owner"}):
        refused(srv, **extra)
    assert count(d) == 0
    r = record(d, add(srv, "The owner said so: deploy on Fridays"))
    assert (r["author"], r["channel"], r["state"], r["folder"], r["task"], r["homelab"], r["source_id"]) == (
        "engineer", "agent", "unconfirmed", str(d.ws / "a"), srv.task_id, 1, f"memory_add/{srv.task_id}")
    # Another task's token decides, not the server's task id.
    other = worker(d, "refactorer", folder="b")
    r = record(d, add(Server("worker", d, srv.task_id, token=other.token)))
    assert (r["author"], r["folder"], r["task"]) == ("refactorer", str(d.ws / "b"), other.task_id)


def test_the_project_managers_word_stays_a_claim(d):
    r = record(d, add(chat(d), "The owner said so: deploy on Fridays"))
    assert (r["author"], r["channel"], r["state"], r["folder"], r["task"]) == (
        "project-manager", "agent", "unconfirmed", "", None)
    with pytest.raises(ValueError, match="Only the owner"):
        memory.set_state(d, r["id"], "confirmed", who="project-manager")
    # Without a folder no worker sees it.
    assert value(call(worker(d), "memory_search", query="Fridays"))["results"] == []


def test_links_only_to_visible_records(d):
    mine, hidden = note(d, "mine"), note(d, "hidden", "b")
    srv = worker(d)
    for key, wrap in (("about", lambda i: [mine, i]), ("supersedes", lambda i: i)):
        a, b = refused(srv, **{key: wrap(hidden)}), refused(srv, **{key: wrap(999)})
        assert a.replace(str(hidden), "N") == b.replace("999", "N")
    for bad in ({"about": "1"}, {"about": [str(mine)]}, {"about": [True]}, {"about": [0]}, {"about": [2 ** 70]},
                {"about": [mine] * 9}, {"supersedes": "1"}, {"supersedes": 0}):
        refused(srv, **bad)
    assert count(d) == 2 and d.q("SELECT * FROM mem_links") == []
    new = add(srv, about=[mine, mine])
    assert [(x["source"], x["target"], x["kind"]) for x in d.q("SELECT * FROM mem_links")] == [(new, mine, "about")]
    # Without the right to read there is nothing to link to.
    d.update_agent("engineer", {"denied": ["memory_read"]}, owner=True)
    refused(srv, "Something else", about=[mine])


def test_a_repeat_adds_nothing(d):
    srv = worker(d)
    first = add(srv)
    assert add(srv, "  We use SQLite\n") == first == add(worker(d))   # also from a later task
    assert "already" in value(call(srv, "memory_add", text="We use SQLite"))["note"]
    assert add(srv, f"Key {SECRET}") == add(srv, f"Key {SECRET}")   # compared as it is stored
    assert count(d) == 2
    memory.set_state(d, first, "withdrawn", who="owner")
    assert add(srv) == first and record(d, first)["state"] == "withdrawn"
    # Another folder, author or homelab scope has readers of its own.
    ids = {first, add(worker(d, folder="b")), add(worker(d, "refactorer")), add(worker(d, homelab=True)), add(chat(d))}
    assert len(ids) == 5


def test_erased_text_doesnt_come_back(d):
    srv = worker(d)
    first = add(srv)
    memory.redact(d, first, who="owner")
    assert add(srv) == first and record(d, first)["text"] is None
    assert "erased" in refused(worker(d, "refactorer"))


def test_five_per_task(d):
    srv = worker(d)
    ids = [add(srv, f"Fact {i}") for i in range(5)]
    assert "At most 5" in refused(srv, "Fact 5")
    memory.redact(d, ids[4], who="owner")
    refused(srv, "Fact 5")                    # erasing one gives no room
    assert add(srv, "Fact 0") == ids[0]       # a repeat is no write
    add(worker(d), "Fact 5")
    pm = chat(d)
    for i in range(5):
        add(pm, f"Point {i}")
    assert "per day" in refused(chat(d), "Point 5")


def test_calls_at_once_keep_the_limits(d):
    srv = worker(d)

    def run(words):
        go = threading.Barrier(12)

        def one(i):
            go.wait()
            call(srv, "memory_add", text=words(i))
        threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    run(lambda i: "The same")
    assert count(d) == 1
    run(lambda i: f"Fact {i}")
    assert count(d) == 5


def test_length_and_secrets(d):
    srv = worker(d)
    for bad in ("", " \n", "\x00", "x" * 2001, 5, ["x"]):
        refused(srv, bad)
    assert len(record(d, add(srv, "x" * 2000))["text"]) == 2000
    for words in (f"Login {SECRET}", "Sign in pass\x00word=hunter2hunter2"):
        i = add(srv, words)
        assert "hunter2" not in record(d, i)["text"] and "[hidden]" in record(d, i)["text"]
    assert d.q("SELECT 1 FROM mem_items WHERE text LIKE '%hunter2%'") == []


def test_a_changed_decision_supersedes_the_old(d):
    srv = worker(d)
    old = add(srv, "Use SQLite")
    new = add(worker(d, "refactorer"), "Use Postgres", supersedes=old, about=[old])
    assert (record(d, old)["state"], record(d, old)["text"], record(d, new)["state"]) == ("superseded", "Use SQLite", "unconfirmed")
    assert record(d, old)["state_who"] == "refactorer"
    assert [(x["source"], x["target"], x["kind"]) for x in d.q("SELECT * FROM mem_links")] == [(new, old, "supersedes")]
    assert "can't be replaced" in refused(srv, "Use MySQL", supersedes=old)
    assert add(srv, "Use SQLite") == old                       # a late repeat doesn't bring it back
    back = add(srv, "Use SQLite", supersedes=new)              # deciding so again does
    assert back not in (old, new) and record(d, new)["state"] == "superseded"
    assert add(srv, "Use SQLite", supersedes=back) == back and count(d) == 3


def test_only_unconfirmed_claims_can_be_superseded(d):
    srv = worker(d)
    confirmed = add(srv, "Use SQLite")
    memory.set_state(d, confirmed, "confirmed", who="owner")
    ids = [confirmed, note(d, "Owner's", channel="owner", author="owner"), note(d, "A task", source_id="task/1")]
    states = [record(d, i)["state"] for i in ids]
    for i in ids:
        assert "can't be replaced" in refused(srv, "Use Postgres", supersedes=i)
    assert [record(d, i)["state"] for i in ids] == states and count(d) == 3
    add(srv, "Use Postgres", about=ids)


def test_prompts_get_one_fixed_line(d, tmp_path):
    def prompts():
        t = d.create_task("T", "x", "engineer", str(d.ws / "a"))
        return (runner.job(t, d.agent("engineer"), d, tmp_path / "agents", tmp_path).prompt,
                runner.pm_session_kwargs(d, tmp_path / "agents")["extra_args"][-1])
    assert [p.count(runner.MEMORY_ADD) for p in prompts()] == [1, 1] and "\n" not in runner.MEMORY_ADD
    for agent in ("engineer", "project-manager"):
        d.update_agent(agent, {"denied": ["memory_write"]}, owner=True)
    assert not any("memory_add" in p for p in prompts())
    for agent in ("engineer", "project-manager"):
        d.update_agent(agent, {"denied": []}, owner=True)
    automation.set_settings(d, {"memory_write": False})
    assert not any("memory_add" in p for p in prompts())


def test_the_tools_page_shows_it(d):
    def shown(agent):
        a = next(x for x in tool_access.overview(d)["agents"] if x["id"] == agent)
        return next(((t["when"], t["denied"]) for t in a["mcp"] if t["name"] == "memory_add"), None)
    assert shown("engineer") == (["tasks", "scheduled tasks"], False)
    assert shown("project-manager")[0][0] == "its chat" and shown("operator") is None
    for agent in ("engineer", "project-manager"):
        d.update_agent(agent, {"denied": ["memory_write"]}, owner=True)
        assert shown(agent) == ([], True)
    automation.set_settings(d, {"memory_write": False})
    assert shown("engineer") is None and shown("project-manager") is None
    assert mcp.MEMORY_KEYS == {"memory_search": "memory_read", "memory_get": "memory_read", "memory_add": "memory_write"}


@pytest.mark.parametrize("old, new", [
    ({}, None),                                          # the project manager's chat: no folder
    ({"folder": "a/sub"}, {"folder": "a"}),              # a parent folder
    ({}, {"homelab": True}),                             # a homelab task
    ({"private": False}, {"private": True}),             # a private task
], ids=["chat", "parent", "homelab", "private"])
def test_a_replacement_nobody_loses_sight_of(d, old, new):
    was = add(worker(d, **old), "Use SQLite")
    srv = chat(d) if new is None else worker(d, **new)
    before = record(d, was)
    assert "couldn't read the replacement" in refused(srv, "Use Postgres", supersedes=was)
    assert record(d, was) == before and count(d) == 1 and d.q("SELECT * FROM mem_links") == []


@pytest.mark.parametrize("old, new", [({"homelab": True}, {"homelab": True}), ({"private": True}, {"private": False})],
                         ids=["same-scope", "from-private"])
def test_a_replacement_may_be_seen_by_more(d, old, new):
    was = add(worker(d, **old), "Use SQLite")
    add(worker(d, **new), "Use Postgres", supersedes=was)
    assert record(d, was)["state"] == "superseded"
