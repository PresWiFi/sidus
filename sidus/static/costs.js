/* #/costs: tokens and money by task, worker and platform, next to the plan limits. Reads /api/pm/costs. */
(() => {
  const { api, esc, fmt, level, topbar, setMain } = window.sidus;
  const { avatar, when, span } = window.sidus.team;
  const PAID = { plan: "Plan", paid: "Per token", free: "Free", local: "Local" };
  const money = (n) => `$${n.toFixed(n && n < 0.1 ? 4 : 2)}`;
  let days = 30;

  function view() {
    setMain(`${topbar("Costs")}<div class="scroll"><div class="page tm-page" id="cv"><p class="muted">Loading…</p></div></div>`);
    let disposed = false, all = false, data;
    const table = (head, rows) => (rows.length ? `<div class="cv-wrap"><table class="data cv-table"><thead><tr>${head.map((h) => `<th${h === "Time" ? ` class="cv-time"` : ""}>${esc(h)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map((r) => `<tr>${r.map((c, i) => `<td${head[i] === "Time" ? ` class="cv-time"` : ""}>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : `<p class="muted">Nothing in this period.</p>`);
    const tokens = (x) => `${fmt.tokens(x.tokens)}${x.unknown ? `<span title="${x.unknown} run${x.unknown === 1 ? "" : "s"} without a reading">+?</span>` : ""}`;
    const spend = (x) => (x.cost_usd ? money(x.cost_usd) : `<span class="muted">$0</span>`);
    const meter = (w) => {
      return `<div class="meter"><div class="meter-top"><span>${esc(w.name)}</span><b>${fmt.pct(w.pct)}</b></div><div class="bar"><i class="${level(w.pct).cls}" style="width:${Math.min(100, w.pct)}%"></i></div>
        ${w.resets ? `<div class="meter-sub"><span>Resets ${esc(when(w.resets))}</span></div>` : ""}</div>`;
    };
    function draw() {
      const t = data.tiers, zero = { tokens: 0, cost_usd: 0, tasks: 0 }, plan = t.plan || zero, api_ = t.paid || zero, own = t.local || zero, free = t.free || zero;
      const who = (id) => data.agents[id] || { nick: id, color: "#6b6a65" };
      const windows = [...data.plans.claude, ...data.plans.codex].filter((w) => !w.resets || w.resets * 1000 > Date.now());
      const list = all ? data.tasks : data.tasks.slice(0, 25);
      document.getElementById("cv").innerHTML = `<div class="page-head"><h1>Costs</h1>
          <div class="cv-days" role="group" aria-label="Period">${[[7, "7 days"], [30, "30 days"], [0, "All"]].map(([n, l]) => `<button class="btn small${n === days ? "" : " ghost"}" aria-pressed="${n === days}" data-days="${n}">${l}</button>`).join("")}</div></div>
        <div class="cv-two">
          <section class="ag-card"><h2>Your plans</h2><p class="cv-big">${fmt.tokens(plan.tokens)} <span>tokens, no extra charge</span></p>
            ${windows.map(meter).join("") || `<p class="muted">No limits read yet.</p>`}
            <p class="muted tm-note">The bars are everything on your account right now. The tokens are only what Sidus's team used in this period.</p></section>
          <section class="ag-card"><h2>API spend</h2><p class="cv-big">${money(data.total.cost_usd)} <span>${fmt.tokens(api_.tokens)} tokens paid per token</span></p>
            <p class="cv-line">Local models: ${fmt.tokens(own.tokens)} tokens</p><p class="cv-line">Free models: ${fmt.tokens(free.tokens)} tokens</p>
            <p class="muted tm-note">As OpenCode calculates it from the provider's prices. Your provider's bill is what counts.</p></section>
        </div>
        ${data.total.unknown ? `<p class="muted tm-note">${data.total.unknown} run${data.total.unknown === 1 ? " has" : "s have"} no reading, so totals marked +? are too low.</p>` : ""}
        <section class="ag-card" id="cv-talk"><h2>Conversations</h2><p class="cv-line">${data.conversations.tasks} answer task${data.conversations.tasks === 1 ? "" : "s"}, ${tokens(data.conversations)} tokens, ${spend(data.conversations)}. <a href="#/conversations">Read the threads</a></p></section>
        <section class="ag-card"><h2>By worker</h2>${table(["Worker", "Tasks", "Time", "Tokens", "Spend"], data.workers.map((w) => {
          const a = who(w.id);
          return [`<a class="cv-who" href="#/team/${esc(w.id)}">${avatar(a, 24)}<span><b>${esc(a.nick)}</b><span class="muted">${esc(w.ran_as.join(", "))}</span></span></a>`,
            w.chats ? `${w.chats} chat${w.chats === 1 ? "" : "s"}` : w.tasks, w.seconds ? span(w.seconds) : "–", tokens(w), spend(w)];
        }))}</section>
        <section class="ag-card"><h2>By platform</h2>${table(["Platform", "Paid", "Tasks", "Tokens", "Spend"], data.platforms.map((p) => [esc(p.platform), esc(PAID[p.tier] || p.tier), p.tasks, tokens(p), spend(p)]))}</section>
        <section class="ag-card"><h2>By task</h2>${table(["Task", "Time", "Tokens", "Spend"], list.map((x) => [`<a class="cv-task" href="#/tasks/${x.id}">#${x.id} ${esc(x.title)}</a><span class="muted cv-sub">${esc(x.agents.map((i) => who(i).nick).join(", "))} · ${esc(when(x.started))}${x.reviews ? ` · with ${x.reviews} review${x.reviews === 1 ? "" : "s"}` : ""}</span>`,
            x.seconds ? span(x.seconds) : "–", tokens(x), spend(x)]))}
          ${list.length < data.tasks.length ? `<button class="btn small ghost av-more" data-all>Show all ${data.tasks.length}</button>` : ""}</section>
        <p class="muted tm-note">Tokens are what was new to the model, without what it read from its cache. Chats you start yourself aren't counted here; the Dashboard has those.</p>`;
    }
    async function load() {
      const asked = days;
      try { const r = await api(`/api/pm/costs?days=${asked}`); if (disposed || asked !== days) return; data = r; draw(); }
      catch (ex) { if (!disposed && !data) document.getElementById("cv").innerHTML = `<p>${esc(ex.message)}</p>`; }
    }
    document.getElementById("cv").addEventListener("click", (e) => {
      const b = e.target.closest("[data-days]");
      if (b) { days = Number(b.dataset.days); load(); }
      if (e.target.closest("[data-all]")) { all = true; draw(); }
    });
    load();
    const timer = setInterval(() => !document.hidden && load(), 30000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }
  window.sidus.registerRoute(/^#\/costs\/?$/, () => view());
})();
