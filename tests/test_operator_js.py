"""What the Team and Tasks pages say about an operator (team.js, run with node)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "sidus" / "static" / "team.js"
HARNESS = """
const routes = [], pages = [];
// Stands in for every element: any property is another one, and what is written to innerHTML is kept.
const node = () => new Proxy(function () {}, {
  get: (t, k) => (k === Symbol.toPrimitive ? () => "" : k === "then" ? undefined : k === "value" ? "" : k === "open" ? false : node()),
  set: (t, k, v) => { if (k === "innerHTML") pages.push(v); return true; },
  apply: () => node() });
const DATA = JSON.parse(process.argv[2]);
global.document = { getElementById: () => node(), querySelector: () => null, addEventListener() {}, hidden: false };
global.setInterval = () => 0;
global.confirm = () => true;
const blank = () => "";
global.window = { addEventListener() {}, sidus: { state: {}, toast: (m) => { throw new Error(m); }, topbar: blank, setMain() {}, renderSideNav() {},
  esc: (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;"),
  registerRoute: (re, fn) => routes.push([re, fn]), api: async (p) => DATA[p.split("?")[0]] ?? {},
  scheduled: { keepOpen: (f) => f(), jobList: blank, allNeeds: blank, unassigned: blank, extras: blank, bind() {} } } };
window.sidus.ui = (require(process.argv[1].replace("team.js", "ui.js")), window.sidusUI);
window.sidus.projectOptions = blank;
require(process.argv[1]);
const [re, fn] = routes.find(([re]) => re.test(process.argv[3]));
fn(process.argv[3].match(re));
setTimeout(() => { console.log(pages.join("\\n")); process.exit(0); }, 50);
"""


def page(client, route, **more):
    data = {p: client.get(p).json() for p in ("/api/pm/agents", "/api/pm/automation")}
    data |= {f"/api/pm/agents/{i}/soul": {"text": "", "path": "", "custom": False} for i in ("operator", "engineer")}
    data |= {(p := f"/api/pm/agents/{i}/connections"): client.get(p).json() for i in ("operator", "engineer")}
    data |= {"/api/agents": {}, "/api/pm/backlog": {"backlog": []}, "/api/pm/hires": {"hires": [], "options": {}},
             "/api/pm/deploy-request": {"request": None}, "/api/pm/tasks": {"tasks": []}} | more
    return subprocess.run(["node", "-e", HARNESS, str(JS), json.dumps(data), route], capture_output=True, text=True,
                          check=True, timeout=30).stdout


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_pages_say_what_an_operator_is(client, tmp_path, monkeypatch):
    from sidus.pm import api as pmapi, db as pmdb
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(pmapi, "_db", d)
    from sidus.pm import sandbox
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    risk = "It runs as root on this machine, outside the sandbox, without permission prompts. A bad instruction can damage or delete things"
    html = page(client, "#/team/operator")
    where = html.index(risk)
    assert where < html.index('name="enabled"') < where + 700 and "data-operator>" in html    # right above "Turned on"
    assert "data-operator hidden>" in page(client, "#/team/engineer")
    card = "Runs as root on this machine, asks first"
    assert "Antares" in page(client, "#/team") and card not in page(client, "#/team")
    d.update_agent("operator", {"enabled": True}, owner=True)
    assert card in page(client, "#/team")
    d.update_agent("operator", {"auto": "auto"})
    assert "Runs as root on this machine without asking" in page(client, "#/team")
    d.update_agent("operator", {"auto": "ask"})
    monkeypatch.setattr(sandbox, "enabled", lambda: False)
    assert "the sandbox is off" in page(client, "#/team") and card not in page(client, "#/team")
    assert "so an operator won't start" in page(client, "#/team/operator")
    t = d.create_task("Install jq", "apt install jq", "operator", "/usr", operator=True)
    d.set_task(t["id"], status="done", started=1, finished=60, result="Installed.")
    html = page(client, f"#/tasks/{t['id']}", **{"/api/pm/tasks": client.get("/api/pm/tasks").json()})
    for text in ("operator, as root", "apt install jq", "Installed.", "Tool calls"):
        assert text in html


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_old_deploy_request_without_requester_still_renders(client):
    request = {"live_version": "1.0", "version": "1.1", "created": 1, "commit": "abcdef123456",
               "branch": "main", "note": "Ready.", "commits": [], "commits_total": 0, "files": [], "files_total": 0}
    html = page(client, "#/tasks", **{"/api/pm/deploy-request": {"request": request}})
    assert "Asked by The project manager" in html and "Ready." in html
