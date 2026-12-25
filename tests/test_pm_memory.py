import sqlite3
import hashlib
import time

import pytest

from sidus.pm import db as pmdb
from sidus.pm import memory
from sidus.pm.memory import OWNER


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


def test_memory_tables_upgrade_existing_database(tmp_path):
    path = tmp_path / "pm.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE legacy(value TEXT)")
    con.execute("INSERT INTO legacy VALUES ('kept')")
    con.commit()
    con.close()
    d = pmdb.DB(path)
    assert d.q("SELECT value FROM legacy") == [{"value": "kept"}]
    assert {r["name"] for r in d.q("SELECT name FROM sqlite_master WHERE name LIKE 'mem_%'")} >= {
        "mem_records", "mem_text", "mem_states", "mem_items", "mem_fts", "mem_links"
    }


def test_records_have_hash_metadata_and_append_only_guards(d):
    record = memory.add(d, "Decision text", author="owner", channel="owner", source_id="chat-4",
                        day="2026-12-24", commit="abc123", folder="/workspace", now=10)
    item = memory.get(d, OWNER, record)
    assert item["text"] == "Decision text"
    assert item["text_hash"] == hashlib.sha256(b"Decision text").hexdigest()
    assert (item["author"], item["channel"], item["source_id"], item["day"], item["commit"], item["folder"]) == (
        "owner", "owner", "chat-4", "2026-12-24", "abc123", "/workspace")
    assert memory.search(d, OWNER, "Decision")[0]["id"] == record
    for sql in ("UPDATE mem_records SET author='x' WHERE id=?", "DELETE FROM mem_records WHERE id=?",
                "UPDATE mem_states SET why='x' WHERE record=?", "DELETE FROM mem_states WHERE record=?"):
        with pytest.raises(sqlite3.IntegrityError):
            d.x(sql, (record,))


def test_states_and_links(d):
    a = memory.add(d, "first", author="Sidus", channel="Sidus")
    b = memory.add(d, "second", author="Vega", channel="agent")
    state = memory.set_state(d, a, "superseded", who="owner", why="newer choice", now=20)
    assert d.q("SELECT state,who,at,why FROM mem_states WHERE id=?", (state,))[0] == {
        "state": "superseded", "who": "owner", "at": 20.0, "why": "newer choice"}
    link_id = memory.link(d, a, b, "replaces")
    assert d.q("SELECT source,target,kind FROM mem_links WHERE id=?", (link_id,))[0] == {
        "source": a, "target": b, "kind": "replaces"}


def test_agent_and_shared_file_records_start_unconfirmed(d):
    agent = memory.add(d, "agent note", author="Vega", channel="agent")
    shared = memory.add(d, "shared note", author="Vega", channel="shared file")
    own = memory.add(d, "owner note", author="owner", channel="owner")
    assert memory.get(d, OWNER, agent)["state"] == "unconfirmed"
    assert memory.get(d, OWNER, shared)["state"] == "unconfirmed"
    assert memory.get(d, OWNER, own)["state"] == "confirmed"
    with pytest.raises(ValueError):
        memory.set_state(d, agent, "confirmed", who="Vega")
    assert memory.set_state(d, agent, "confirmed", who="owner")


@pytest.mark.parametrize("query", ["pm.db", "don't", "S4.1", "follow-up"])
def test_search_quotes_fts_terms(d, query):
    record = memory.add(d, f"Contains {query} in the text", author="owner", channel="owner")
    assert memory.search(d, OWNER, query)[0]["id"] == record


def test_redaction_erases_text_from_database_and_wal(d, tmp_path):
    secret = "distinctive-redaction-payload-29d27fe1"
    record = memory.add(d, secret, author="owner", channel="shared file")
    assert memory.search(d, OWNER, "distinctive")
    memory.redact(d, record, who="owner", why="requested")
    item = memory.get(d, OWNER, record)
    assert item["text"] is None and item["state"] == "redacted"
    assert memory.search(d, OWNER, "distinctive") == []
    assert item["text_hash"]  # the record and its original hash remain
    assert d.con.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert d.con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[1:] == (0, 0)
    for suffix in ("", "-wal"):
        path = tmp_path / ("pm.db" + suffix)
        if path.exists():
            assert secret.encode() not in path.read_bytes()


def test_redaction_raises_when_reader_blocks_wal_checkpoint_then_retry_finishes(d, tmp_path):
    secret = "reader-blocked-redaction-payload"
    record = memory.add(d, secret, author="owner", channel="owner")
    reader = sqlite3.connect(tmp_path / "pm.db")
    reader.execute("BEGIN")
    reader.execute("SELECT text FROM mem_text").fetchall()
    with pytest.raises(RuntimeError, match="Could not truncate the WAL"):
        memory.redact(d, record, who="owner")
    wal = tmp_path / "pm.db-wal"
    assert wal.exists() and secret.encode() in wal.read_bytes()
    reader.rollback()
    reader.close()
    memory.redact(d, record, who="owner")
    assert memory.get(d, OWNER, record)["state"] == "redacted"
    assert not wal.exists() or secret.encode() not in wal.read_bytes()
    with pytest.raises(ValueError, match="redacted record is final"):
        memory.set_state(d, record, "confirmed", who="owner")


def _assert_erased(tmp_path, secret):
    for name in ("pm.db", "pm.db-wal"):
        path = tmp_path / name
        assert not path.exists() or secret.encode() not in path.read_bytes()


