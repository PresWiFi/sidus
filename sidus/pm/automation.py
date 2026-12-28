"""Low-touch automation, run from the runner's tick: the daily check, usage alerts and the morning briefing.
No model is involved; the daily check types a request into the project manager's chat.

Settings are in pm.db meta ("automation"), as is what was already sent, so nothing is repeated after a restart."""
from __future__ import annotations

import re
import time

from .. import tmux
from ..config import env
from . import costs, goals, routing
from .db import OPEN, reviewed_task

DEFAULTS = {"daily": False, "daily_time": "08:00", "briefing": True, "briefing_time": "07:00", "alerts": True,
            "planning": False, "templates": False, "hooks_in": False, "memory": False, "memory_read": False, "memory_write": False,
            "ask_depth": 2, "ask_open": 3, "ask_daily": 10, "ask_tokens": 60_000, "ask_minutes": 10, "ask_wait": 15}
NUMBERS = {"ask_depth": (1, 5), "ask_open": (1, 20), "ask_daily": (0, 100), "ask_tokens": (1000, 1_000_000),
           "ask_minutes": (1, 120), "ask_wait": (1, 120)}
GRACE = {"daily": 6 * 3600, "briefing": 3 * 3600}   # how late a run may still happen
LEVELS = (95, 80)
HOLD = 70                                            # Claude usage from which the daily check holds Claude work
STALE = {"claude": 2 * 3600, "codex": 24 * 3600}     # Codex's token often lapses for hours when it isn't used
LABEL = {"claude": "Claude", "codex": "ChatGPT"}
NEW_WINDOW = 30 * 60                                 # a reset time that moved further than this is another window


def clock(value) -> str | None:
    """"8" or "08:30" as "HH:MM", or None."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d\d))?", str(value or "").strip())
    if not m or int(m[1]) > 23 or int(m[2] or 0) > 59:
        return None
    return f"{int(m[1]):02d}:{m[2] or '00'}"


def get_settings(d) -> dict:
    out = dict(DEFAULTS)
    for key, name in (("daily_time", "DAILY_HOUR"), ("briefing_time", "BRIEFING_HOUR")):
        out[key] = clock(env(name)) or out[key]
    return {**out, **(d.get_meta("automation") or {})}


def set_settings(d, changes: dict) -> dict:
    from . import memory   # not at the top: memory imports this module
    old = get_settings(d)
    saved = d.get_meta("automation") or {}
    for k, v in changes.items():
        if k not in DEFAULTS or v is None:
            continue
        if k.endswith("_time"):
            v = clock(v)
            if not v:
                raise ValueError("A time looks like 08:00.")
        elif k in NUMBERS:
            low, high = NUMBERS[k]
            if not low <= int(v) <= high:
                raise ValueError(f"{k} is {low:,} to {high:,}.")
            v = int(v)
        else:
            v = bool(v)
        saved[k] = v
    d.set_meta("automation", saved)
    if changes.get("hooks_in") is False:
        from . import hooks   # not at the top: hooks imports this module
        hooks.cancel_held(d)
    new = get_settings(d)
    if lines := memory.changes(old, new, DEFAULTS, "automation"):
        # Only while memory stays on: the click that turns it on or off records nothing.
        memory.decide(d, "You changed automation settings.\n" + "\n".join(lines.values()), lines,
                      enabled=bool(old["memory"] and new["memory"]))
    return new


def planning(d) -> bool:
    """Goals, milestones, priority and deadlines. Off until the owner turns it on."""
    return bool(get_settings(d)["planning"])


def templates(d) -> bool:
    """Business templates (templates.py). Off until the owner turns it on."""
    return bool(get_settings(d)["templates"])


def _due(d, kind: str, at: str, now: float) -> str | None:
    """The date of the run that is due now and hasn't happened, or None."""
    hour, minute = map(int, at.split(":"))
    for back in (0, 86400):
        t = time.localtime(now - back)
        start = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1))
        if start <= now:
            day = time.strftime("%Y-%m-%d", time.localtime(start))
            return day if now - start < GRACE[kind] and d.get_meta(f"{kind}_last") != day else None
    return None


def _claude(d, now: float) -> tuple[float | None, float | None]:
    """The Claude 5-hour and weekly usage."""
    a = {"adapter": "claude", "model": ""}
    return tuple(routing._pct(a, d.get_meta("plans"), now, short) for short in (True, False))


def _pct(v: float | None) -> str:
    return "unknown" if v is None else f"{v:.0f}%"


# ---------- usage alerts ----------

