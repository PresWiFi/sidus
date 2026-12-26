"""Destination aliases retain their canonical pages, including old links with query/detail suffixes."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "sidus" / "static" / "navigation.js"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_destination_aliases_and_legacy_hash_groups():
    harness = r'''
global.window = {};
require(process.argv[1]);
const n = window.sidusNavigation;
const checks = [
  ["#/chats", "#/pm", "Chats"], ["#/work", "#/projects", "Work"],
  ["#/board", "#/projects", "Work"],
  ["#/team-home", "#/team", "Team"], ["#/insights-home", "#/dashboard", "Insights"],
  ["#/tasks/42", null, "Work"], ["#/dashboard?demo", null, "Insights"],
  ["#/t/pm", null, "Chats"], ["#/job/reporter?run=3", null, "Team"],
  ["#/phone", null, "Settings"], ["#/conversations/7", null, "Team"], ["#/settings", null, "Settings"], ["#/", null, "Inbox"]
];
for (const [hash, redirect, group] of checks) {
  if (n.redirect(hash) !== redirect || n.destination(hash) !== group) process.exit(1);
}
'''
    subprocess.run(["node", "-e", harness, str(JS)], check=True, timeout=10)


STATIC = JS.parent
OLD = """#/ #/pm #/pm/history #/pm/chat/0123abcd-ef #/new #/s/abc-1 #/t/pm #/view?path=%2Fa.md #/settings #/phone #/welcome
#/rollback #/scheduled #/dashboard #/dashboard?demo #/tasks #/tasks/42 #/board #/projects #/context #/memory
#/activity #/costs #/insights #/conversations #/conversations/7 #/team #/team/bob #/job/reporter #/job/reporter?run=3
#/agents #/agents/gtm #/agents/gtm?run=3""".split()


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_every_old_address_and_python_link_has_a_route():
    """The router sends anything it doesn't know to the Inbox, so each address needs a route of its own."""
    js = "".join(p.read_text() for p in STATIC.glob("*.js"))
    routes = re.findall(r"registerRoute\(/(.+?)/,", js)
    app = (STATIC / "app.js").read_text()
    router = app[app.index("function route()"):app.index('window.addEventListener("hashchange"')]
    routes += re.findall(r"h\.match\(/(.+?)/\)", router) + re.findall(r"/(\^\S+?)/\.test\(h\)\) state", router)
    exact = re.findall(r'h === "(#[^"]*)"', router) + re.findall(r'h\.startsWith\("(#[^"]*)"\)', router)

    python = "".join(p.read_text() for p in STATIC.parent.rglob("*.py"))
    links = re.findall(r"""(?:\}/|/|f?")(#/[\w/{}\[\]'?=]*)""", python)
    links = {re.sub(r"\{[^}]*\}?", "1", x) for x in links}
    assert "#/tasks/1" in links and "#/rollback" in links

    script = """const [routes, exact, hashes] = JSON.parse(process.argv[1]);
console.log(JSON.stringify(hashes.filter((h) => !routes.some((r) => new RegExp(r).test(h))
  && !exact.some((e) => e === h || (e.endsWith("?") && h.startsWith(e))))));"""
    hashes = sorted((set(OLD) | links) - {"#/board"})   # redirects to #/projects, checked above
    args = json.dumps([routes, exact, hashes])
    out = subprocess.run(["node", "-e", script, args], capture_output=True, text=True, check=True, timeout=10).stdout
    assert json.loads(out) == []


def test_inbox_lists_failed_tasks_until_retried(client, monkeypatch):
    from sidus import integrations
    rows = [{"id": i, "title": "t", "status": "failed", "retry_of": r, "scheduled": None, "thread": None,
             "started": 1, "finished": 2} for i, r in ((1, None), (2, 1))]

    class Db:
        def tasks(self, *_):
            return rows

        def get_meta(self, _):
            return None

    monkeypatch.setattr(integrations, "attention_view", lambda owner=False: [])
    monkeypatch.setattr(integrations, "_describe", lambda *_: None)
    monkeypatch.setattr(integrations.pm_api, "db", Db)
    items = client.get("/api/integrations/attention").json()["items"]
    assert [(i["kind"], i["id"]) for i in items] == [("task_failed", 2)]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_phone_notes_already_in_the_inbox_are_not_counted_again():
    harness = r'''
global.window = {};
require(process.argv[1]);
const note = (id, target, state = "open") => ({ id, state, target });
const notes = [
  note(1, { kind: "tmux", name: "a" }), note(2, { kind: "agent", event: 7 }), note(3, { kind: "tmux", name: "idle" }),
  note(4, { kind: "agent", event: 8 }), note(5, { kind: "tmux", name: "a" }, "answered"),
];
const attention = [{ kind: "session", id: null, tmux: "a" }, { kind: "job", id: 7 }, { kind: "task_blocked", id: 8 }];
const got = window.sidusNavigation.phoneOnly(notes, attention).map((n) => n.id);
if (got.join() !== "3,4") process.exit(1);
'''
    subprocess.run(["node", "-e", harness, str(JS)], check=True, timeout=10)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_running_work_is_not_counted_as_waiting():
    harness = """global.window = {}; require(process.argv[1]);
const n = window.sidusNavigation.waiting([{kind: "working"}, {kind: "merge"}]);
if (n.length !== 1 || n[0].kind !== "merge") process.exit(1);"""
    subprocess.run(["node", "-e", harness, str(JS)], check=True, timeout=10)
