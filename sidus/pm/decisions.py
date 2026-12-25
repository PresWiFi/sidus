"""What the owner can decide with a Telegram button (notify/buttons.py checks who tapped it): approve or deny a task or
a hire, merge a proposed branch, and pick an answer to a question. Not deploys, rollbacks or permission requests.

`offer` gives the text, the buttons and a hash of the item from one read. `decide` reads it again and refuses if the
hash differs. No MCP tool and no route calls this. Text written by agents is put on one line behind a label, so it
can't pose as a line of Sidus's own."""
from __future__ import annotations

import hashlib
import json
import os
import time
import unicodedata
from dataclasses import dataclass, field

from .. import asks, schedules, tmux
from ..agents import cron
from ..agents import api as jobs
from . import hires, manager_box, policy, sandbox, scheduled, threads, worktrees

KINDS = ("ok", "hire", "merge", "question")   # of waiting.py's keys
STALE = "This has changed or was already decided."
FILES_SHOWN = 12
CUT = "… (cut"
NO_APPROVE = "Not all of it can be shown here, so there is no Approve button. Open it in Sidus."
INVISIBLE = "It has invisible characters, so there are no buttons. Open it in Sidus."
NOT_SHOWN = "Not every option can be shown here, so there are no buttons. Open it in Sidus."
# Invisible besides the categories below: the tag block, variation selectors (not U+FE0F, common in emoji), fillers.
UNSEEN = (range(0xE0000, 0xE0080), range(0xE0100, 0xE01F0), range(0xFE00, 0xFE0F),
          (0x115F, 0x1160, 0x3164, 0xFFA0, 0x034F))


@dataclass
class Offer:
    text: str
    state: str                         # a hash of what was shown
    buttons: list[tuple[str, str]]     # (label, action); none: it can only be decided in Sidus
    answers: dict = field(default_factory=dict)
    confirming: bool = False
    commit: str = ""                   # a merge: the branch's commit that `state` covers


def problem(r) -> str | None:
    """Buttons need every agent boxed in: outside its sandbox one could read the bot token or change the databases."""
    from .runner import PM_SESSION
    if not sandbox.enabled():
        return "Turn on the worker sandbox (SIDUS_SANDBOX) first: without it a worker could read the bot token."
    if not manager_box.wanted(r.d):
        return "Turn on Settings > Automation > Sandbox the project manager first: without it the chat could read the bot token."
    try:
        tabs = r.list_sessions()
    except (tmux.TmuxError, ValueError, OSError):
        return "Can't check that the project manager's chat runs in its sandbox."
    if any(not manager_box.boxed(x) for x in tabs
           if x["name"] == PM_SESSION or x.get("claude_id") and r.d.chat(x["claude_id"])):
        return "A project manager chat still runs without its sandbox. Restart or close it."
    return None


def exposed(r) -> list[dict]:
    """What runs outside the sandbox, so could read the bot token. For the Phone page to warn about; it blocks nothing."""
    out = [{"kind": "operator", "name": a["nick"]} for a in r.d.agents() if a["operator"] and a["enabled"]]
    out += [{"kind": "prompt", "name": t["name"]} for t in schedules.tasks() if t.get("enabled")]
    templates = scheduled.templates(r.d)
    paused = {x["name"] for x in jobs.q("SELECT name FROM agents WHERE paused=1")}
    if not sandbox.enabled():   # then Team's scheduled prompts run unboxed too
        out += [{"kind": "prompt", "name": t["title"]} for n, t in templates.items()
                if t["mode"] == "agent" and t["schedule"] and n not in paused]
    scripts = {n for n, t in templates.items() if t["mode"] == "script" and t["command"]}
    scripts |= {j.agent for j in cron.jobs() if j.agent}
    out += [{"kind": "script", "name": n} for n in sorted(scripts - paused)]
    operators = {t["session"] for t in r.d.q("SELECT session FROM tasks WHERE operator=1")}
    try:
        tabs = r.list_sessions()
    except (tmux.TmuxError, ValueError, OSError):
        return out + [{"kind": "tab", "name": "Can't list the open tabs"}]
    for x in tabs:
        if manager_box.ended(x):
            continue                    # only a note is left in it
        # A worker's tab leaves a plain shell behind, outside the sandbox, when its CLI exits. An operator's "box" is none.
        if not (x.get("launch") or {}).get("box") or x.get("exit") is not None or x["name"] in operators:
            out.append({"kind": "tab", "name": x.get("label") or x["name"]})
    return out


