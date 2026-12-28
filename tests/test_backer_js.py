"""The setup step and Team card that pick what backs the project manager (backer.js, run with node)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sidus.pm import adapters

STATIC = Path(__file__).resolve().parents[1] / "sidus" / "static"
HARNESS = """
global.window = { sidus: { api: async () => ({}), esc: (s) => String(s ?? ""), toast: () => {}, ui: {} } };
require(process.argv[1]);
const { options, details } = window.sidus.backer;
const d = JSON.parse(process.argv[2]), srv = [{ id: "s1", name: "Box", url: "http://box:11434" }];
console.log(JSON.stringify({ list: options(d, "codex"), codex: details(d, "codex", []), local: details(d, "local", srv),
  bare: details(d, "local", []), same: details({ ...d, same_authority: true }, "local", srv),
  other: details({ ...d, same_authority: true }, "openrouter", []), gemini: details(d, "gemini", []) }));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_each_platform_shows_what_it_needs():
    d = {"options": [{**a.info(), "needs_box": a.pm_needs_box} for a in adapters.adapters().values()],
         "current": {"adapter": "local", "model": "m1", "server": "s1"}}
    out = json.loads(subprocess.run(["node", "-e", HARNESS, str(STATIC / "backer.js"), json.dumps(d)], capture_output=True, text=True,
                                    check=True, timeout=30).stdout)
    assert [i for i in ("claude", "codex", "gemini", "local", "openrouter") if f'value="{i}"' not in out["list"]] == []
    assert out["list"].count(" checked") == 1 and out["list"].count("Not tested") == len(d["options"]) - 1   # all but Claude
    assert "Model server" not in out["codex"] and "optional" in out["codex"] and 'value="m1"' not in out["codex"]
    assert 'value="s1" selected' in out["local"] and 'value="m1"' in out["local"] and "Add a model server" in out["bare"]
    assert "turns on" in out["gemini"]
    # The authority is picked right there, with its warning; another platform starts without it
    box = '<input type="checkbox" name="same"'
    assert f"{box}>" in out["local"] and f"{box} checked>" in out["same"] and f"{box}>" in out["other"]
    assert "without asking you" in out["local"] and box not in out["codex"] + out["gemini"]


CLICKS = """
const sent = []; let agree = false;
const el = (o) => ({ classList: { toggle() {} }, contains: () => false, ...o });
const same = el({ name: "same", checked: false }), model = el({ name: "model", value: "m1" }), server = el({ name: "server", value: "s1" });
let change;
const form = el({ reportValidity: () => true, addEventListener(t, f) { if (t === "change") change = f; }, querySelectorAll: () => [],
  querySelector: (q) => ({ '[name="same"]': same, '[name="model"]': model, '[name="server"]': server })[q] || el({}) });
const root = { querySelector: (q) => (q === "form" ? form : { value: "local" }), set innerHTML(v) {} };
const d = JSON.parse(process.argv[2]);
global.window = { sidus: { api: async (u, o) => { if (o) sent.push(o.body); return u.includes("ollama") ? { servers: [] } : d; },
  esc: String, toast() {}, ui: { confirm: async () => agree } } };
require(process.argv[1]);
(async () => {
  const card = await window.sidus.backer.mount(root, { team: true });
  same.checked = true; await change({ target: same }); await card.save();                       // asked, and said no
  agree = true; same.checked = true; await change({ target: same }); await card.save();         // said yes
  await change({ target: model }); await card.save();                                           // another model
  console.log(JSON.stringify(sent.map((x) => x.same_authority)));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_authority_needs_a_yes_and_ends_with_the_model():
    d = {"options": [a.info() for a in adapters.adapters().values()], "current": {"adapter": "local", "model": "m1", "server": "s1"}}
    r = subprocess.run(["node", "-e", CLICKS, str(STATIC / "backer.js"), json.dumps(d)], capture_output=True, text=True, timeout=30)
    assert json.loads(r.stdout) == [False, True, False], r.stderr


def test_the_setup_steps_lead_through_it():
    app = (STATIC / "app.js").read_text()
    assert '"#/welcome/manager"' in app and "backer.js" in (STATIC / "index.html").read_text()
