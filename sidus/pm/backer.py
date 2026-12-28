"""What backs the project manager: the owner's pick at setup or on the Team page. Only the web sign-in reaches this."""
from __future__ import annotations

import time

from .. import tmux
from . import adapters, authority, manager_box, memory, policy
from .db import BACKER, DEFAULT_AGENTS

STARTERS = {a["id"]: a for a in DEFAULT_AGENTS if a.get("enabled", 1) and not a.get("is_pm") and not a.get("operator")}
AUTO = {"local": "auto", "free": "ask", "paid": "ask", "plan": "under"}   # when a worker starts without asking


def view(d) -> dict:
    pm, boxed = d.pm(), manager_box.wanted(d)
    options = [{**a.info(), "needs_box": a.pm_needs_box and not boxed} for a in adapters.adapters().values() if a.pm]
    return {"options": options, "current": {k: pm[k] for k in ("adapter", "model", "server")}, "problem": problem(d), "warning": adapters.get(pm["adapter"]).pm_warning(pm),
            "nick": pm["nick"], "limited": authority.limited(d), "same_authority": authority.same(d)}


def problem(d) -> str | None:
    """Why the chat can't start now."""
    pm = d.pm()
    try:
        adapters.get(pm["adapter"]).pm_check(pm, manager_box.wanted(d))
    except (ValueError, OSError) as e:
        return str(e)
    return None


def pick(d, adapter: str, model: str = "", server: str = "", *, team: bool = False,
         same_authority: bool | None = None) -> dict:
    """Put the project manager on a platform. team: at setup, also the starter workers nobody changed. same_authority: the
    owner's choice for a platform that only proposes; None leaves it, and a new platform, model or server turns it off."""
    p = adapters.get(adapter)
    fields = {"adapter": adapter, "model": model.strip(), "server": server.strip() if p.needs_server else ""}
    before, proposed = d.pm(), authority.limited(d)
    if adapter == "claude" and not fields["model"] and before["adapter"] != "claude":
        fields["model"] = next(a["model"] for a in DEFAULT_AGENTS if a.get("is_pm"))
    if p.pm_needs_box and not manager_box.wanted(d):
        policy.set_settings(d, {"manager_sandbox": True})   # raises if it can't start
        if not manager_box.wanted(d):
            raise ValueError(f"{p.label} needs the project manager's sandbox, and SIDUS_MANAGER_SANDBOX turns it off.")
    pm = d.update_agent(before["id"], fields, owner=True)
    changed = {k: pm[k] for k in BACKER if pm[k] != before[k]}
    if p.pm_proposes and same_authority is not None and same_authority != authority.same(d):
        policy.set_settings(d, {"pm_same_authority": same_authority})
        d.log("chat", f"{pm['nick']} {'decides like on Claude' if same_authority else 'only proposes'}")
    if team:
        _team(d, p, fields)
    if changed:
        d.log("chat", f"{pm['nick']} now runs on {p.label}{' · ' + pm['model'] if pm['model'] else ''}")
        lines = memory.changes(before, pm, BACKER, f"agent:{pm['id']}")
        memory.decide(d, f"You changed what the project manager runs on.\n{chr(10).join(lines.values())}", lines)
    switch(d, changed=bool(changed), proposed=proposed)
    return view(d)


def _team(d, p, fields: dict) -> None:
    """The starter workers follow the pick, unless the owner changed them. On Claude they stay the starter team."""
    for i, first in STARTERS.items():
        a = d.agent(i)
        if not a or "edited" in d.touched(a):
            continue
        new = {k: first.get(k, "") for k in (*BACKER, "tier", "limits")} | {"auto": first.get("auto", "ask")}
        if p.id != "claude" and first["adapter"] != p.id:
            new = {**fields, "tier": p.tier, "auto": AUTO[p.tier], "limits": f"Runs on {p.label}, like the project manager."}
        new = {k: v for k, v in new.items() if a[k] != v}
        if new:
            d.update_agent(i, new, owner=True)
            # update_agent() marks it as edited, and this wasn't the owner's own edit: another pick may change it again.
            d.x("DELETE FROM agent_touched WHERE agent=? AND created=? AND what='edited'", (i, a["created"]))


def switch(d, tabs=None, stop=tmux.stop, changed: bool = False, proposed: bool = True) -> None:
    """Get the chats off a platform that isn't picked any more, or off the old model or server (changed). A chat that can
    still answer writes its handoff note first, and the runner then opens the new one. One that only proposed (proposed) is closed at once: from now on its token would
    decide. So is one that never got to work, for example at a sign-in screen."""
    picked = d.pm()["adapter"]
    for tab in tmux.list_sessions() if tabs is None else tabs:
        platform = adapters.tab_platform(tab)
        main = tab["name"] == "pm"
        if platform == picked and not changed or not main and not (tab.get("launch") or {}).get("pm"):
            continue
        if adapters.get(platform).pm_proposes and proposed or main and adapters.tab_status(tab) not in ("busy", "idle", "waiting"):
            stop(tab["name"])
            if tab.get("claude_id") and d.chat(tab["claude_id"]):
                d.end_chat(tab["claude_id"], time.time(), None, None, platform)
            if main:
                d.set_meta("rotation", None)
        elif main:
            d.set_meta("rotate_now", True)
    chat = d.open_chat()
    if chat and chat["platform"] != picked:
        d.set_meta("pm_resume", None)