def item_of(note: dict) -> str | None:
    """What a notification lets the owner decide."""
    kind, _, item = (note["target_key"] or "").partition(":")
    if kind == "wait" and item.split(":")[0] in KINDS:
        return item
    target = note["target"] or {}
    if target.get("kind") == "tmux" and target.get("sid"):
        a = next((a for a in asks.pending().get(target["sid"], []) if a["kind"] == "question"), None)
        return f"ask:{a['id']}" if a else None
    return None


def _invisible(c: str) -> bool:
    if c in "\n\t\r":
        return False
    return unicodedata.category(c) in ("Cc", "Cf", "Cn", "Co", "Cs") or any(ord(c) in x for x in UNSEEN)


def visible(value) -> str:
    return "".join(c for c in str(value or "") if not _invisible(c))


def _line(value, limit: int = 300) -> str:
    """On one line, without invisible characters."""
    text = " ".join(visible(value).split())
    return text if len(text) <= limit else f"{text[:limit]}{CUT}, {len(text):,} characters in all)"


def _has_invisible(value) -> bool:
    if isinstance(value, str):
        return any(map(_invisible, value))
    if isinstance(value, dict):
        return _has_invisible([*value, *value.values()])
    return isinstance(value, (list, tuple)) and any(map(_has_invisible, value))


def _offer(lines: list[str], state, buttons, answers: dict | None = None) -> Offer:
    raw = json.dumps([state, answers or {}], sort_keys=True, default=str)
    return Offer(visible("\n".join(x for x in lines if x)), hashlib.sha256(raw.encode()).hexdigest(), buttons, answers or {})


def offer(r, item: str, answers: dict | None = None) -> Offer | None:
    """None: there is nothing to decide (any more)."""
    kind, _, ident = item.partition(":")
    if kind == "ask":
        return _ask(ident, answers or {})
    return {"ok": _task, "hire": _hire, "merge": _merge, "question": _question}[kind](r, int(ident))


APPROVE = [("Approve", "approve"), ("Deny", "deny")]


def _checked(lines: list[str], state, buttons, answers: dict | None = None, *, also=(),
             approval: bool = False, options: list[str] | None = None) -> Offer:
    """The one rule for text that isn't all there to see, for every kind of button. `state` and `also` hold the raw
    strings shown or acted on. An `approval` (task, hire) with anything invisible, cut or hidden as a secret can only
    be denied. Anything else with invisible characters gets no buttons, nor do `options` (the lines that start with
    each label) unless all of them are sent in full."""
    from ..notify.buttons import clip
    from ..notify.telegram import scrub
    out = _offer(lines, state, buttons, answers)
    sent = clip(scrub(out.text))
    invisible = _has_invisible([state, also])
    if approval and (invisible or sent != out.text or any(CUT in x for x in lines)):
        notice, keep = NO_APPROVE, [("Deny", "deny")]
    elif invisible:
        notice, keep = INVISIBLE, []
    elif any(CUT in x or f"\n{x}" not in sent for x in options or []):
        notice, keep = NOT_SHOWN, []
    else:
        return out
    return _offer([lines[0], notice, *lines[1:]], state, keep, answers)   # near the top: the end may be cut


