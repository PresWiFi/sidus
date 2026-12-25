/* #/activity: who handed what to whom, as a tree per day, and the log under it. Reads /api/pm/tree and
   /api/pm/activity. */
(() => {
  const { api, esc, fmt, topbar, setMain } = window.sidus;
  const { avatar, chip, when, span } = window.sidus.team;
  const KIND = { task: "Task", approval: "Approval", routing: "Routing", chat: "Chat", memory: "Memory", agent: "Team", deploy: "Deploy" };

  const linked = (text) => esc(text).replace(/Roll back: https?:\/\/\S+#\/rollback/g, '<a href="#/rollback">Roll back</a>');

  function view() {
    setMain(`${topbar("Activity")}<div class="scroll"><div class="page tm-page" id="av"><p class="muted">Loading…</p></div></div>`);
    let disposed = false, tasks = [], older = true, events = [], moreEvents = true, shown = "", data;
    const day = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" });
    const who = (id) => data.agents[id] || { nick: id, role: "", color: "#6b6a65" };
    const ran = (r, a) => {
      const x = r?.adapter ? r : a;
      return x.adapter ? `${data.platforms[x.adapter] || x.adapter}${x.model ? ` · ${x.model}` : ""}` : "";
    };
    const outcome = (t) => {
      if (t.verdict) return t.verdict === "approve" ? "Approved" : "Wants changes";
      if (t.merge === "merged" || t.merge === "discarded") return t.merge === "merged" ? "Merged" : "Discarded";
      if (t.held) return `Waiting: ${t.held}`;
      return (t.result || "").split("\n")[0];
    };
    const line = (a, title, sub, side, text) => `<div class="av-row">${avatar(a, 26)}<div class="av-main"><span class="av-title">${title}</span>
        <span class="muted av-sub">${sub}</span>${text ? `<span class="av-out">${esc(text)}</span>` : ""}</div>${side}</div>`;
    const node = (t, kids) => {
      const a = who(t.agent), end = t.finished || (t.started && t.status === "running" ? Date.now() / 1000 : null);
      const facts = [ran(t.ran_as, a), t.started && end ? span(end - t.started) : "", t.tokens ? `${fmt.tokens(t.tokens)} tokens` : "",
        t.cost_usd ? `$${t.cost_usd.toFixed(t.cost_usd < 0.1 ? 4 : 2)}` : "", t.after.length && !t.review_of ? `after #${t.after.join(", #")}` : ""];
      const moved = t.attempts.map((x) => `<li>${line(who(x.agent), `${esc(who(x.agent).nick)} couldn't do it`,
        esc([ran(x.ran_as, who(x.agent)), x.started ? span(x.ended - x.started) : "didn't start", x.tokens ? `${fmt.tokens(x.tokens)} tokens` : ""].filter(Boolean).join(" · ")), "", x.why)}</li>`);
      const reviews = (kids.get(t.id) || []).map((k) => node(k, kids));
      return `<li>${line(a, `<b>${esc(a.nick)}</b> <a href="#/tasks/${t.id}">#${t.id} ${esc(t.title)}</a>`,
        esc(facts.filter(Boolean).join(" · ")), chip(t.status), outcome(t))}${moved.length + reviews.length ? `<ul>${moved.join("")}${reviews.join("")}</ul>` : ""}</li>`;
    };
    function draw() {
      const ids = new Set(tasks.map((t) => t.id)), kids = new Map(), days = new Map();
      for (const t of [...tasks].sort((a, b) => a.id - b.id)) {
        if (t.review_of && ids.has(t.review_of)) { kids.set(t.review_of, [...(kids.get(t.review_of) || []), t]); continue; }
        const d = day(t.created);
        if (!days.has(d)) days.set(d, new Map());
        const by = days.get(d);
        by.set(t.manager, [...(by.get(t.manager) || []), t]);
      }
      const manager = (m) => (m === "pm" ? data.pm : m === "schedule" ? { nick: "Schedule", role: "Scheduled tasks", color: "#475569" } : { nick: m[0].toUpperCase() + m.slice(1), role: "Connected session", color: "#475569" });
      const html = `<div class="page-head"><h1>Activity</h1><p class="muted ag-sub">Who handed what to whom.</p></div>
        ${[...days].reverse().map(([d, by]) => `<section class="ag-card"><h2>${esc(d)}</h2><ul class="av-tree">${[...by].sort((x, y) => y[1].at(-1).id - x[1].at(-1).id).map(([m, list]) => {
          const p = manager(m);
          return `<li>${line(p, `<b>${esc(p.nick)}</b>`, `${esc(p.role)} · handed out ${list.length} task${list.length === 1 ? "" : "s"}`, "")}
            <ul>${list.map((t) => node(t, kids)).reverse().join("")}</ul></li>`; }).join("")}</ul></section>`).join("") || `<section class="ag-card"><p>Nothing handed out yet.</p></section>`}
        ${tasks.length && older ? `<button class="btn small ghost av-more" data-more="tasks">Show older tasks</button>` : ""}
        <section class="ag-card"><h2>Log</h2><ul class="av-log">${events.map((e) => `<li><span class="muted">${esc(when(e.ts))}</span><span class="av-kind">${esc(KIND[e.kind] || e.kind)}</span><span>${linked(e.text)}</span></li>`).join("")}</ul>
        ${moreEvents ? `<button class="btn small ghost av-more" data-more="log">Show older entries</button>` : ""}</section>`;
      if (html !== shown) document.getElementById("av").innerHTML = shown = html;
    }
    const merge = (old, fresh, key) => [...new Map([...old, ...fresh].map((x) => [x[key], x])).values()].sort((a, b) => b[key] - a[key]);
    async function load() {
      try {
        const [t, e] = await Promise.all([api("/api/pm/tree"), api("/api/pm/activity?limit=40")]);
        if (disposed) return;
        if (!data) { older = t.more; moreEvents = e.events.length === 40; }
        data = t; tasks = merge(tasks, t.tasks, "id"); events = merge(events, e.events, "id");
        draw();
      } catch (ex) { if (!disposed && !data) document.getElementById("av").innerHTML = `<p>${esc(ex.message)}</p>`; }
    }
    document.getElementById("av").addEventListener("click", async (e) => {
      const b = e.target.closest("[data-more]");
      if (!b) return;
      b.disabled = true;
      try {
        if (b.dataset.more === "log") {
          const r = await api(`/api/pm/activity?limit=100&before=${events.at(-1).id}`);
          moreEvents = r.events.length === 100; events = merge(events, r.events, "id");
        } else {
          const r = await api(`/api/pm/tree?before=${Math.min(...tasks.map((t) => t.id))}`);
          older = r.more; tasks = merge(tasks, r.tasks, "id");
        }
        if (!disposed) draw();
      } catch (ex) { window.sidus.toast(ex.message, 6000); b.disabled = false; }
    });
    load();
    const timer = setInterval(() => !document.hidden && load(), 5000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }
  window.sidus.registerRoute(/^#\/activity\/?$/, () => view());
})();
