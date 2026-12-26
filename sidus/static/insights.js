/* #/insights: how the team's work went. Reads /api/pm/metrics, proposals and forecast. */
(() => {
  const { api, esc, fmt, topbar, setMain } = window.sidus;
  const WHY = { finish: "Reported failed", time: "Ran out of time", tokens: "Token budget used up", no_start: "Didn't start",
    platform: "Platform error", dependency: "A task it needed failed", tab_closed: "Tab closed", exited: "Session exited",
    no_report: "No report", unrecorded: "Reason not recorded" };
  const failures = (f) => Object.entries(f).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${esc(WHY[k] || k)}: ${n}`).join("<br>") || "–";
  // The server leaves pct out under 10 pieces.
  const rate = (r) => `${r.n}/${r.N}${r.pct == null ? "" : ` <span class="muted">(${fmt.pct(r.pct)})</span>`}`;
  const each = (x, show) => `${x.per_piece == null ? "–" : show(x.per_piece)} <span class="muted">(${x.n}/${x.N} read)</span>`;
  const tokens = (x) => each(x, (n) => fmt.tokens(n));
  const minutes = (x) => each(x, (n) => `${n} min`);
  const waited = (w) => `${w.n}/${w.N} <span class="muted">(${w.minutes} min total)</span>`;
  const estimated = (g) => (g.estimated ? `<span class="muted cv-sub">Estimated: ${g.estimated}/${g.first_pass.N}</span>` : "");
  const COLUMNS = [["First pass", (g) => rate(g.first_pass)], ["Rework", (g) => rate(g.rework)], ["Tokens per piece", (g) => tokens(g.tokens)],
    ["Minutes per piece", (g) => minutes(g.minutes)], ["Waited on you", (g) => waited(g.waiting_on_owner)], ["Failed tries", (g) => failures(g.failures)]];
  const table = (head, rows) => `<div class="cv-wrap"><table class="data cv-table"><thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const groups = (title, label, list, name) => (list.length ? `<section class="ag-card"><h2>${title}</h2>${table([label, ...COLUMNS.map((c) => c[0])],
    list.map((g) => [name(g) + estimated(g), ...COLUMNS.map((c) => c[1](g))]))}</section>` : "");

  function results(data) {
    const all = data.overall, lost = data.platform_failures;
    if (!all.first_pass.N && !Object.keys(all.failures).length && !lost.length) return `<p class="muted">No finished work yet.</p>`;
    const card = (title, value, note) => `<section class="ag-card"><h3>${title}</h3><p class="cv-big">${value}</p><p class="muted tm-note">${note}</p></section>`;
    return `${all.estimated ? `<p class="muted tm-note">Estimated: ${all.estimated}/${all.first_pass.N} pieces include work from before history was recorded, so their results are partly guessed.</p>` : ""}
      <div class="cv-two">${card("First pass", rate(all.first_pass), "Right on the first try")}${card("Rework", rate(all.rework), "Needed another go")}
        ${card("Tokens per piece", tokens(all.tokens), "Average, reviews included")}${card("Minutes per piece", minutes(all.minutes), "Average run time, reviews included")}
        ${card("Waiting on you", waited(all.waiting_on_owner), "Pieces that waited for your OK, answer or merge")}${card("Failed tries", failures(all.failures), "By reason")}</div>
      ${groups("By worker", "Worker", data.workers, (w) => `<a class="cv-task" href="#/team/${esc(w.id)}">${esc(w.nick)}</a>`)}
      ${groups("By model", "Model", data.models, (m) => esc([m.adapter, m.model].filter(Boolean).join(" · ") || "Unknown"))}
      ${groups("By difficulty", "Difficulty", data.difficulties, (d) => esc(d.difficulty))}
      ${lost.length ? `<section class="ag-card"><h2>Lost to the platform</h2><p class="muted tm-note">Not counted against workers.</p>
        ${table(["Platform", "Tries"], lost.map((p) => [esc(p.platform || "Unknown"), failures(p.failures)]))}</section>` : ""}
      <p class="muted tm-note">A piece is a task with its retries and fixes, counted once all of it has ended and been checked. Percentages appear from 10 pieces.</p>`;
  }

  function proposals(list) {
    if (!list.length) return `<p class="muted">No proposals.</p>`;
    const measures = COLUMNS.slice(0, -1);
    const compare = (p) => {
      if (!p.after) return `<p class="muted tm-note">Before/after appears after ${p.needed} more pieces (${p.since}/${p.needed}).</p>`;
      return table(["", ...measures.map((c) => c[0])], [["Before", p.baseline], ["After", p.after]].map(([n, g]) => [n, ...measures.map((c) => c[1](g))]));
    };
    return list.map((p) => `<section class="ag-card"><p>${esc(p.text)}</p>${p.status === "open"
      ? `<button class="btn primary" data-act="accept" data-id="${p.id}">Accept</button> <button class="btn" data-act="dismiss" data-id="${p.id}">Dismiss</button>`
      : `<p class="muted tm-note">Accepted: backlog item ${p.backlog}.</p>${compare(p)}`}</section>`).join("");
  }

  const when = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const known = (v, show) => (v == null ? `<span class="muted">unknown</span>` : show(v));
  function forecast(f) {
    const windows = f.windows || [], queue = f.queue || [];
    const hit = (w) => known(w.expected, () => (w.cap_at ? esc(when(w.cap_at)) : "Not before reset"));
    const off = (w) => (w.past.length ? `${w.off} points on average<span class="muted cv-sub">${w.past.map((p) =>
      `${esc(when(p.resets))}: expected ${fmt.pct(p.expected)}, was ${fmt.pct(p.actual)}`).join("<br>")}</span>` : known(null));
    return `<section class="ag-card"><h3>Plan windows</h3>${windows.length ? table(["Window", "Now", "Expected at reset", `Reaches ${f.cap}%`, "Resets", "Earlier forecasts off by"],
      windows.map((w) => [esc(w.name), known(w.pct, fmt.pct), known(w.expected, fmt.pct), hit(w), known(w.resets, (t) => esc(when(t))), off(w)])) : `<p class="muted">Unknown: no plan usage read.</p>`}
      <p class="muted tm-note">From the last 24 hours of each window. Earlier forecasts are those from halfway through a window, against its last reading.</p></section>
      <section class="ag-card"><h3>Open tasks</h3>${queue.length ? table(["Difficulty", "Open", "Tokens", "Minutes"],
      queue.map((q) => [esc(q.difficulty), q.open, known(q.tokens, fmt.tokens), known(q.minutes, (n) => `${n} min`)])) : `<p class="muted">No open tasks.</p>`}
      <p class="muted tm-note">Open tasks times the median finished piece of the same difficulty, reviews included.</p></section>`;
  }

  function view() {
    setMain(`${topbar("Insights")}<div class="scroll" tabindex="0"><div class="page tm-page" id="iv"><p class="muted">Loading…</p></div></div>`);
    let disposed = false, loaded = false;
    async function load() {
      try {
        const [data, found, ahead] = await Promise.all([api("/api/pm/metrics"), api("/api/pm/proposals"), api("/api/pm/forecast")]);
        if (disposed) return;
        document.getElementById("iv").innerHTML = `<div class="page-head"><h1>Insights</h1></div><h2>Forecast</h2>${forecast(ahead)}<h2>Proposals</h2>${proposals(found.proposals || [])}<h2>Results</h2>${results(data)}`;
        loaded = true;
      } catch (ex) { if (!disposed && !loaded) document.getElementById("iv").innerHTML = `<p>${esc(ex.message)}</p>`; }
    }
    document.getElementById("iv").onclick = async (e) => {
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      b.disabled = true;
      try { await api(`/api/pm/proposals/${b.dataset.id}/${b.dataset.act}`, { method: "POST" }); } catch (ex) { alert(ex.message); }
      load();
    };
    load();
    const timer = setInterval(() => !document.hidden && load(), 30000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }
  window.sidus.registerRoute(/^#\/insights\/?$/, () => view());
})();
