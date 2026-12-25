"""Owner and project manager decisions become memory records."""
import asyncio

import pytest
from fastapi import Response

from sidus.pm import api, automation, deploy_request, hires, memory, policy
from sidus.pm import db as pmdb
from sidus.pm.memory import OWNER
from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401


@pytest.fixture
def d(tmp_path, monkeypatch):
    db = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(api, "_db", db)
    automation.set_settings(db, {"memory": True})
    return db


def records(d):
    return d.q("""SELECT r.*, t.text, (SELECT state FROM mem_states WHERE record=r.id ORDER BY id DESC LIMIT 1) AS state
                  FROM mem_records r JOIN mem_text t ON t.record=r.id WHERE r.source_id LIKE 'decision/%' ORDER BY r.id""")


def test_settings_change_once_supersedes_and_hides_secrets(d):
    before = len(records(d))
    policy.set_settings(d, {"test_cmd": "API_TOKEN=hunter2hunter2 pytest"})
    policy.set_settings(d, {"test_cmd": "pytest"})
    policy.set_settings(d, {"test_cmd": "pytest"})   # no change
    with pytest.raises(ValueError):
        policy.set_settings(d, {"deploy_after": "never"})
    first, second = records(d)[before:]
    assert "hunter2" not in first["text"] + second["text"]
    assert (first["author"], first["state"], second["state"]) == ("owner", "superseded", "confirmed")
    assert d.q("SELECT source, target FROM mem_links WHERE kind='supersedes'") == [
        {"source": second["id"], "target": first["id"]}]


def test_off_records_nothing(d):
    automation.set_settings(d, {"memory": False})
    n = memory.count(d, OWNER)
    policy.set_settings(d, {"test_cmd": "pytest"})
    automation.set_settings(d, {"alerts": False})
    assert memory.count(d, OWNER) == n


def test_team_access_and_limits(d):
    n = len(records(d))
    a = d.agents()[-1]["id"]
    asyncio.run(api.update_agent(a, api.AgentIn(denied=["homelab"])))
    asyncio.run(api.update_agent(a, api.AgentIn(nick="Renamed")))   # not access
    asyncio.run(api.put_limits(api.LimitsIn(paused=True)))
    assert len(records(d)) == n + 2


def test_webhook_secrets_stay_out(d):
    asyncio.run(api.set_hooks(api.HooksIn(url="https://example.com/services/SECRETPATH", new_secret=True), Response()))
    text = records(d)[-1]["text"]
    assert "example.com" in text and "SECRETPATH" not in text and d.get_meta("hooks_out", {}).get("secret", "-") not in text


def test_deploy_dismiss_is_not_indexed_twice(d):
    d.set_meta(deploy_request.KEY, {"id": 1, "version": "1.0", "commit": "a" * 40})
    n = len(records(d))
    with pytest.raises(ValueError):
        deploy_request.dismiss(d, 2)
    deploy_request.dismiss(d, 1)
    assert len(records(d)) == n + 1
    event = d.q("SELECT MAX(id) AS id FROM events")[0]["id"]
    assert memory._event_items(d, str(event)) == {}


def test_hire_declined_by_owner_and_project_manager(d):
    n = len(records(d))
    for i, decide in enumerate((lambda h: hires.decline(d, h), lambda h: hires.review(d, h, "decline", "not needed"))):
        h = d.x("INSERT INTO hire_requests (requester, task, role, why, workload, tier, status, config, created) "
                "VALUES ('x', 1, 'r', 'w', 'w', 'local', 'review', '{\"role\": \"r\"}', 0)")
        decide(h)
    mine, theirs = records(d)[n:]
    assert (mine["author"], mine["channel"]) == ("owner", "owner")
    assert (theirs["author"], theirs["channel"], theirs["state"]) == (d.pm()["id"], "agent", "unconfirmed")


def test_merge_auto_merge_discard_and_merge_all(auto):
    d, r, _, _, proposed, _ = auto
    automation.set_settings(d, {"memory": True})
    start = len(records(d))
    def tested(*names):   # a merge needs Sidus's test of the merge result
        tasks = [proposed(n) for n in names]
        for _ in tasks:
            r.check()
        return [t["id"] for t in tasks]

    tested("a.txt")
    policy.auto_merge(r, 1)
    r.merge(tested("b.txt")[0])
    r.discard(proposed("c.txt")["id"])
    r.merge_all(tested("d.txt", "e.txt"))   # the second waits for a new test
    with pytest.raises((ValueError, KeyError)):
        r.merge(999)
    got = records(d)[start:]
    assert [x["author"] for x in got] == ["Sidus", "owner", "owner", "owner"]
    events = d.q("SELECT id FROM events WHERE kind='approval' AND (text LIKE 'You %' OR text LIKE 'Sidus merged%')")
    assert events and all(memory._event_items(d, str(e["id"])) == {} for e in events)