def _task(r, task_id: int) -> Offer | None:
    t = r.d.task(task_id)
    if not t or t["status"] != "needs_ok":
        return None
    a = r.d.agent(t["agent"]) or {}
    shown = [t[k] for k in ("title", "brief", "criteria", "agent", "cwd", "kind", "homelab", "operator", "private", "after")]
    who = [a.get(k) for k in ("nick", "adapter", "server", "model", "tier", "homelab", "operator", "folders", "denied")]
    return _checked([
        f"{_line(a.get('nick', t['agent']), 60)} needs your OK", f"Task #{t['id']}: {_line(t['title'])}",
        "RUNS AS ROOT ON THIS MACHINE, outside the sandbox" if t["operator"] else "",
        "With homelab access" if t["homelab"] else "",
        f"Model: {a.get('adapter')} {a.get('model') or '(default)'} ({a.get('tier')})",
        f"{'Changes code' if t['kind'] == 'code' else 'Reads'} in {_line(t['cwd'])}", "",
        f"Brief: {_line(t['brief'], 1500)}",
        "Done when:" if t["criteria"] else "", *(f"- {_line(x, 500)}" for x in t["criteria"])], [shown, who], APPROVE, approval=True)


def _hire(r, hire_id: int) -> Offer | None:
    h = hires.get(r.d, hire_id)
    if h["status"] != "owner":
        return None
    c = h["config"]
    return _checked([
        f"Hire request #{h['id']}: {_line(h['role'])}", f"Model: {hires.OPTIONS[c['option']][3]}",
        f"Estimated cost: {hires.cost(r.d, c)}",
        f"1 task at a time, {c['task_tokens']:,} tokens and {c['task_minutes']} minutes a task, "
        f"{'homelab access' if c['homelab'] else 'no homelab'}, starts turned off",
        f"Folders: {_line(', '.join(c['folders'])) or 'its own'}",
        f"Reason: {_line(h['why'], 600)}", f"Workload: {_line(h['workload'], 600)}",
        f"Project manager says: {_line(h['notes'], 600)}",
        f"Its instructions: {_line(c['soul'], 800)}" if c["soul"] else ""],
        [h[k] for k in ("role", "why", "workload", "notes", "config")], APPROVE, approval=True)


def _reviews(d, t: dict) -> list[dict]:
    """The reviews that count, and earlier tries that said what damage it could do: a retry doesn't lift that."""
    counts = {x["id"] for x in d.reviews(t["id"])}
    return [x for x in d.reviews(t["id"], every=True) if x["id"] in counts or x["damage"].get("answer")]


def _damage(d, t: dict, head: str) -> list[str]:
    def says(x: dict) -> str:
        got = x["damage"]
        if not got.get("answer"):
            return "no answer"
        old = "" if got["commit"] == head else f" (about older commit {got['commit'][:7]})"
        return f"{got['answer'].upper()}{old}. {_line(got['reason'])}".strip()

    pm = f"- {d.pm()['nick']} (project manager): "
    out = [pm + (says(t) if t["damage"] or policy.asks_damage(d, t) else "not asked, this isn't Sidus's code")]
    for x in _reviews(d, t):
        verdict = {"approve": "approves", "changes": "WANTS CHANGES"}.get(x["verdict"], "no verdict")
        out.append(f"- {_line((d.agent(x['agent']) or {}).get('nick', x['agent']), 60)} (reviewer), {verdict}: {says(x)}")
    return ["Could it do damage?", *out]


def _web_only(r, t: dict) -> str:
    """Why this merge can't be done from Telegram, because it would change or deploy the running Sidus."""
    s = policy.get_settings(r.d)
    if policy._runs_from(t["repo"]):
        return "Sidus runs straight from this checkout, so a merge would change it at once. Merge it in Sidus."
    if os.path.realpath(t["repo"]) == s["deploy_repo"] and \
            (r.d.get_meta("deploy_pending") or policy.deploying(r.d, time.time())):
        return "A deploy is waiting or running. Merge it in Sidus."
    return ""


