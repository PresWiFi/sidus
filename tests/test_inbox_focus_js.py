"""A row or panel action must not leave keyboard focus on <body> (real DOM, headless Chromium)."""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "sidus" / "static"
CHROME = next(iter(sorted(Path.home().glob(".cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"))), None) \
    or shutil.which("chromium") or shutil.which("chromium-browser")

PAGE = """<!doctype html><div id="main"></div><pre id="out"></pre>
<script src="%(ui)s"></script>
<script>
let items = [], fail = false, refresh = false, keep = false;
let slowLoad = false, slowPost = false, sent = 0;
const loads = [], posts = [];
const held = (queue) => new Promise((r) => queue.push(r));
const tick = () => new Promise((r) => setTimeout(r, 20));
const state = { attention: null, sessions: [] };
let view;
window.sidusNavigation = { waiting: (a) => a };
window.sidus = {
  state, ui: window.sidusUI, esc: (s) => String(s), fmt: { ago: () => "" }, toast() {}, topbar: () => "",
  setMain: (h) => { document.querySelector("#main").innerHTML = h; }, phoneNeeds: () => 0,
  taskBits: { damageHtml: () => "", hasBranch: () => false },
  loadAttention: async () => { await tick(); if (slowLoad) await held(loads); state.attention = items.slice(); view?.onAttention(); },
  api: async (path, opts) => {
    await tick();
    if (document.activeElement.disabled) document.activeElement.blur();   // what a real frame does; dump-dom may not render one
    if (opts?.method !== "POST") return path.endsWith("/agents") ? { agents: [] } : { status: "needs_ok", criteria: [], tests: [], files: [] };
    sent++;
    if (slowPost) await held(posts);
    if (refresh) view.onAttention();   // the 15 s reload landing while the action is in flight
    if (fail) throw new Error("no");
    if (!keep) items = items.filter((i) => !path.includes(`/tasks/${i.id}/`));
    return {};
  },
};
</script>
<script src="%(inbox)s"></script>
<script>
const where = () => {
  const a = document.activeElement, row = a.closest(".ib-row");
  return [row?.dataset.key.split(":")[1] || a.tagName, a.dataset.do || (a.dataset.rowAct !== undefined ? "act" : a.classList[0] || "")].join(" ");
};
const press = async (sel) => { const b = document.querySelector(sel); b.focus(); b.click(); for (let n = 0; n < 8; n++) await tick(); return where(); };
const btn = (id) => `[data-key="task_approval:${id}"] [data-row-act]`;
const rowAct = (id) => press(btn(id));
const off = (id) => document.querySelector(btn(id)).disabled;
(async () => {
  const got = {};
  items = [1, 2, 3, 4].map((id) => ({ kind: "task_approval", id, title: `t${id}` }));
  view = window.sidus.inboxView();
  for (let n = 0; n < 4; n++) await tick();
  fail = true; got.rowFail = await rowAct(2);
  refresh = true; got.refreshFail = await rowAct(2);
  got.refreshFailOff = off(2);
  fail = false; keep = true;
  await rowAct(2); got.refreshKeptOff = off(2);
  refresh = false;
  await rowAct(2); got.keptOff = off(2);
  keep = false; got.next = await rowAct(2);
  got.previous = await rowAct(4);
  await press(`[data-key="task_approval:3"] .ib-details`);
  fail = true; got.panelFail = await press('#inbox-panel [data-do="approve"]');
  fail = false; got.panelNext = await press('#inbox-panel [data-do="approve"]');
  got.empty = await rowAct(1);
  // A slow reload after the first request, then a second request: the first run must not free the second's claim.
  const settle = async () => { for (let n = 0; n < 8; n++) await tick(); };
  const free = async (queue) => { queue.shift()(); await settle(); };
  const panelBtn = '#inbox-panel [data-do="approve"]';
  const twice = async (id, inPanel, failing) => {
    items = [{ kind: "task_approval", id, title: `t${id}` }];
    fail = failing; keep = true; slowPost = false; slowLoad = true; sent = 0; state.attention = items.slice();
    view.onAttention();
    const go = async () => {
      if (inPanel) await press(`[data-key="task_approval:${id}"] .ib-details`);
      await press(inPanel ? panelBtn : btn(id));
    };
    await go();                                  // first request is over, its reload is not
    items = [{ ...items[0], note: "changed" }]; state.attention = items.slice();
    view.onAttention();                          // a refresh redraws the changed row enabled
    slowPost = true; await go();                 // second request in flight
    await free(loads);                           // the first run finishes
    const stillOff = off(id);
    await press(btn(id));
    await press(`[data-key="task_approval:${id}"] .ib-details`); await press(panelBtn);
    const during = sent;
    view = window.sidus.inboxView(); await settle();   // leaving the page and coming back
    await press(btn(id));
    const revisit = sent;
    slowLoad = false; await free(posts);
    while (loads.length) await free(loads);
    return [during, revisit, stillOff, off(id)];
  };
  got.rowRetry = await twice(11, false, true);
  got.panelRetry = await twice(12, true, true);
  got.rowAgain = await twice(13, false, false);
  got.panelAgain = await twice(14, true, false);
  document.querySelector("#out").textContent = JSON.stringify(got);
})();
</script>"""


@pytest.mark.skipif(not CHROME, reason="needs headless Chromium")
def test_focus_after_row_and_panel_actions(tmp_path):
    page = tmp_path / "inbox.html"
    page.write_text(PAGE % {"ui": (STATIC / "ui.js").as_uri(), "inbox": (STATIC / "inbox.js").as_uri()})
    out = subprocess.run([str(CHROME), "--headless", "--no-sandbox", "--disable-gpu", "--allow-file-access-from-files",
                          "--virtual-time-budget=20000", "--dump-dom", page.as_uri()],
                         capture_output=True, text=True, check=True, timeout=60).stdout
    got = json.loads(html.unescape(re.search(r'<pre id="out">(.*?)</pre>', out, re.S).group(1)))
    assert got == {"rowFail": "2 act", "refreshFail": "2 act", "refreshFailOff": False, "refreshKeptOff": False, "keptOff": False,
                   "next": "3 ib-main", "previous": "3 ib-main", "panelFail": "BUTTON approve",
                   "panelNext": "1 ib-main", "empty": "H1 ",
                   **{k: [2, 2, True, False] for k in ("rowRetry", "panelRetry", "rowAgain", "panelAgain")}}
