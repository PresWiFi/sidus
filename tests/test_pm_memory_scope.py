"""Who may see which memory records: memory.visible() and the queries that use it."""
import hashlib

import pytest

from sidus.pm import access, db as pmdb, memory
from sidus.pm.memory import OWNER, PM_CHAT, Reader

ALL = {"mine", "below", "sibling", "other", "nofolder", "general", "lab_flag", "lab_task", "public", "reviewed",
       "first_try", "retry"}


@pytest.fixture
def env(tmp_path):
    d = pmdb.DB(tmp_path / "pm.db")
    d.x("UPDATE agents SET enabled=1")
    d.x("UPDATE agents SET homelab=1 WHERE id='engineer'")
    ws = tmp_path / "ws"
    for name in ("a/sub", "ab", "b"):
        (ws / name).mkdir(parents=True)
    d.ws = ws
    return d


def task(d, agent="engineer", folder="a", **kw):
    """A running task and the reader its token makes."""
    t = d.create_task("T", "x", agent, str(d.ws / folder), **kw)
    token = f"token-{t['id']}"
    d.set_task(t["id"], status="running", token=hashlib.sha256(token.encode()).hexdigest())
    return t["id"], Reader("worker", token)


def note(d, name, folder="a", **kw):
    kw = {"author": "Procyon", "channel": "agent", **kw}
    return memory.add(d, f"note {name}", folder=str(d.ws / folder) if folder else "", **kw)


def seen(d, reader):
    """What every kind of query shows the reader. They have to agree."""
    found = {r["text"].removeprefix("note ") for r in memory.search(d, reader, "note", 200)}
    ids = [r["id"] for r in d.q("SELECT id FROM mem_records")]
    assert found == {r["text"].removeprefix("note ") for i in ids if (r := memory.get(d, reader, i))}
    assert memory.count(d, reader) == len(found)
    # "absent" is in no record, so these are all partial matches.
    assert {r["text"].removeprefix("note ") for r in memory.search(d, reader, "note absent", 200)} == found
    return found


@pytest.fixture
def filled(env):
    d = env
    first, _ = task(d)
    reviewed, _ = task(d, retry_of=first)
    retry, _ = task(d, retry_of=reviewed)
    lab, _ = task(d, homelab=True, private=False)
    public, _ = task(d, private=False)
    private, _ = task(d, private=True)
    note(d, "mine", task=private)
    note(d, "below", "a/sub")
    note(d, "sibling", "ab")
    note(d, "other", "b", task=public)
    note(d, "nofolder", None, task=public)
    note(d, "general", None, channel="shared file", source_id="context/general.md")
    note(d, "lab_flag", homelab=True, task=public)
    note(d, "lab_task", task=lab)
    note(d, "public", task=public)
    note(d, "reviewed", task=reviewed)
    note(d, "first_try", task=first)
    note(d, "retry", task=retry)
    d.reviewed = reviewed
    return d


TRIES = {"reviewed", "first_try", "retry"}
FOLDER = {"mine", "below", "general", "public", *TRIES}


@pytest.mark.parametrize("who, expect, writes", [
    ("owner", ALL, True),
    ("pm_chat", ALL, True),
    ("worker", FOLDER, True),
    ("subfolder", {"below", "general"}, True),
    ("answer", FOLDER, False),
    ("review", FOLDER - TRIES, False),
    ("review retried", FOLDER - TRIES, False),
    ("homelab", FOLDER | {"lab_flag", "lab_task"}, True),
    ("homelab denied", FOLDER, True),
    ("free model", {"public"}, True),
    ("started on a free model", {"public"}, True),
    ("project manager's own task", FOLDER, True),
    ("webhook run", set(), False),
    ("operator", set(), False),
    ("other manager", set(), False),
    ("ended task", set(), False),
    ("unknown token", set(), False),
    ("no token", set(), False),
])
def test_who_sees_what(filled, who, expect, writes):
    d = filled
    if who in ("owner", "pm_chat"):
        reader = {"owner": OWNER, "pm_chat": PM_CHAT}[who]
    elif who in ("answer", "review", "review retried"):
        first, reader = task(d, "reviewer", **({"thread": 1} if who == "answer" else {"review_of": d.reviewed}))
        if "retried" in who:
            _, reader = task(d, "reviewer", retry_of=first)
    elif who.startswith("homelab"):
        _, reader = task(d, homelab=True)
        if "denied" in who:
            d.update_agent("engineer", {"denied": ["homelab"]}, owner=True)
    elif who == "started on a free model":
        i, reader = task(d)
        d.set_task(i, ran_as={"adapter": "openrouter", "model": "x:free", "tier": "free"})
    elif who == "ended task":
        i, reader = task(d)
        d.set_task(i, status="done")
    elif who in ("other manager", "unknown token", "no token"):
        reader = Reader("manager") if who == "other manager" else Reader("worker", "nope" if "unknown" in who else "")
    else:
        _, reader = {
            "worker": lambda: task(d),
            "subfolder": lambda: task(d, folder="a/sub"),
            "free model": lambda: task(d, "tester", private=False),
            "project manager's own task": lambda: task(d, "project-manager", allow_pm=True),
            "webhook run": lambda: task(d, hook=1),
            "operator": lambda: task(d, "operator", operator=True),
        }[who]()
    assert seen(d, reader) == expect
    assert memory.may_write(d, reader) is writes