def alerts(r, now: float) -> None:
    d = r.d
    if not get_settings(d)["alerts"]:
        return
    plans = d.get_meta("plans") or {}
    sent, stale = d.get_meta("alerted") or {}, d.get_meta("stale") or {}
    before = (dict(sent), dict(stale))
    used = {a["adapter"] for a in d.agents() if a["enabled"]}
    for platform, windows in plans.items():
        for w in windows:
            key, resets = f"{platform}:{w['name']}", w.get("resets")
            old = sent.get(key)
            if old and old["resets"] and (now >= old["resets"] or resets and abs(resets - old["resets"]) > NEW_WINDOW):
                del sent[key]
                old = None
            if resets and resets <= now:
                continue   # a reading from a window that has ended
            level = next((x for x in LEVELS if w["pct"] >= x), 0)
            if not level:
                if old and not resets:
                    del sent[key]
                continue
            if old and old["level"] >= level:
                continue
            until = f" It resets {time.strftime('%b %-d, %H:%M', time.localtime(resets))}." if resets else ""
            r.notify(f"{w['name']} usage at {w['pct']:.0f}%", f"Passed {level}%.{until}")
            sent[key] = {"level": level, "resets": resets}
        if windows and platform in used:
            age = now - max(w["as_of"] for w in windows)
            if age <= STALE[platform]:
                stale.pop(platform, None)
            elif not stale.get(platform):
                r.notify(f"{LABEL[platform]} usage data is stale",
                         f"The last reading is {age / 3600:.0f} hours old, so usage alerts for it may be missing.")
                stale[platform] = True
    if (sent, stale) != before:
        d.set_meta("alerted", sent)
        d.set_meta("stale", stale)


# ---------- deadlines: they only notify, they never start work ----------

def _dated(d) -> list[tuple[str, str, str]]:
    """(key, label, due date) of everything unfinished that has one. A review goes with its task, and the milestones
    of a closed goal are left out."""
    out = [(f"{kind}:{x['id']}", f"{kind} {x['id']} {x['title'][:80]}", x["due"])
           for kind, table in (("goal", "goals"), ("milestone", "milestones"))
           for x in d.q(f"SELECT id, title, due FROM {table} WHERE status='open' AND due IS NOT NULL "
                        + ("AND goal IN (SELECT id FROM goals WHERE status='open') " if kind == "milestone" else "")
                        + "ORDER BY id")]
    # done with a branch nobody merged or discarded is not finished yet
    out += [(f"task:{t['id']}", f"task #{t['id']} {t['title'][:80]}", t["due"]) for t in d.q(
        f"""SELECT id, title, due, status, collected, review, reviewed, repo, branch, base_branch, "merge",
            review_of, retry_of, EXISTS (SELECT 1 FROM tasks r WHERE r.retry_of=t.id AND r.milestone IS t.milestone) AS retried
            FROM tasks t WHERE due IS NOT NULL AND review_of IS NULL AND (
            status IN ({','.join(f"'{s}'" for s in OPEN)})
            OR status='done' AND branch IS NOT NULL AND COALESCE("merge", '') NOT IN ('merged', 'discarded')
) ORDER BY id""") if not reviewed_task(t, d.task) and (t["status"] != "done" or not goals.left_to_retry(t))]
    out += [(f"backlog:{x['id']}", f"backlog item {x['id']} {x['text'][:80]}", x["due"])
            for x in d.backlog() if x["due"]]
    return out


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def deadlines(r, now: float) -> None:
    """One notice on the due date (within 24 h of its end) and one once it has passed, for each item and date."""
    d = r.d
    if not planning(d):
        return
    today, sent = _day(now), d.get_meta("deadlines") or {}
    for key, label, due in _dated(d):
        kind = "overdue" if due < today else "soon" if due == today else None
        mark = f"{due} {kind}"
        if not kind or mark in sent.get(key, []):
            continue
        sent[key] = [*sent.get(key, []), mark]
        with d.tx():
            if kind == "overdue" and key.startswith("milestone:"):
                item = int(key.split(":")[1])
                d.add_event("milestone.overdue", {"milestone": item}, f"milestone {item} overdue")
            d.set_meta("deadlines", sent)   # before the notice: a restart must not send it again
        r.notify("Overdue" if kind == "overdue" else "Due within 24 h", f"{label[0].upper()}{label[1:]} (due {due})")


def deadline_line(d, now: float) -> str:
    today = _day(now)
    groups = [(name, [label for _, label, due in _dated(d) if test(due)])
              for name, test in (("overdue", lambda due: due < today), ("due within 24 h", lambda due: due == today))]
    parts = [f"{len(rows)} {name} ({'; '.join(rows[:5])}{'; …' if len(rows) > 5 else ''})" for name, rows in groups if rows]
    return "Deadlines: " + (", ".join(parts) or "none due")


# ---------- morning briefing ----------

