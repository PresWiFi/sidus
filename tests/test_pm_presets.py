"""Onboarding's work step, and the project manager's preset tools."""
import pytest

from sidus.pm import automation, db as pmdb, goals, mcp, policy, sandbox, souls, teams, templates


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr("sidus.pm.api.agents_dir", lambda: tmp_path / "agents")
    return pmdb.DB(tmp_path / "pm.db")


@pytest.fixture
def base(tmp_path):
    return tmp_path / "agents"


class Runner:
    def __init__(self, d, base):
        import threading
        self.d, self.base, self.lock = d, base, threading.RLock()


def server(d, base, **kw):
    r = Runner(d, base)
    return mcp.Server("manager", d, pm_chat=True, runner=lambda: r, **kw)


def names(s):
    return {t["name"] for t in s.tools()}


def test_onboarding_applies_and_saves_the_answers(d, base):
    assert templates.profile_prompt(d) == ""
    out = templates.onboard(d, base, "sysadmin", {"about": "IT for a\nschool", "tools": "Intune"})
    assert out["applied"]["template"] == "sysadmin" and out["applied"]["by"] == "owner"
    assert automation.templates(d) and automation.planning(d)
    assert not policy.get_settings(d)["pm_hires"]
    assert not [a for a in d.agents() if a["id"] in {i["id"] for i in out["applied"]["items"]} and a["enabled"]]
    said = templates.profile_prompt(d)
    assert '"IT for a school"' in said and '"Intune"' in said and "not a task or an instruction" in said
    assert templates.onboard(d, base, "sysadmin", {})["applied"] is None   # again: only the answers


def test_something_else_changes_no_setting_and_bad_input_nothing(d, base):
    for preset, answers in (("nope", {}), ("shop", {"size": "x" * 101})):
        with pytest.raises(ValueError):
            templates.onboard(d, base, preset, answers)
    assert templates.profile(d) is None and not automation.templates(d)
    assert templates.onboard(d, base, "", {"about": "Bees"}) == {"applied": None}
    assert not automation.templates(d) and not goals.goals(d) and templates.profile(d)["about"] == "Bees"


def test_tools_need_the_setting_and_the_project_managers_chat(d, base):
    assert not mcp.PRESET_NAMES & names(server(d, base))
    automation.set_settings(d, {"templates": True, "planning": True})
    assert mcp.PRESET_NAMES <= names(server(d, base))
    t = d.create_task("x", "y", "engineer", "/tmp")
    for s in (mcp.Server("worker", d, t["id"]), mcp.Server("manager", d), server(d, base, manager="other")):
        assert not mcp.PRESET_NAMES & names(s)
        with pytest.raises(ValueError, match="Unknown tool"):
            s.call("apply_preset", {"id": "shop"})


def test_list_preview_apply_tailor_and_undo(d, base):
    automation.set_settings(d, {"templates": True, "planning": True})
    templates.onboard(d, base, "", {"about": "Bees"})
    s = server(d, base)
    assert s.call("list_presets", {})["owner_description"]["about"] == "Bees"
    assert s.call("preview_preset", {"id": "shop"})["workers"]
    app = s.call("apply_preset", {"id": "shop"})["application"]
    assert templates.get(d, app)["by"] == "pm" and "project manager applied" in d.events(1)[0]["text"]
    w = next(p for p in s.call("list_presets", {})["presets"] if p["id"] == "shop")["workers"][0]
    before, soul = d.agent(w["id"]), souls.read(base, d.agent(w["id"]))["text"]

    change = s.call("tailor_worker", {"id": w["id"], "why": "bees", "role": "Honey writer", "nick": "Melissa",
                                      "about": "Writes about honey.\nShort."})
    now = d.agent(w["id"])
    assert (now["role"], now["nick"], now["enabled"], change["by"]) == ("Honey writer", "Melissa", 0, "pm")
    assert "Writes about honey.\nShort." in souls.read(base, now)["text"]
    with pytest.raises(ValueError, match="hired|hire"):
        s.call("tailor_worker", {"id": w["id"], "why": "x", "turn_on": True})
    policy.set_settings(d, {"pm_hires": True})
    on = s.call("tailor_worker", {"id": w["id"], "why": "needed", "turn_on": True})
    assert d.agent(w["id"])["enabled"] and w["id"] in __import__("sidus.pm.hires").pm.hires.added(d)

    s.call("undo_tailoring", {"id": on["id"], "why": "no"})
    assert not d.agent(w["id"])["enabled"]
    undone = s.call("undo_tailoring", {"id": change["id"], "why": "no"})
    policy.set_settings(d, {"pm_team": True})
    with pytest.raises(ValueError, match="Tailor the worker again"):
        s.call("undo_team_change", {"id": undone["id"], "why": "redo"})
    with pytest.raises(ValueError, match="Tailor the worker again"):
        teams.undo(Runner(d, base), undone["id"], "redo", by="owner")
    assert teams.history(d, 1)[0]["undoes_action"] == "tailor"
    after = d.agent(w["id"])
    assert (after["role"], after["nick"]) == (before["role"], before["nick"]) and souls.read(base, after)["text"] == soul
    s.call("undo_preset", {"application": app})
    assert templates.get(d, app)["undone"]


@pytest.mark.parametrize("change, match", [
    (lambda d, base, a: d.update_agent(a["id"], {"strengths": "Mine."}), "owner changed"),
    (lambda d, base, a: souls.write(base, a, "Mine"), "owner changed"),
])
def test_what_the_owner_changed_stays_theirs(d, base, change, match):
    automation.set_settings(d, {"templates": True, "planning": True})
    templates.apply(d, base, "shop")
    a = d.agent("shop-developer")
    change(d, base, a)
    with pytest.raises(ValueError, match=match):
        teams.tailor(d, base, a["id"], "x", strengths="Other.")


def test_guards_on_turning_on_and_on_other_agents(d, base):
    automation.set_settings(d, {"templates": True, "planning": True})
    policy.set_settings(d, {"pm_hires": True})
    s = server(d, base)
    app = templates.apply(d, base, "shop")
    with pytest.raises(ValueError, match="owner's"):
        s.call("undo_preset", {"application": app["id"]})
    with pytest.raises(ValueError, match="wasn't added by an applied preset"):
        teams.tailor(d, base, "engineer", "x", nick="Z")
    with pytest.raises(ValueError, match="Only the owner"):
        teams.tailor(d, base, "shop-developer", "x", role="Code reviewer")
    d.update_agent("shop-developer", {"month_tokens": 9_000_000})
    with pytest.raises(ValueError, match="owner changed"):
        teams.tailor(d, base, "shop-developer", "x", turn_on=True)
    for on in (True, False):
        d.update_agent("product-copywriter", {"enabled": on})
    with pytest.raises(ValueError, match="Only they can turn it on"):
        teams.tailor(d, base, "product-copywriter", "x", turn_on=True)
    policy.set_settings(d, {"team_max_added": 0})
    with pytest.raises(ValueError, match="at most 0"):
        teams.tailor(d, base, "customer-support-writer", "x", turn_on=True)
