"""Old #/agents addresses go to the owner's Team page (agents.js, run with node)."""
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "sidus" / "static" / "agents.js"
HARNESS = """
const routes = [], went = [];
global.window = { sidus: { registerRoute: (p, v) => routes.push([p, v]), fmt: {}, esc: String,
  api: async () => ({ agents: [{ name: "gtm", owner: "principal-engineer" }, { name: "loose", owner: "" }] }) } };
global.location = { replace: (h) => went.push(h) };
require(process.argv[1]);
(async () => {
  for (const h of ["#/agents", "#/agents/gtm", "#/agents/gtm?run=3", "#/agents/loose"]) {
    const [p, view] = routes.find(([p]) => p.test(h));
    view(h.match(p));
    await new Promise((r) => setTimeout(r, 10));
  }
  console.log(went.join(" "));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_old_agents_addresses_redirect():
    out = subprocess.run(["node", "-e", HARNESS, str(JS)], capture_output=True, text=True, check=True, timeout=30).stdout
    assert out.split() == ["#/team", "#/team/principal-engineer", "#/team/principal-engineer", "#/team"]
