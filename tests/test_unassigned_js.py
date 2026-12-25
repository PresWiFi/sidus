"""Owners chosen in the Unassigned list survive a redraw (agents.js, run with node)."""
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "sidus" / "static" / "agents.js"
HARNESS = """
const on = {};
global.window = { sidus: { registerRoute: () => {}, fmt: { ago: String }, esc: String, api: async () => ({}),
  loadOverview: () => {}, toast: () => {} } };
require(process.argv[1]);
const sj = window.sidus.scheduled;
sj.bind({ addEventListener: (type, fn) => (on[type] ||= []).push(fn) }, async () => {});
const job = (name) => ({ name, title: name, owner: "", suggested: "a", group: "", state: "new", mode: "script" });
const team = ["a", "b"].map((id) => ({ id, nick: id, role: "r" }));
const data = { agents: [job("one"), job("two")], needs: [] };
const chosen = () => [...sj.unassigned(data, team).matchAll(/value="(\\w)" selected/g)].map((m) => m[1]).join("");
const rowOf = (name) => ({ dataset: { agent: name }, querySelector: () => ({ value: "a" }) });
(async () => {
  const out = [chosen()];
  on.change[0]({ target: { value: "b", closest: () => rowOf("two") } });
  out.push(chosen());
  const button = { dataset: { aa: "confirm" }, blur: () => {},
    closest: (s) => (s === "[data-agent]" || s === ".sj-confirm" ? rowOf("one") : null) };
  await on.click[0]({ target: { closest: (s) => (s === "button[data-aa]" ? button : null) } });
  out.push(chosen());
  console.log(out.join(" "));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_chosen_owners_survive_a_redraw():
    out = subprocess.run(["node", "-e", HARNESS, str(JS)], capture_output=True, text=True, check=True, timeout=30).stdout
    assert out.split() == ["aa", "ab", "ab"]
