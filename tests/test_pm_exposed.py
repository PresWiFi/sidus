"""The Phone page's list of what runs outside the sandbox."""
from sidus import schedules, tmux
from sidus.agents import cron
from sidus.agents import api as jobs
from sidus.pm import api as pmapi
from sidus.pm import decisions, scheduled

from test_pm_policy import auto  # noqa: F401
from test_pm_runner import env  # noqa: F401
from test_telegram_buttons import tg  # noqa: F401


def names(r, kind):
    return [x["name"] for x in decisions.exposed(r) if x["kind"] == kind]


def test_lists_each_kind_and_blocks_nothing(tg, monkeypatch, client, anon):
    d, r = tg.d, tg.r
    monkeypatch.setattr(schedules, "tasks", lambda: [{"name": "nightly", "enabled": True}, {"name": "off", "enabled": False}])
    monkeypatch.setattr(cron, "jobs", lambda: [cron.Job("* * * * *", "x", "crontab", agent="backup")])
    scheduled.create(d, "report", {"command": "true"})
    scheduled.create(d, "halted", {"command": "true"})
    jobs.set_paused("halted", True)
    assert names(r, "operator") == []
    d.x("UPDATE agents SET enabled=1 WHERE id='operator'")
    tg.live.update({
        "plain": {"name": "plain", "label": "shell", "launch": {}},
        "boxed": {"name": "boxed", "launch": {"box": "/b"}},
        "left": {"name": "left", "launch": {"box": "/b"}, "exit": 0},
    })
    assert names(r, "operator") == [d.agent("operator")["nick"]]
    assert names(r, "prompt") == ["nightly"]
    assert {"backup", "report"} <= set(names(r, "script")) and "halted" not in names(r, "script")
    tabs = names(r, "tab")
    assert {"shell", "left"} <= set(tabs) and not {"boxed", "pm"} & set(tabs)
    assert decisions.problem(r) is None          # a warning only

    def fail():
        raise tmux.TmuxError("no server")
    monkeypatch.setattr(r, "list_sessions", fail)
    assert names(r, "tab") == ["Can't list the open tabs"]
    assert {"kind": "prompt", "name": "nightly"} in client.get("/api/notify").json()["exposed"]
    assert anon.get("/api/notify").status_code == 401
    assert pmapi.runner() is r