def test_an_agents_folder_list_doesnt_widen_its_scope(env):
    d = env
    note(d, "mine")
    note(d, "other", "b")
    _, reader = task(d)
    assert d.agent("engineer")["folders"] == []
    assert seen(d, reader) == {"mine"}
    d.update_agent("engineer", {"folders": [str(d.ws)]})
    assert seen(d, reader) == {"mine"}


@pytest.mark.parametrize("cwd", ["", ".", "a"])
def test_a_task_without_a_full_path_has_no_scope(env, monkeypatch, cwd):
    d = env
    monkeypatch.chdir(d.ws)
    note(d, "mine")
    i, reader = task(d)
    d.x("UPDATE tasks SET cwd=? WHERE id=?", (cwd, i))
    assert seen(d, reader) == set()


def test_symlinks_are_resolved(env):
    d = env
    (d.ws / "to-a").symlink_to(d.ws / "a")
    (d.ws / "a" / "out").symlink_to(d.ws / "b")
    note(d, "through link", "to-a")
    note(d, "leads out", "a/out")
    assert seen(d, task(d)[1]) == {"through link"}
    assert seen(d, task(d, folder="to-a")[1]) == {"through link"}
    assert seen(d, task(d, folder="b")[1]) == {"leads out"}
    # Pointing the link elsewhere doesn't bring the note along.
    (d.ws / "a" / "out").unlink()
    (d.ws / "a" / "out").mkdir()
    assert seen(d, task(d)[1]) == {"through link"}
    # A project that was moved, with a link left behind, keeps its notes.
    (d.ws / "b").rename(d.ws / "moved")
    (d.ws / "b").symlink_to(d.ws / "moved")
    assert seen(d, task(d, folder="moved")[1]) == {"leads out"}


def test_only_the_real_general_file_is_for_everyone(env):
    d = env
    note(d, "forged", None, channel="agent", source_id="context/general.md")
    note(d, "another file", None, channel="shared file", source_id="context/sidus.md")
    assert seen(d, task(d)[1]) == set()


def test_hidden_items_dont_use_up_the_limit(env):
    d = env
    for i in range(20):   # shorter, so these rank first
        note(d, f"{i}", "b")
    mine = [note(d, f"mine {i} with a good many more words in it", "a") for i in range(3)]
    _, reader = task(d)
    assert {r["folder"] for r in memory.search(d, OWNER, "note", 3)} == {str(d.ws / "b")}
    assert [r["id"] for r in memory.search(d, reader, "note", 3)] == mine


def test_links_need_both_ends(env):
    d = env
    a, b, hidden = note(d, "a"), note(d, "b"), note(d, "c", "b")
    first, second = memory.link(d, a, b, "about"), memory.link(d, hidden, a, "replaces")
    _, reader = task(d)
    assert [x["id"] for x in memory.links(d, OWNER, a)] == [first, second]
    assert [x["id"] for x in memory.links(d, reader, a)] == [first]
    assert [x["id"] for x in memory.links(d, reader, b)] == [first]
    assert memory.links(d, reader, hidden) == []


@pytest.mark.parametrize("agent, reader_of", [("engineer", lambda d: task(d)[1]), ("project-manager", lambda d: PM_CHAT)])
def test_the_keys_only_subtract(env, agent, reader_of):
    d = env
    note(d, "mine")
    reader = reader_of(d)
    d.update_agent(agent, {"denied": ["memory_write"]}, owner=True)
    assert seen(d, reader) == {"mine"} and not memory.may_write(d, reader)
    d.update_agent(agent, {"denied": ["memory_read"]}, owner=True)
    assert seen(d, reader) == set() and memory.may_write(d, reader)


def test_every_access_key_can_be_denied(env):
    env.update_agent("engineer", {"denied": sorted(access.KEYS)}, owner=True)
    assert not any(access.grants(env.agent("engineer"), {"kind": "code", "homelab": 1}).values())


def test_add_checks_folder_and_task(env):
    with pytest.raises(ValueError, match="full path"):
        memory.add(env, "x", author="owner", channel="owner", folder="a")
    with pytest.raises(ValueError, match="doesn't exist"):
        memory.add(env, "x", author="owner", channel="owner", task=999)
