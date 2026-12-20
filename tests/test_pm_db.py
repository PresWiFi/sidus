import pytest

from sidus.pm import db as pmdb
from sidus.pm import souls


@pytest.fixture
def d(tmp_path):
    return pmdb.DB(tmp_path / "pm.db")


def test_seeds_default_team_once(d, tmp_path):
    ids = [a["id"] for a in d.agents()]
    assert ids[0] == "project-manager" and "principal-engineer" in ids and len(ids) == 9
    d.update_agent("reviewer", {"nick": "Nova"})
    again = pmdb.DB(tmp_path / "pm.db")
    assert again.agent("reviewer")["nick"] == "Nova" and len(again.agents()) == 9


def test_principal_engineer_auto_starts_under_limit(d):
    pe = d.agent("principal-engineer")
    assert pe["auto"] == "under" and pe["auto_limit"] == 60
    assert not pmdb.needs_approval(pe, 22)
    assert pmdb.needs_approval(pe, 60)
    assert pmdb.needs_approval(pe, None)  # unknown usage: ask
    assert pmdb.needs_approval(d.agent("reviewer"), 5)
    assert not pmdb.needs_approval(dict(d.agent("tester")), 99)


def test_agent_validation(d):
    with pytest.raises(ValueError):
        d.update_agent("reviewer", {"nick": "  "})
    with pytest.raises(ValueError):
        d.update_agent("reviewer", {"color": "red"})
    with pytest.raises(ValueError):
        d.update_agent("reviewer", {"runtime": "gpt"})
    with pytest.raises(ValueError):
        d.add_agent("Bad Id", {})
    a = d.add_agent("docs-writer", {"nick": "Lyra", "role": "Docs", "tier": "free", "runtime": "opencode",
                                    "provider": "openrouter"})
    assert a["nick"] == "Lyra" and not a["is_pm"]
    with pytest.raises(ValueError):
        d.delete_agent("project-manager")


def test_tasks_and_activity(d):
    with pytest.raises(ValueError):
        d.create_task("x", "y", "local-coder", "/tmp")  # disabled until a server is set
    t1 = d.create_task("Theme toggle", "Add it.", "principal-engineer", "/tmp")
    t2 = d.create_task("Tests", "Test it.", "reviewer", "/tmp", after=[t1["id"]])
    assert t1["status"] == "waiting" and t2["after"] == [t1["id"]]
    with pytest.raises(ValueError):
        d.create_task("x", "y", "project-manager", "/tmp")
    with pytest.raises(ValueError):
        d.create_task("x", "y", "reviewer", "/tmp", after=[999])
    d.set_task(t1["id"], status="running", session="pm-41")
    assert [t["id"] for t in d.tasks("open")] == [t2["id"], t1["id"]]
    with pytest.raises(ValueError):
        d.delete_agent("principal-engineer")  # has open tasks
    with pytest.raises(ValueError):
        d.set_task(t1["id"], title="nope")
    assert "handed to Sirius" in d.events()[-1]["text"]


def test_souls_default_write_reset(d, tmp_path):
    pe = d.agent("principal-engineer")
    s = souls.read(tmp_path, pe)
    assert not s["custom"] and s["text"].startswith("# Sirius") and s["path"].endswith("principal-engineer/SOUL.md")
    s = souls.write(tmp_path, pe, "# Sirius\r\nBe kind.\r\n")
    assert s["custom"] and s["text"] == "# Sirius\nBe kind.\n"
    assert souls.reset(tmp_path, pe)["custom"] is False
    with pytest.raises(ValueError):
        souls.write(tmp_path, pe, "x" * (souls.MAX_BYTES + 1))
    with pytest.raises(ValueError):
        souls.path(tmp_path, "../etc")
    assert "project manager" in souls.read(tmp_path, d.pm())["text"]


def test_older_teams_get_the_engineer_once(tmp_path):
    from sidus.pm import db as pmdb
    path = tmp_path / "old.db"
    d = pmdb.DB(path)
    old = pmdb.OLD_TEXTS["principal-engineer"]
    d.update_agent("principal-engineer", {"strengths": old[0], "limits": old[1]})
    d.update_agent("refactorer", {"strengths": "My own words"})
    d.delete_agent("engineer")
    d.x("DELETE FROM meta WHERE key='team_v2'")
    d = pmdb.DB(path)
    assert d.agent("engineer")["model"] == "sonnet"
    assert d.agent("principal-engineer")["strengths"].startswith("Hard problems only")
    assert d.agent("refactorer")["strengths"] == "My own words"
    d.delete_agent("engineer")
    assert pmdb.DB(path).agent("engineer") is None   # removed by the owner: stays removed
