import pytest

from sidus.config import settings
from sidus.pm import memory
from sidus.pm.memory import OWNER

from test_pm_memory_scope import env, note, task  # noqa: F401 - env is a fixture


def item(d, record):
    return d.q("SELECT id FROM mem_items WHERE record=?", (record,))[0]["id"]


def reached(d, reader, record, **kw):
    out = memory.graph(d, reader, item(d, record), **kw)
    return [x["record"] for x in out["nodes"]]


def test_no_path_runs_through_a_hidden_node(env):  # noqa: F811
    d = env
    _, reader = task(d)
    a, hidden, c = note(d, "a"), note(d, "hidden", folder="b"), note(d, "c")
    memory.link(d, a, hidden, "about")
    memory.link(d, hidden, c, "about")
    assert reached(d, OWNER, a) == [a, hidden, c]
    assert memory.graph(d, reader, item(d, a)) == {"nodes": memory.graph(d, reader, item(d, a), 0)["nodes"],
                                                    "edges": []}
    assert reached(d, reader, a) == [a]
    assert memory.graph(d, reader, item(d, hidden)) == {"nodes": [], "edges": []}
    # Nor does a hidden neighbour use up max_nodes.
    memory.link(d, a, c, "decided_in")
    assert reached(d, reader, a, max_nodes=2) == [a, c]


def test_loops_end_and_limits_hold(env):  # noqa: F811
    d = env
    ids = [note(d, str(i)) for i in range(5)]
    for x, y in zip(ids, ids[1:] + ids[:1]):
        memory.link(d, x, y, "about")
    memory.link(d, ids[0], ids[2], "unrelated")
    assert reached(d, OWNER, ids[0], depth=10) == [ids[0], ids[1], ids[4], ids[2], ids[3]]
    assert reached(d, OWNER, ids[0], depth=1) == [ids[0], ids[1], ids[4]]
    out = memory.graph(d, OWNER, item(d, ids[0]), max_nodes=2)
    assert [x["record"] for x in out["nodes"]] == ids[:2]
    assert out["edges"] == [{"from": item(d, ids[0]), "to": item(d, ids[1]), "kind": "about"}]
    assert out["nodes"][0]["state"] == "unconfirmed" and out["nodes"][0]["channel"] == "agent"
    for bad in ({"depth": 11}, {"max_nodes": 0}):
        with pytest.raises(ValueError):
            memory.graph(d, OWNER, item(d, ids[0]), **bad)


def test_derived_kinds(env, tmp_path, monkeypatch):  # noqa: F811
    d = env
    monkeypatch.setattr(settings, "context_dir", str(tmp_path / "context"))

    def record(source, text="x", channel="agent"):
        return memory.add(d, text, author="a", channel=channel, source_id=source)

    ids = [task(d)[0] for _ in range(4)]
    first, second, third, fourth = ids
    with d.tx() as con:
        con.execute("INSERT INTO threads(id,opener,subject,task,status,created,updated) VALUES(7,'a','s',?,'open',0,0)",
                    (first,))
    with d.tx() as con:   # set_task() doesn't take most of these
        con.execute("UPDATE tasks SET after=?, retry_of=?, review_of=?, milestone=3, thread=7, files=?, cwd=? WHERE id=?",
                    (f"[{first}]", second, third, '[{"path": "../context/general.md"}]', str(tmp_path / "repo"), fourth))
    r = {i: record(f"task/{i}") for i in ids}
    milestone, thread = record("milestone/3"), record("thread/7")
    general = record("context/general.md", "see [other](other.md#part) and [web](https://x/y.md)", "shared file")
    other = record("context/other.md", "back to [general](general.md)", "shared file")
    out = memory.graph(d, OWNER, item(d, r[fourth]))
    record_of = {x["id"]: x["record"] for x in out["nodes"]}
    assert {(record_of[e["from"]], record_of[e["to"]], e["kind"]) for e in out["edges"]} == {
        (r[fourth], r[first], "after"), (r[fourth], r[second], "retry_of"), (r[fourth], r[third], "review_of"),
        (r[fourth], milestone, "milestone"), (r[fourth], thread, "thread"), (thread, r[first], "thread"),
        (r[fourth], general, "changed_file"), (general, other, "markdown_link"), (other, general, "markdown_link")}


@pytest.mark.parametrize("query", ['"', '*', 'a" OR "b', "NEAR(a b)", "text:a", "a AND -b^", "( )"])
def test_search_takes_any_characters(env, query):  # noqa: F811
    note(env, "plain")
    assert memory.search(env, OWNER, query) == []


def test_search_results_carry_source_channel_state_and_item(env):  # noqa: F811
    record = note(env, "plain")
    found = memory.search(env, OWNER, "plain")[0]
    assert (found["channel"], found["state"], found["source_id"], found["item"]) == (
        "agent", "unconfirmed", "", item(env, record))
