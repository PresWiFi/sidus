"""What the Team > Tools page shows: who can use which CLI, MCP tools, SSH key and operator access, and why.

Nothing here is a list of its own. It asks the code that decides at run time: access.grants, mcp.Server.tools,
the runner's SSH key rules and the adapters. Returns names, reasons and folder paths, never keys or tokens."""
from __future__ import annotations

import json

from . import access, adapters, authority, connections, manager_box, mcp, routing, runner, sandbox

# The kinds of task mcp.Server.tools() tells apart, as the task fields that make each one.
CONTEXTS = {"tasks": {}, "scheduled tasks": {"scheduled": "x"}, "reviews": {"review_of": -1},
            "questions from teammates": {"thread": 1}, "webhook runs": {"scheduled": "x", "hook": 1}}
PREFIX = "mcp__sidus__"


class _Ask:
    """Stands in for the database, so Server.tools() answers for an agent and a kind of task that needn't exist."""

    def __init__(self, d, agent: dict, task: dict):
        self._d, self._agent, self._task = d, agent, task

    def agent(self, agent_id):
        return self._agent

    def task(self, task_id):
        return self._task if task_id == 1 else None

    def get_meta(self, key):
        return self._d.get_meta(key) if key == "automation" else None   # says whether there are memory tools


def _task(agent: dict, more: dict) -> dict:
    return {"agent": agent["id"], "kind": "read", "operator": int(bool(agent["operator"])), "thread": None,
            "scheduled": None, "review_of": None, "retry_of": None, **more}


def _mcp(d, agent: dict) -> dict[str, dict]:
    """{tool: {when: [...], denied: bool}} for one agent."""
    contexts = {"operator tasks": {}} if agent["operator"] else CONTEXTS
    if agent["release"]:
        contexts = {"tasks": {}}
    if agent["is_pm"]:
        contexts = {"scheduled tasks": CONTEXTS["scheduled tasks"]}   # the only tasks it gets
    found: dict[str, dict] = {}
    if agent["is_pm"]:
        grants = access.grants(agent, None)   # the chat lists a denied tool but refuses the call
        for t in mcp.Server("manager", d, manager="pm", pm_chat=True).tools():
            ok = grants.get(mcp.MEMORY_KEYS.get(t["name"], t["name"]), True)
            found[t["name"]] = {"when": ["its chat"] if ok else [], "denied": not ok}
    for label, more in contexts.items():
        task = _task(agent, more)
        have = {t["name"] for t in mcp.Server("worker", _Ask(d, agent, task), 1).tools()}
        could = {t["name"] for t in mcp.Server("worker", _Ask(d, {**agent, "denied": []}, task), 1).tools()}
        for name in sorted(could | have):
            entry = found.setdefault(name, {"when": [], "denied": False})
            if name in have:
                entry["when"].append(label)
            else:
                entry["denied"] = True
    every = list(contexts)
    for entry in found.values():
        if len(every) > 1 and entry["when"] == every:
            entry["when"] = ["every task"]
    return found


def _cli(agent: dict, pm_boxed: bool, limited: bool = False) -> dict:
    a = adapters.get(agent["adapter"])
    cli = adapters.for_cli(a.cli)
    why = [f"The project manager's chat runs on {a.label}." if agent["is_pm"] else f"Its platform is {a.label}."]
    if a.stub:
        why.append("That platform isn't available yet.")
    boxed = sandbox.enabled()
    if agent["is_pm"]:
        boxed = pm_boxed
        why.append("The chat runs in the project manager's sandbox." if boxed else
                   "The chat isn't sandboxed: it can open what the Sidus user can." if a.id == "claude" else
                   "The chat isn't sandboxed. It can read files, and asks for anything else in its terminal." if a.id == "codex" else
                   "The chat isn't sandboxed. It reads files in the workspace and asks you for the rest in the chat; shell commands are refused." if not limited else
                   "The chat isn't sandboxed. It can read files in the workspace and use Sidus's tools, nothing else.")
        if limited:
            why.append("It only proposes: you start every task and merge.")
    elif not agent["operator"]:
        why.append("Runs in the worker sandbox." if boxed else
                   "The sandbox is off (SIDUS_SANDBOX): it can open what Sidus can.")
        if boxed and agent["folders"]:
            why.append(f"Can read: {', '.join(agent['folders'])}.")
        if access.grants(agent, {"kind": "code"})["code"]:
            why.append("Can change project code on code tasks.")
        else:
            why.append("The owner denied code changes.")
    return {"name": cli.label if cli else a.label, "command": a.cli, "why": " ".join(why)}


