"""Everything that waits on the owner, in one place, so each item is announced once: proposed merges, task approvals,
tasks that need the owner, hire and deploy requests, and questions. What was announced is kept in pm.db, so a restart repeats
nothing. A reply to one of these notifications does nothing: the owner decides in Sidus.
"""
from __future__ import annotations

from ..notify.telegram import scrub
from . import deploy_request, hires, policy


def _short(text: str | None) -> str:
    return scrub(text or "")[:500]   # scrubbed before cutting: half a key isn't recognized


def items(r) -> dict[str, dict | None]:
    """key -> {title, body, link, session}. None: not the owner's turn yet, but not to be announced again either.
    Only {session}: announced elsewhere, listed so its idle tab isn't announced too."""
    d, out = r.d, {}
    link = f"{policy.base_url()}/#/tasks"
    nick = lambda i: (d.agent(i) or {}).get("nick", i)  # noqa: E731

    def add(key: str, title: str, body: str, session: str | None = None) -> None:
        out[key] = {"title": title, "body": body, "link": link, "session": session}

    auto = r.automate and policy.get_settings(d)["auto_merge"] and not d.limits()["paused"]
    held = d.get_meta("merge_held") or {}
    for t in sorted(d.tasks(limit=100_000), key=lambda t: t["id"]):
        name = f"#{t['id']} {t['title']}"
        if t["merge"] == "proposed" and t["branch"]:
            if auto and str(t["id"]) not in held:
                out[f"merge:{t['id']}"] = None   # the automatic merge hasn't decided yet
            elif t["sidus_check"].get("state") == "pending":
                out[f"merge:{t['id']}"] = None   # can't be merged until its merge result is tested
            else:
                bad = {"failed": "failed", "timeout": "timed out"}.get(t["sidus_check"].get("state"))
                add(f"merge:{t['id']}", "A merge needs your OK", f"{name}: {_short(t['merge_note'])}"
                    + (f"\nSidus's test of the merge result {bad}." if bad else ""))
        if t["status"] == "needs_ok":
            add(f"ok:{t['id']}", f"{nick(t['agent'])} needs your OK", name)
        # A scheduled agent's block is announced from its Agents page event, which also takes the answer.
        elif t["status"] == "needs_you" and t["mode"] == "agent" and t["scheduled"]:
            out[f"task:{t['id']}"] = {"session": t["session"]}
        elif t["status"] == "needs_you":
            add(f"task:{t['id']}", "A task is waiting on you", f"{name}: {_short(t['result'])}", t["session"])
    for row in d.q("SELECT id FROM hire_requests WHERE status='owner' ORDER BY id"):
        h = hires.get(d, row["id"])
        config = h["config"]
        add(f"hire:{h['id']}", f"Hire request: {h['role']}", "\n".join([
            f"Role: {h['role']}", f"Reason: {h['why']}", f"Workload: {h['workload']}",
            f"Estimated cost: {hires.cost(d, config)}",
            f"Config: {hires.OPTIONS[config['option']][3]}, 1 task at a time, {config['task_tokens']:,} tokens and "
            f"{config['task_minutes']} minutes a task, folders: {', '.join(config['folders']) or 'its own'}, no homelab, "
            "starts turned off", f"Project manager: {h['notes']}"]))
    if x := d.get_meta(deploy_request.KEY):
        add(f"deploy:{x['id']}", "A deploy needs your OK",
            f"Sidus {x['live_version']} to {x['version']} ({x['commit'][:7]}): {_short(x['note'])}")
    for q in d.q("SELECT id, thread, sender, text, asker_task FROM thread_messages "
                 "WHERE recipient='owner' AND kind='question' AND state='pending' ORDER BY id"):
        asker = d.task(q["asker_task"]) if q["asker_task"] else None
        add(f"question:{q['id']}", f"{nick(q['sender'])} has a question", f"Thread #{q['thread']}: {_short(q['text'])}",
            asker["session"] if asker else None)
    return out


def tick(r) -> None:
    now = items(r)
    seen = set(r.d.get_meta("announced") or [])
    new = [k for k, v in now.items() if v and "title" in v and k not in seen]
    r.waiting(now, new)
    with r.d.tx():
        for k in new:
            r.d.add_event("attention.added", {"key": k}, f"waiting on the owner: {k}")
        r.d.set_meta("announced", [k for k, v in now.items() if v or k in seen])
