"""The web Inbox: what each row carries, running work, and dismissing failed tasks."""
import pytest

from sidus import integrations
from sidus.pm import db as pmdb
from sidus.pm import api as pmapi

from conftest import WORKSPACE


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(pmapi, "_db", pmdb.DB(tmp_path / "pm.db"))


def make(status, **kw):
    d = pmapi.db()
    t = d.create_task(f"{status} task", "Goal", "engineer", str(WORKSPACE), **kw)
    return d.set_task(t["id"], status=status)


def items(client):
    return client.get("/api/integrations/attention").json()["items"]


def test_rows_carry_details_and_running_work_is_listed(client):
    ok = make("needs_ok", risk="May sign everyone out", priority=1, kind="code")
    make("running")
    got = {i["kind"]: i for i in items(client)}
    row = got["task_approval"]
    assert row["id"] == ok["id"] and row["priority"] == "High" and row["access"] == "Project code, on its own branch"
    assert row["agent"]["nick"] and row["project"] and got["working"]["access"] == "Nothing, it only reads"
    assert "working" not in {a["kind"] for a in integrations.attention_view()}


def test_dismiss_hides_a_failed_task_and_keeps_it(client):
    t = make("failed")
    url = f"/api/integrations/attention/failed/{t['id']}/dismiss"
    assert any(i["kind"] == "task_failed" for i in items(client))
    assert client.post(url).status_code == 200
    assert not any(i["kind"] == "task_failed" for i in items(client))
    assert pmapi.db().task(t["id"])["status"] == "failed"


def test_only_failed_tasks_can_be_dismissed(client):
    t = make("needs_ok")
    assert client.post(f"/api/integrations/attention/failed/{t['id']}/dismiss").status_code >= 400
    assert client.post("/api/integrations/attention/failed/999/dismiss").status_code == 404