def briefing_text(r, now: float, chat_tokens=lambda claude_id: None) -> str:
    d = r.d
    nick = lambda i: (d.agent(i) or {}).get("nick", i)  # noqa: E731
    tasks = d.tasks(limit=1_000_000)
    line = lambda t: f"#{t['id']} {t['title'][:80]} ({nick(t['agent'])}, {t['status'].replace('_', ' ')})"  # noqa: E731

    def section(title: str, rows: list[str]) -> str:
        if not rows:
            return f"{title}: none"
        more = [f"and {len(rows) - 10} more"] if len(rows) > 10 else []
        return "\n".join([f"{title} ({len(rows)}):", *(f"- {x}" for x in rows[:10] + more)])

    owner = [t for t in tasks if t["status"] in ("needs_ok", "needs_you") or t["merge"] == "proposed" and t["branch"]]
    plans = d.get_meta("plans") or {}
    windows = [f"{w['name']}: {w['pct']:.0f}%" for ws in plans.values() for w in ws
               if not w.get("resets") or w["resets"] > now]
    spend = [f"{nick(w['id'])}: {w['tokens']:,} tokens" + (f", ${w['cost_usd']:.2f}" if w["cost_usd"] else "")
             for w in costs.summary(d, now - 86400, chat_tokens, r.used)["workers"]]
    return "\n\n".join([
        section("Open tasks", [line(t) for t in tasks if t["status"] in ("waiting", "needs_ok", "queued", "running", "needs_you")]),
        section("Needs you", [line(t) + (" merge proposed" if t["merge"] == "proposed" else "") for t in owner]),
        section("Failed in the last 24 h", [line(t) for t in tasks
                                            if t["status"] == "failed" and (t["finished"] or 0) >= now - 86400]),
        section("Usage", windows),
        section("Spend in the last 24 h", spend),
        f"Backlog: {len(d.backlog())}",
        conversations_line(r, now),
        *([deadline_line(d, now)] if planning(d) else [])])


def conversations_line(r, now: float) -> str:
    n = r.d.q("SELECT COUNT(DISTINCT thread) AS n FROM thread_messages WHERE ts>?", (now - 86400,))[0]["n"]
    tokens = costs.summary(r.d, now - 86400, so_far=r.used)["conversations"]["tokens"]
    return f"Conversations in the last 24 h: {n} thread{'s' if n != 1 else ''}, {tokens:,} tokens"


def briefing(r, now: float) -> None:
    d = r.d
    s = get_settings(d)
    if s["briefing"] and (day := _due(d, "briefing", s["briefing_time"], now)):
        d.set_meta("briefing_last", day)
        r.notify("Morning briefing", briefing_text(r, now, r.chat_tokens))


# ---------- daily check ----------

def daily_text(d, items: list[dict], now: float) -> str:
    short, week = _claude(d, now)
    hold = short is None or week is None or max(short, week) >= HOLD
    rule = ("Hold Claude work: start nothing on a Claude worker (only other platforms)."
            if hold else f"Hold Claude work if either reaches {HOLD}%.")
    backlog = "\n".join(f"- {x['id']}: {' '.join(x['text'].split())[:300]}" for x in items[:30])
    return (f"[Sidus] Daily check. Start at most 2 backlog items; skip anything that is marketing. "
            f"Claude usage: 5h {_pct(short)}, 7d {_pct(week)}. {rule} "
            f"Remove an item with backlog_remove once you've handed it out.\nBacklog:\n{backlog}")


def daily(r, live: dict, now: float) -> bool:
    """True if it typed into the project manager's chat."""
    from . import adapters
    from .runner import PM_SESSION, pm_session_kwargs
    d = r.d
    s = get_settings(d)
    if not s["daily"] or d.get_meta("rotation") or not (day := _due(d, "daily", s["daily_time"], now)):
        return False
    items = d.backlog()
    if not items:
        d.set_meta("daily_last", day)
        d.log("chat", "Daily check: the backlog is empty")
        return False
    pm = live.get(PM_SESSION)
    if not pm:   # open its chat; the request goes in once it is ready
        if r.pm_cwd:
            try:
                r.new_session(r.pm_cwd, **pm_session_kwargs(d, r.base))
            except (tmux.TmuxError, ValueError, OSError) as e:
                d.set_meta("daily_last", day)   # not every few seconds all morning
                d.log("chat", f"Daily check: couldn't open the chat: {e}")
                r.notify("Daily check didn't run", f"Couldn't open the chat: {e}")
        return False
    if adapters.tab_status(pm) != "idle":
        return False
    r.send_text(PM_SESSION, daily_text(d, items, now))
    d.set_meta("daily_last", day)
    d.log("chat", "Daily check sent")
    return True