def _ssh(agent: dict, pm_boxed: bool, limited: bool = False) -> dict:
    def no(why: str, denied: bool = False) -> dict:
        return {"access": "none", "why": why, "denied": denied}

    if agent["is_pm"]:
        if not pm_boxed and adapters.get(agent["adapter"]).pm_proposes:   # OpenCode, which gets no shell there
            return no("The chat has no commands and can't leave the workspace, so it can't use SSH.")
        if not pm_boxed:
            return {"access": "unrestricted", "denied": False,
                    "why": "The chat isn't sandboxed, so it can use any SSH key the Sidus user has."}
        try:
            key = runner.restricted_key()
        except ValueError as e:
            return no(str(e))
        return ({"access": "restricted key", "why": f"Its sandbox gets the restricted homelab key in {key}.", "denied": False}
                if key else no("There is no restricted homelab key folder with a config."))
    if agent["operator"]:
        return {"access": "unrestricted", "denied": False,
                "why": "An operator runs as root on this machine, so it can use any SSH key here. Its SSH folders are "
                       "covered against mistakes only."}
    if not sandbox.enabled():   # before the denial: without a sandbox it doesn't hide any key
        return {"access": "unrestricted", "denied": False,
                "why": "The sandbox is off, so it can use any SSH key Sidus can. Homelab tasks don't start."}
    if "homelab" in agent["denied"]:
        return no("The owner denied homelab access.", True)
    if not access.grants(agent, {"homelab": 1})["homelab"]:
        return no("Homelab access is off for this agent.")
    full = routing.full_homelab(agent["id"])
    try:
        key = runner.homelab_key({"attempts": []}, agent)
    except ValueError as e:
        return no(str(e))
    return {"access": "full key" if full else "restricted key", "denied": False,
            "why": f"Homelab access is on{' and it is the homelab worker' if full else ''}: its homelab tasks, and only "
                   f"those, get the key in {key}."}


def _own(d, agent: dict, ssh: dict) -> dict:
    """The agent's own connections, next to its homelab access."""
    if not (rows := connections.summary(d, agent["id"])) or connections.cannot_have(agent):
        return ssh
    names = ", ".join(f"{c['name']} ({c['account'] + ' at ' if c['account'] else ''}{c['host']})" for c in rows)
    return {**ssh, "access": "own connections" if ssh["access"] == "none" else f"{ssh['access']}, own connections",
            "denied": False, "why": f"{ssh['why']} Its own connections, in its other tasks: {names}."}


def _operator(agent: dict) -> dict:
    if not agent["operator"]:
        return {"access": False, "why": "Not an operator." if not agent["is_pm"] else "The project manager can't be one."}
    why = "The operator flag is on: its tasks run as root on this machine, outside the sandbox."
    if not sandbox.enabled():
        why += " It won't start while the sandbox is off."
    return {"access": True, "why": why + " Owner denials don't apply to operators."}


def last_used(d) -> tuple[dict, dict]:
    """({tool: {ts, agent}}, {agent: {tool: ts}}) from the tool-call log. A call counts for who had the task then."""
    tasks = {t["id"]: t for t in d.q("SELECT id, agent, attempts FROM tasks WHERE id IN (SELECT task FROM tool_calls)")}
    overall: dict = {}
    by_agent: dict = {}

    def add(agent: str, tool: str, ts: float) -> None:
        name = tool.removeprefix(PREFIX)
        mine = by_agent.setdefault(agent, {})
        mine[name] = max(ts, mine.get(name, 0))
        if ts > overall.get(name, {}).get("ts", 0):
            overall[name] = {"ts": ts, "agent": agent}

    moved = []
    for i, t in tasks.items():
        t["attempts"] = json.loads(t["attempts"] or "[]")
        if t["attempts"]:
            moved.append(i)
    for r in d.q("SELECT task, tool, MAX(ts) ts FROM tool_calls WHERE tool != 'Sidus warning' GROUP BY task, tool"):
        if r["task"] in tasks and r["task"] not in moved:
            add(tasks[r["task"]]["agent"], r["tool"], r["ts"])
    for i in moved:
        t = tasks[i]
        for r in d.q("SELECT tool, ts FROM tool_calls WHERE task=? AND tool != 'Sidus warning'", (i,)):
            who = next((x["agent"] for x in t["attempts"] if x.get("ended") and r["ts"] <= x["ended"]), t["agent"])
            add(who, r["tool"], r["ts"])
    return overall, by_agent


def overview(d) -> dict:
    pm_boxed = manager_box.wanted(d)
    overall, by_agent = last_used(d)
    agents, tools = [], {}
    for a in d.agents():
        mine = by_agent.get(a["id"], {})
        have = _mcp(d, a)
        for name, entry in have.items():
            tool = tools.setdefault(name, {"name": name, "mcp": True, "agents": []})
            if entry["when"]:
                tool["agents"].append(a["nick"])
        agents.append({**{k: a[k] for k in ("id", "nick", "role", "color", "is_pm", "enabled")},
                       "cli": _cli(a, pm_boxed, authority.limited(d)), "ssh": _own(d, a, _ssh(a, pm_boxed, authority.limited(d))), "operator": _operator(a),
                       "mcp": [{"name": n, **e, "last": mine.get(n)} for n, e in have.items()]})
    for name in overall:
        tools.setdefault(name, {"name": name, "mcp": False, "agents": []})
    nicks = {a["id"]: a["nick"] for a in agents}
    for name, tool in tools.items():
        last = overall.get(name)
        tool["last"] = {"ts": last["ts"], "agent": nicks.get(last["agent"], last["agent"])} if last else None
    return {"agents": agents, "tools": sorted(tools.values(), key=lambda t: (not t["mcp"], t["name"].lower()))}