def _merge(r, task_id: int) -> Offer | None:
    d, t = r.d, r.d.task(task_id)
    if not t or t["merge"] != "proposed" or not t["branch"] or not t["collected"]:
        return None
    head = policy.branch_head(t)
    if not head:
        return None
    files = [c[0] for c in policy._brought({**t, "branch": head})]
    brings = sorted(o["id"] for o in d.tasks(limit=100_000) if o["id"] != t["id"] and o["branch"] and o["collected"]
                    and o["merge"] not in ("merged", "discarded") and worktrees.built_on(t, o))
    gone, blocked = policy._discarded_in(d, t), _web_only(r, t)
    try:
        base = worktrees.heads(t)[1]
        blocked = blocked or policy.untested(d, t)
    except (ValueError, OSError):
        base, blocked = "", blocked or "Git can't read the branches to merge. Open it in Sidus."
    check = t["sidus_check"]
    old = check.get("commit") and check["commit"] != head
    more = f" and {len(files) - FILES_SHOWN} more" if len(files) > FILES_SHOWN else ""
    reviews = [[x[k] for k in ("id", "status", "verdict", "damage")] for x in _reviews(d, t)]
    nicks = [d.pm()["nick"], *((d.agent(x["agent"]) or {}).get("nick", x["agent"]) for x in _reviews(d, t))]
    out = _checked([
        "A merge needs your OK", f"Task #{t['id']}: {_line(t['title'])}",
        f"Commit {head[:10]} into {_line(t['base_branch'], 100)} of {_line(t['repo'])}",
        blocked, *_damage(d, t, head),
        f"ALSO MERGES the unmerged work of {', '.join(f'#{i}' for i in brings)}" if brings else "",
        f"HOLDS the discarded work of {', '.join(f'#{i}' for i in gone)}" if gone else "",
        f"Sidus's own test run: {check.get('state', 'not run').replace('_', ' ')}{' (older commit)' if old else ''}",
        f"{len(files)} files: {_line(', '.join(files[:FILES_SHOWN]), 800)}{more}",
        f"Note: {_line(t['merge_note'], 700)}"],
        [head, base, t["base_branch"], t["repo"], t["title"], t["merge_note"], t["damage"], reviews, files, brings, gone, blocked],
        [] if blocked else [("Merge…", "merge")], also=[nicks, check.get("state"), check.get("commit")])
    out.commit = head
    return out


def _question(r, message_id: int) -> Offer | None:
    d = r.d
    q = next(iter(d.q("SELECT * FROM thread_messages WHERE id=? AND recipient=? AND state='pending'",
                      (message_id, threads.OWNER))), None)
    options = json.loads(q["options"] or "[]") if q else []
    if not options:
        return None   # answered in words, in Sidus
    text = q["text"].removesuffix("\n" + "\n".join(f"{i}. {x}" for i, x in enumerate(options, 1)))
    nick = (d.agent(q["sender"]) or {}).get("nick", q["sender"])
    return _checked([f"{_line(nick, 60)} has a question", _line(text, 1500), *_numbered(options)],
                    [q["thread"], q["text"], options], _picks(options), also=[nick], options=_numbered(options))


def _numbered(options: list[str]) -> list[str]:
    return [f"{i}. {_line(x)}" for i, x in enumerate(options, 1)]


def _picks(labels: list[str]) -> list[tuple[str, str]]:
    return [(f"{i + 1}. {_line(x, 50)}", f"pick:{i}") for i, x in enumerate(labels)]