def test_search_matches_each_term_anywhere(d):
    record = memory.add(d, "the deploy of pm failed", author="owner", channel="owner")
    partial = memory.add(d, "the deploy worked", author="owner", channel="owner")
    assert [r["id"] for r in memory.search(d, OWNER, "deploy failed")] == [record, partial]
    assert [r["id"] for r in memory.search(d, OWNER, 'failed  "deploy\n')] == [record, partial]
    assert [r["id"] for r in memory.search(d, OWNER, "failed absent")] == [record]


def test_one_source_leaves_places_for_others(d):
    def add(text, source):
        return memory.add(d, text, author="owner", channel="owner", source_id=source)

    many = [add(f"camera alarm {i}", "task/1") for i in range(6)]
    other = add("camera alarm with many more words than the others have", "task/2")
    partial = add("camera only", "task/3")
    found = [r["id"] for r in memory.search(d, OWNER, "camera alarm", 5)]
    assert found == [*many[:2], other, *many[2:4]] and partial not in found
    assert [r["id"] for r in memory.search(d, OWNER, "camera alarm", source="task/1")] == many


def test_full_matches_stay_ahead_of_several_partial_sources(d):
    def add(text, source):
        return memory.add(d, text, author="owner", channel="owner", source_id=source)

    full = {add(f"alarm camera permission the {i}", "context/app.md") for i in range(4)}
    for i in range(20):
        add("the", f"task/{i}")
    query = "alarm camera permission the"
    found = [r["id"] for r in memory.search(d, OWNER, query, 8)]
    assert set(found[:4]) == full and len(found) == 8
    # With more full matches than TOP, the last top place still goes to another source.
    full |= {add(f"alarm camera permission the {i}", "context/app.md") for i in range(4, 7)}
    found = [r["id"] for r in memory.search(d, OWNER, query, 8)]
    assert set(found[:4]) | set(found[5:]) == full and found[4] not in full


def test_a_file_name_does_not_lift_a_common_word_over_most_of_the_query(d):
    def add(text, source):
        return memory.add(d, text, author="shared file", channel="shared file", source_id=source)

    most = add("alarm camera permission", "task/1")
    named = add("the", "context/alarm.md")
    assert [r["id"] for r in memory.search(d, OWNER, "alarm camera permission the")] == [most, named]


def test_a_file_named_after_a_word_ranks_first_among_its_matches(d):
    def add(text, source):
        return memory.add(d, text, author="shared file", channel="shared file", source_id=source)

    brief = add("firmware firmware", "task/1")
    named = add("the firmware is old and has not been updated", "context/ipod.md")
    assert [r["id"] for r in memory.search(d, OWNER, "iPod firmware")] == [named, brief]


@pytest.mark.parametrize("finish", [
    lambda d, record: memory.redact(d, record, who="owner"),
    lambda d, record: memory.set_state(d, record, "redacted", who="owner"),
])
def test_busy_wal_redaction_gives_up_quickly_and_either_call_finishes_it(d, tmp_path, finish):
    secret = "busy-wal-redaction-payload"
    record = memory.add(d, secret, author="owner", channel="owner")
    reader = sqlite3.connect(tmp_path / "pm.db")
    reader.execute("BEGIN")
    reader.execute("SELECT text FROM mem_text").fetchall()
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="Could not truncate the WAL"):
        memory.set_state(d, record, "redacted", who="owner")
    assert time.monotonic() - start < 6
    assert d.q("PRAGMA busy_timeout") == [{"timeout": 10000}]
    reader.close()
    finish(d, record)
    _assert_erased(tmp_path, secret)
    assert d.q("SELECT COUNT(*) AS n FROM mem_states WHERE record=? AND state='redacted'", (record,)) == [{"n": 1}]


@pytest.mark.parametrize("finish", [
    lambda d, record: memory.redact(d, record, who="owner"),
    lambda d, record: memory.set_state(d, record, "redacted", who="owner"),
])
def test_failed_fts_rebuild_then_second_redaction(d, tmp_path, finish):
    secret = "failed-rebuild-redaction-payload"
    record = memory.add(d, secret, author="owner", channel="owner")
    real = d.con

    class FailingRebuild:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *args):
            if "'rebuild'" in sql:
                raise sqlite3.OperationalError("rebuild failed")
            return real.execute(sql, *args)

    d.con = FailingRebuild()
    with pytest.raises(sqlite3.OperationalError, match="rebuild failed"):
        memory.redact(d, record, who="owner")
    d.con = real
    assert not real.in_transaction
    finish(d, record)
    assert memory.get(d, OWNER, record)["state"] == "redacted" and memory.get(d, OWNER, record)["text"] is None
    assert memory.search(d, OWNER, "payload") == []
    _assert_erased(tmp_path, secret)


def test_concurrent_redaction_is_not_overwritten(d, tmp_path, monkeypatch):
    record = memory.add(d, "text", author="Vega", channel="agent")
    other = pmdb.DB(tmp_path / "pm.db")
    real = d.tx

    def redact_first():  # another process redacts just before set_state gets the write lock
        memory.redact(other, record, who="owner")
        return real()

    monkeypatch.setattr(d, "tx", redact_first)
    with pytest.raises(ValueError, match="redacted record is final"):
        memory.set_state(d, record, "confirmed", who="owner")
    assert memory.get(d, OWNER, record)["state"] == "redacted"
