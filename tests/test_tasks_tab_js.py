"""A project's Tasks tab: the project of new backlog items, and Tool calls while a task runs (headless Chromium)."""
import html
import json
import re
import subprocess

import pytest

from test_inbox_focus_js import CHROME, STATIC

PAGE = """<!doctype html><div id="main"><div class="work"><div id="tm"></div></div></div><pre id="out"></pre>
<script src="%(ui)s"></script>
<script>
const state = { projects: [], sessions: [] };
const posted = [];
let tools = 1;
const task = { id: 1, title: "t", agent: "a", status: "running", started: 1, created: 1, after: [], attempts: [], tests: [],
  files: [], criteria: [], brief: "b", cwd: "/", kind: "read", project: 7 };
window.sidus = {
  state, ui: window.sidusUI, esc: (s) => String(s), fmt: { ago: () => "" }, toast() {}, topbar: () => "", setMain() {},
  registerRoute() {}, renderSideNav() {},
  projectOptions: (sel) => [["", "No project"], ...state.projects.map((p) => [p.id, p.name])]
    .map(([v, n]) => `<option value="${v}"${v === sel ? " selected" : ""}>${n}</option>`).join(""),
  api: async (path, opts) => {
    if (opts?.method === "POST") { posted.push(opts.body.project_id); return {}; }
    if (path.endsWith("/calls")) return { total: tools, calls: Array.from({ length: tools }, (_, i) => ({ tool: `tool${i}` })) };
    if (path.startsWith("/api/pm/tasks")) return { tasks: [{ ...task }], paused: false, max_running: 2 };
    if (path.endsWith("/agents")) return { agents: [] };
    if (path.endsWith("/backlog")) return { backlog: [] };
    if (path.endsWith("/hires")) return { hires: [], options: {} };
    return { request: null };
  },
};
let poll;
window.setInterval = (fn, ms) => { if (ms === 5000) poll = fn; return 1; };
</script>
<script src="%(team)s"></script>
<script>
const tick = () => new Promise((r) => setTimeout(r, 30));
const $ = (s) => document.querySelector(s);
const add = async () => { $("#tm-backlog input").value = "x"; $("#tm-backlog button").click(); await tick(); await tick(); return posted.at(-1); };
(async () => {
  const got = {};
  const view = window.sidus.tasksView(undefined, { project: 7 });
  await tick();
  got.beforeProjects = await add();
  state.projects = [{ id: 7, name: "seven" }, { id: 8, name: "eight" }];
  view.onSessions();
  got.shown = $("#tm-backlog select").value;
  got.after = await add();
  const pick = $("#tm-backlog select");
  pick.value = ""; pick.dispatchEvent(new Event("change", { bubbles: true })); pick.blur();
  poll(); await tick();
  got.pickedNone = await add();
  $("[data-open]").click();
  $("[data-calls]").open = true;
  await tick();
  const calls = () => (document.querySelector(".tm-calls").textContent.match(/tool\\d/g) || []).length;
  got.calls = [calls()];
  for (tools of [2, 3]) { document.activeElement.blur(); poll(); await tick(); got.calls.push(calls()); }
  document.querySelector("#out").textContent = JSON.stringify(got);
})();
</script>"""


@pytest.mark.skipif(not CHROME, reason="needs headless Chromium")
def test_backlog_project_and_tool_calls(tmp_path):
    page = tmp_path / "tasks.html"
    page.write_text(PAGE % {"ui": (STATIC / "ui.js").as_uri(), "team": (STATIC / "team.js").as_uri()})
    out = subprocess.run([str(CHROME), "--headless", "--no-sandbox", "--disable-gpu", "--allow-file-access-from-files",
                          "--virtual-time-budget=20000", "--dump-dom", page.as_uri()],
                         capture_output=True, text=True, check=True, timeout=60).stdout
    got = json.loads(html.unescape(re.search(r'<pre id="out">(.*?)</pre>', out, re.S).group(1)) or "null")
    assert got == {"beforeProjects": 7, "shown": "7", "after": 7, "pickedNone": None, "calls": [1, 2, 3]}