def _open_ask(ask_id: str) -> tuple[dict, list[tuple[str, list[str]]]] | None:
    """A Claude Code request and its [(question, labels)], if every question is one of a few choices."""
    try:
        a = asks.get(ask_id)
    except KeyError:
        return None
    out = []
    for q in a["input"].get("questions") or []:
        options = q.get("options")
        if q.get("multiSelect") or not isinstance(options, list) or not 1 <= len(options) <= threads.OPTIONS_MAX:
            return None
        labels = [o.get("label") if isinstance(o, dict) else None for o in options]
        if not all(isinstance(x, str) and x.strip() for x in labels) or len(set(labels)) != len(labels):
            return None
        out.append((q["question"], labels))
    return (a, out) if a["kind"] == "question" and out and len({q for q, _ in out}) == len(out) else None


def _ask(ask_id: str, answers: dict) -> Offer | None:
    found = _open_ask(ask_id)
    if not found:
        return None
    a, questions = found
    at = len(answers)
    if at >= len(questions):
        return None
    text, labels = questions[at]
    about = [_line(o.get("description"), 200) for o in a["input"]["questions"][at]["options"]]
    head = "Claude Code asks" + (f" (question {at + 1} of {len(questions)}; nothing is sent until the last)" if len(questions) > 1 else "")
    return _checked([head, f"In {_line(a.get('cwd'))}" if a.get("cwd") else "", _line(text, 1200),
                     *(f"{x}{f': {y}' if y else ''}" for x, y in zip(_numbered(labels), about)),
                     "To answer in your own words, reply to this message."], a["input"], _picks(labels), answers,
                    also=[a.get("cwd")], options=_numbered(labels))


def decide(r, item: str, action: str, state: str, answers: dict) -> tuple[str, Offer | None]:
    """Do it: (what was done, None), or ("", what to show next). Raises ValueError if the item isn't as it was shown.
    The locks keep a task tick, the web page and agents' tools from changing it in between."""
    from . import api
    with r.lock, r.d.lock:
        now = offer(r, item, answers)
        if not now or now.state != state or not now.buttons:
            raise ValueError(STALE)
        kind, _, ident = item.partition(":")
        offered = {x for _, x in now.buttons}
        if "merge" in offered:
            offered |= {"confirm", "cancel"}   # the second step
        if action not in offered:
            raise ValueError("Unknown button.")
        match kind, action.partition(":")[0]:
            case "merge", "merge":
                head = now.commit
                now.text = f"Merge commit {head[:10]}? Tap within 2 minutes.\n\n{now.text}"
                now.buttons, now.confirming = [(f"Yes, merge {head[:10]}", "confirm"), ("Cancel", "cancel")], True
                return "", now
            case "merge", "cancel":
                return "", now
            case "merge", "confirm":
                return r.merge(int(ident), telegram=now.commit)["merge_note"], None
            case "ok", "approve":
                api.approve(int(ident))
                return f"Approved task #{ident}.", None
            case "ok", "deny":
                api.cancel(int(ident))
                return f"Denied. Task #{ident} is cancelled.", None
            case "hire", "approve":
                return f"Approved. {api.hire(int(ident))['config']['nick']} is on the team, turned off.", None
            case "hire", "deny":
                hires.decline(r.d, int(ident))
                return "Declined.", None
            case ("question" | "ask"), "pick":
                return _pick(r, kind, ident, int(action[5:]), answers)
    raise ValueError("Unknown button.")


def _pick(r, kind: str, ident: str, i: int, answers: dict) -> tuple[str, Offer | None]:
    if kind == "question":
        q = r.d.q("SELECT * FROM thread_messages WHERE id=?", (int(ident),))[0]
        option = json.loads(q["options"])[i]
        threads.reply(r.d, q["thread"], option, q["id"])
        return f"Answered: {option}", None
    found = _open_ask(ident)
    if not found:
        raise ValueError(STALE)
    a, questions = found
    text, labels = questions[len(answers)]
    answers = {**answers, text: labels[i]}
    if len(answers) < len(questions):
        return "", _ask(ident, answers)
    asks.answer_question(a, answers)
    return "Answered: " + "; ".join(_line(x, 100) for x in answers.values()), None
