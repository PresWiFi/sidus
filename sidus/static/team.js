/* Project manager pages: Team (agents, their settings and soul files), Tasks (handoffs, approvals), and the
   link that opens the PM's chat. Reads /api/pm; polls only while a page is open, plus a small state check for
   the sidebar badge. */
(() => {
  const { api, esc, toast, topbar, setMain, state } = window.sidus;

  const TIER = { local: "Local, free", free: "Free", paid: "Paid", plan: "Uses a plan" };
  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const AUTO = { ask: "Always ask me", auto: "Start without asking", under: "Start without asking while Claude usage is under the limit" };

  const avatar = (a, size = 34) => `<span class="tm-av" style="--c:${esc(a.color)};--s:${size}px">${esc((a.nick || "?").trim().charAt(0).toUpperCase())}</span>`;
  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
  const chip = (s) => `<span class="tm-chip tm-${esc(s)}">${esc(STATUS[s] || s)}</span>`;
  const opts = (map, cur) => Object.entries(map).map(([k, v]) => `<option value="${esc(k)}"${k === cur ? " selected" : ""}>${esc(v)}</option>`).join("");

  const platforms = (list, cur) => list.map((p) => `<option value="${esc(p.id)}"${p.id === cur ? " selected" : ""}>${esc(p.label)}${p.stub ? " (not available yet)" : ""}</option>`).join("");

  const span = (s) => (s < 60 ? `${Math.max(1, Math.round(s))} s` : s < 3600 ? `${Math.round(s / 60)} min` : `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`);
  window.sidus.team = { avatar, chip, when, span };   // for activity.js and costs.js

  /* ---------------- sidebar badge ---------------- */
  async function pollState() {
    if (document.hidden) return;
    try {
      state.pm = await api("/api/pm/state");
      window.sidus.renderSideNav?.();
    } catch { /* signed out or offline */ }
  }
  setInterval(pollState, 15000);
  setTimeout(pollState, 500);

  /* ---------------- #/team ---------------- */
  function teamView() {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    async function load() {
      let data, tasks;
      try {
        [data, tasks] = await Promise.all([api("/api/pm/agents"), api("/api/pm/tasks?status=open")]);
      } catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (disposed) return;
      const busy = {};
      for (const t of tasks.tasks) (busy[t.agent] ||= []).push(t);
      const old = document.getElementById("tm-add");   // the page redraws every 10 seconds; keep what's typed
      const draft = old && { nick: old.elements.nick.value, adapter: old.elements.adapter.value, focus: old.contains(document.activeElement) };
      const pm = data.agents.find((a) => a.is_pm);
      const workers = data.agents.filter((a) => !a.is_pm);
      const card = (a) => {
        const open = busy[a.id] || [];
        const running = open.some((t) => t.status === "running");
        return `<a class="tm-card${a.enabled ? "" : " off"}" href="#/team/${esc(a.id)}">
          <span class="tm-head">${avatar(a)}<span class="tm-name"><b>${esc(a.nick)}</b><span>${esc(a.role)}</span></span>
            <span class="tm-dot${running ? " busy" : ""}" title="${running ? "Working" : "Idle"}"></span></span>
          <span class="tm-meta">${esc(data.adapters.find((p) => p.id === a.adapter)?.label || a.adapter)} · ${esc(a.model || "default model")}</span>
          <span class="tm-meta"><span class="tm-tier tm-t-${esc(a.tier)}">${esc(TIER[a.tier])}</span>${a.enabled ? (a.needs_approval ? " · asks first" : " · starts on its own") : " · turned off"}${open.length ? ` · ${open.length} open` : ""}</span>
          ${a.unavailable ? `<span class="tm-meta tm-down">${esc(a.unavailable)}</span>` : ""}
        </a>`;
      };
      document.getElementById("tm").innerHTML = `<div class="page-head"><h1>Team</h1>
          <p class="muted ag-sub">Click anyone to change their name, role, model or soul file.${data.claude_pct != null ? ` Claude 5-hour window: ${Math.round(data.claude_pct)}%.` : ""}</p></div>
        <div class="tm-org">
          <div class="tm-you">You</div><div class="tm-line"></div>
          ${pm ? `<a class="tm-card tm-pm" href="#/team/${esc(pm.id)}"><span class="tm-head">${avatar(pm, 40)}<span class="tm-name"><b>${esc(pm.nick)}</b><span>${esc(pm.role)} · ${esc(pm.model)}</span></span></span></a>
            <a class="btn small" href="#/pm">Open chat</a>` : ""}
          <div class="tm-line"></div>
          <div class="tm-grid">${workers.map(card).join("")}</div>
        </div>
        ${data.sandbox.problem ? `<div class="notice"><span>Workers can't start: ${esc(data.sandbox.problem)}</span></div>` : ""}
        <details class="ag-card tm-brief"><summary>Let another session hand out tasks</summary><p class="muted">Run this once on this computer. Every Claude Code session you start in that folder can then use these workers.</p><pre>${esc(data.connect)}</pre></details>
        <form class="ag-card tm-form" id="tm-add"><h2>Add a worker</h2>
          <div class="tm-row"><label>Name<input name="nick" maxlength="40" required></label>
            <label>Platform<select name="adapter">${platforms(data.adapters, "claude")}</select></label></div>
          <div class="tm-actions"><button class="btn" type="submit">Add</button></div>
          <p class="muted tm-note">It starts turned off. Set it up on its own page, then turn it on.</p></form>`;
      const form = document.getElementById("tm-add");
      if (draft) { form.elements.nick.value = draft.nick; form.elements.adapter.value = draft.adapter; if (draft.focus) form.elements.nick.focus(); }
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const nick = form.elements.nick.value.trim();
        const slug = nick.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40);
        try {
          const a = await api("/api/pm/agents", { method: "POST", body: { id: slug, nick, adapter: form.elements.adapter.value, enabled: false } });
          location.hash = `#/team/${a.id}`;
        } catch (ex) { toast(ex.message, 6000); }
      });
    }
    load();
    const timer = setInterval(() => !document.hidden && document.activeElement?.tagName !== "SELECT" && load(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  /* ---------------- #/team/<id> ---------------- */
  function agentView(id) {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    async function load() {
      let data, soul, servers;
      try {
        [data, soul, servers] = await Promise.all([api("/api/pm/agents"), api(`/api/pm/agents/${encodeURIComponent(id)}/soul`),
          api("/api/providers/ollama").catch(() => ({ servers: [] }))]);
      } catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (disposed) return;
      const a = data.agents.find((x) => x.id === id);
      if (!a) { document.getElementById("tm").innerHTML = `<p>No agent called ${esc(id)}. <a href="#/team">Back to the team</a></p>`; return; }
      const srv = (servers.servers || []).map((s) => `<option value="${esc(s.id)}"${s.id === a.server ? " selected" : ""}>${esc(s.name)} (${esc(s.url)})</option>`).join("");
      const root = document.getElementById("tm");
      root.innerHTML = `<div class="ag-back"><a href="#/team">← Team</a></div>
        <div class="tm-title">${avatar(a, 48)}<div><h1>${esc(a.nick)}</h1><div class="muted">${esc([a.role, a.is_pm ? "" : TIER[a.tier]].filter(Boolean).join(" · "))}</div></div></div>
        <form class="ag-card tm-form" id="tm-form">
          <h2>Who they are</h2>
          <div class="tm-row">
            <label>Name<input name="nick" maxlength="60" required value="${esc(a.nick)}"></label>
            <label>Role<input name="role" maxlength="60" value="${esc(a.role)}"></label>
          </div>
          <div class="tm-colors" role="radiogroup" aria-label="Colour">${data.colors.map((c) => `<label class="tm-color" style="--c:${esc(c)}"><input type="radio" name="color" value="${esc(c)}"${c === a.color ? " checked" : ""} aria-label="Colour ${esc(c)}"><span></span></label>`).join("")}</div>
          <h2>How they run</h2>
          <div class="tm-row">
            <label>Platform<select name="adapter"${a.is_pm ? " disabled" : ""}>${platforms(data.adapters, a.adapter)}</select></label>
            <label>Model<input name="model" value="${esc(a.model)}"></label>
            <label class="tm-server">Model server<select name="server"><option value="">Pick one</option>${srv}</select></label>
          </div>
          <p class="muted tm-note" id="tm-platform"></p>
          ${a.is_pm ? "" : `<div class="tm-row">
            <label>Cost<select name="tier">${opts(TIER, a.tier)}</select></label>
            <label>Approval<select name="auto">${opts(AUTO, a.auto)}</select></label>
          </div>
          <label class="tm-limit"${a.auto === "under" ? "" : " hidden"}>Usage limit (%): Claude's 5-hour window, or the ChatGPT plan for Codex<input name="auto_limit" type="number" min="0" max="100" value="${a.auto_limit}"></label>
          <div class="tm-row">
            <label>Tasks at the same time<input name="max_tasks" type="number" min="1" max="10" value="${a.max_tasks}"></label>
          </div>
          <label>Allowed folders, one per line (empty: any workspace folder)<textarea name="folders" rows="2" spellcheck="false">${esc(a.folders.join("\n"))}</textarea></label>
          <p class="muted tm-note">${data.sandbox.on ? "A worker sees only its own copy of the project, and these folders read-only." : "The sandbox is off, so a running worker can open any file."}</p>
          <label class="check"><input type="checkbox" name="homelab"${a.homelab ? " checked" : ""}> Can use this computer's SSH keys (homelab access)</label>
          <div class="tm-row">${[0, 1, 2].map((i) => `<label>${["If unavailable, give it to", "then", "then"][i]}<select name="fallback"><option value="">Nobody</option>${data.agents.filter((x) => !x.is_pm && x.id !== a.id).map((x) => `<option value="${esc(x.id)}"${a.fallback[i] === x.id ? " selected" : ""}>${esc(x.nick)} (${esc(x.role)})</option>`).join("")}</select></label>`).join("")}</div>
          <p class="muted tm-note">Used when the platform is down or at its limit. Their own approval setting still counts. Free models never take over private work, and Opus only takes hard tasks.</p>
          <label>Good at (the project manager reads this)<textarea name="strengths" rows="2">${esc(a.strengths)}</textarea></label>
          <label>Limits<textarea name="limits" rows="2">${esc(a.limits)}</textarea></label>
          <label class="check"><input type="checkbox" name="enabled"${a.enabled ? " checked" : ""}> Turned on</label>`}
          <div class="tm-actions"><button class="btn" type="submit">Save</button>${a.is_pm ? "" : `<button class="btn ghost" type="button" data-remove>Remove worker</button>`}</div>
        </form>
        <form class="ag-card tm-form" id="tm-soul">
          <h2>Soul file <code>${esc(soul.path)}</code></h2>
          <p class="muted">Personality and rules. Added to ${esc(a.nick)}'s instructions at the start of each task${a.is_pm ? " and each new chat" : ""}. ${soul.custom ? "" : "This is the default text; saving writes the file."}</p>
          <textarea name="text" rows="16" class="tm-soul" spellcheck="false">${esc(soul.text)}</textarea>
          <div class="tm-actions"><button class="btn" type="submit">Save soul file</button><button class="btn ghost" type="button" data-reset>Reset to default</button></div>
        </form>`;
      const f = root.querySelector("#tm-form");
      const platform = () => {
        const p = data.adapters.find((x) => x.id === f.elements.adapter.value);
        f.querySelector(".tm-server").hidden = !p?.needs_server;
        f.elements.model.required = !!p?.needs_model;
        f.elements.model.placeholder = p?.model_hint || "default";
        f.querySelector("#tm-platform").textContent = p?.note || "";
      };
      platform();
      f.querySelector("[data-remove]")?.addEventListener("click", async () => {
        if (!confirm(`Remove ${a.nick}? Finished tasks and the soul file stay.`)) return;
        try { await api(`/api/pm/agents/${encodeURIComponent(id)}`, { method: "DELETE" }); location.hash = "#/team"; }
        catch (ex) { toast(ex.message, 6000); }
      });
      f.addEventListener("change", (e) => {
        if (e.target.name === "adapter") platform();
        if (e.target.name === "auto") f.querySelector(".tm-limit").hidden = e.target.value !== "under";
      });
      f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(f), body = {};
        for (const k of ["nick", "role", "color", "adapter", "server", "model", "tier", "auto", "strengths", "limits"]) {
          if (fd.has(k) && !f.elements[k]?.disabled) body[k] = fd.get(k);
        }
        if (fd.has("auto_limit")) body.auto_limit = Number(fd.get("auto_limit"));
        if (fd.has("max_tasks")) body.max_tasks = Number(fd.get("max_tasks"));
        if (fd.has("folders")) body.folders = fd.get("folders").split("\n").map((x) => x.trim()).filter(Boolean);
        if (fd.has("fallback")) body.fallback = fd.getAll("fallback").filter(Boolean);
        if (f.elements.homelab) body.homelab = f.elements.homelab.checked;
        if (!a.is_pm) body.enabled = !!f.elements.enabled.checked;
        try { await api(`/api/pm/agents/${encodeURIComponent(id)}`, { method: "PATCH", body }); toast("Saved"); load(); }
        catch (ex) { toast(ex.message, 6000); }
      });
      const s = root.querySelector("#tm-soul");
      s.addEventListener("submit", async (e) => {
        e.preventDefault();
        try { await api(`/api/pm/agents/${encodeURIComponent(id)}/soul`, { method: "PUT", body: { text: s.elements.text.value } }); toast("Soul file saved"); }
        catch (ex) { toast(ex.message, 6000); }
      });
      s.querySelector("[data-reset]").addEventListener("click", async () => {
        try { const r = await api(`/api/pm/agents/${encodeURIComponent(id)}/soul`, { method: "DELETE" }); s.elements.text.value = r.text; toast("Back to the default"); }
        catch (ex) { toast(ex.message, 6000); }
      });
    }
    load();
    return { dispose() { disposed = true; } };
  }

  /* ---------------- #/tasks, #/tasks/<id> to point at one ---------------- */
  function tasksView(wanted) {
    setMain(`${topbar("Tasks")}<div class="scroll"><div class="page tm-page" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const openResult = new Set(), openDiff = new Set(), openGoal = new Set(), diffs = new Map();
    let found = false;
    const hasBranch = (t) => t.branch && t.collected && !["merged", "discarded"].includes(t.merge);
    const pmNick = () => state.pm?.agent?.nick || "The project manager";
    const facts = (t) => {
      const out = [];
      if (t.finished && t.started) out.push(`${Math.max(1, Math.round((t.finished - t.started) / 60))} min`);
      if (t.tokens) out.push(`${t.tokens.toLocaleString()} tokens`);
      if (t.cost_usd) out.push(`$${t.cost_usd.toFixed(t.cost_usd < 0.1 ? 4 : 2)}`);
      if (t.merge === "merged" || t.merge === "discarded") out.push(t.merge);
      if (t.manager !== "pm") out.push(`from ${t.manager}`);
      return out.map((x) => ` · ${esc(x)}`).join("");
    };
    const OPEN = ["waiting", "needs_ok", "queued", "running", "needs_you"];
    const reviewText = (t, all, by) => {
      const made = all.filter((r) => r.review_of === t.id).reverse();
      if (!made.length) return t.reviewed ? "Review: nobody could take it." : "Review: starts when the task is done.";
      return "Review: " + made.map((r) => `${esc(by[r.agent]?.nick || r.agent)} (#${r.id}) ${r.verdict === "approve" ? "approves" : r.verdict === "changes" ? "<b>wants changes</b>" : OPEN.includes(r.status) ? (r.status === "needs_ok" ? "needs your OK" : "is working on it") : "gave no verdict"}`).join(", ");
    };
    const diffHtml = (text) => text.split("\n").map((l) => {
      const c = /^(\+\+\+|---|diff |index )/.test(l) ? "h" : l[0] === "+" ? "a" : l[0] === "-" ? "r" : l.startsWith("@@") ? "h" : "";
      return c ? `<span class="${c}">${esc(l)}</span>` : esc(l);
    }).join("\n");
    async function load() {
      if (document.querySelector("#tm select:focus, #tm input:focus")) return;   // don't redraw under someone's hands
      let tasks, agents;
      try { [tasks, agents] = await Promise.all([api("/api/pm/tasks?limit=100"), api("/api/pm/agents")]); }
      catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (wanted && !tasks.tasks.some((t) => t.id === wanted)) {
        try { tasks.tasks.push(await api(`/api/pm/tasks/${wanted}`)); } catch { /* no such task */ }
      }
      if (disposed) return;
      const by = Object.fromEntries(agents.agents.map((a) => [a.id, a]));
      const others = agents.agents.filter((a) => !a.is_pm && a.enabled);
      const row = (t) => {
        const a = by[t.agent] || { nick: t.agent, role: "", color: "#6b6a65" };
        return `<li class="tm-task" data-task="${t.id}">
          <div class="tm-task-head">${avatar(a, 28)}<div class="tm-task-main"><b>#${t.id} ${esc(t.title)}</b>
            <span class="muted">${esc(a.nick)}${a.role ? `, ${esc(a.role)}` : ""} · ${esc(when(t.started || t.created))}${t.after.length ? ` · after #${t.after.join(", #")}` : ""}${facts(t)}</span></div>${chip(t.status)}</div>
          ${t.result ? `<p class="tm-result${openResult.has(t.id) ? " open" : ""}" data-toggle>${esc(t.result)}</p>` : ""}
          ${t.attempts.map((x) => `<p class="tm-note">Moved on from ${esc(by[x.agent]?.nick || x.agent)}: ${esc(x.why)}</p>`).join("")}
          ${t.held ? `<p class="tm-note">Waiting: ${esc(t.held)}</p>` : ""}
          ${t.verdict ? `<p class="tm-note"><b>${t.verdict === "approve" ? "Approved" : "Wants changes"}</b></p>` : ""}
          ${t.review && !t.review_of ? `<p class="tm-note">${reviewText(t, tasks.tasks, by)}</p>` : ""}
          ${t.tests.length ? `<ul class="tm-tests">${t.tests.map((x) => `<li class="${x.passed ? "ok" : "bad"}"><b>${x.passed ? "Passed" : "Failed"}</b> <code>${esc(x.command)}</code>${x.details ? ` ${esc(x.details)}` : ""}</li>`).join("")}</ul>` : ""}
          ${t.merge_note ? `<p class="tm-note ${t.merge === "merged" ? "muted" : ""}">${t.merge === "proposed" ? `${esc(t.manager === "pm" ? pmNick() : t.manager[0].toUpperCase() + t.manager.slice(1))} suggests merging: ` : ""}${esc(t.merge_note)}</p>` : ""}
          ${hasBranch(t) ? `<details class="tm-brief" data-diff${openDiff.has(t.id) ? " open" : ""}><summary>${t.files.length} file${t.files.length === 1 ? "" : "s"} on <code>${esc(t.branch)}</code></summary><pre class="tm-diff">${diffs.has(t.id) ? diffHtml(diffs.get(t.id)) : "Loading…"}</pre></details>` : ""}
          <div class="tm-task-actions">
            ${hasBranch(t) ? `<button class="btn small" data-act="merge"${t.review && !t.reviewed ? " disabled" : ""}>Merge into ${esc(t.base_branch || "?")}</button><button class="btn small ghost" data-act="discard">Discard changes</button>` : ""}
            ${t.kind === "code" && !t.review && hasBranch(t) ? `<button class="btn small ghost" data-act="review">Have it reviewed</button>` : ""}
            ${t.kind === "code" && OPEN.includes(t.status) ? `<label class="check"><input type="checkbox" data-review${t.review ? " checked" : ""}> Review when done</label>` : ""}
            ${t.session ? `<a class="btn small ghost" href="#/t/${esc(t.session)}">Open tab</a>` : ""}
            ${t.status === "needs_ok" ? `<button class="btn small" data-act="approve">Approve</button>
              <select data-pick aria-label="Give it to someone else"><option value="">or give it to…</option>${others.filter((o) => o.id !== t.agent).map((o) => `<option value="${esc(o.id)}">${esc(o.nick)} (${esc(o.role)})</option>`).join("")}</select>` : ""}
            ${OPEN.includes(t.status) ? `<button class="btn small ghost" data-act="cancel">Cancel</button>` : ""}
          </div>
          <details class="tm-brief" data-goal${openGoal.has(t.id) ? " open" : ""}><summary>Goal</summary>${t.why ? `<p class="tm-note">Why ${esc(a.nick)}: ${esc(t.why)}</p>` : ""}${t.risk ? `<p class="tm-note">Why it's hard: ${esc(t.risk)}</p>` : ""}<pre>${esc(t.brief)}</pre>${t.criteria.length ? `<b>Done when</b><ul>${t.criteria.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}<span class="muted">${esc(t.cwd)}</span></details>
        </li>`;
      };
      const groups = [["Needs your OK", (t) => t.status === "needs_ok" || (t.merge === "proposed" && hasBranch(t))], ["Blocked", (t) => t.status === "needs_you"],
        ["Running", (t) => ["running", "queued"].includes(t.status)], ["Waiting", (t) => t.status === "waiting"],
        ["Not merged yet", (t) => hasBranch(t) && t.merge !== "proposed"],
        ["Finished", (t) => (!hasBranch(t)) && ["done", "failed", "cancelled"].includes(t.status)]];
      const html = groups.map(([label, fn]) => {
        const list = tasks.tasks.filter(fn);
        return list.length ? `<section class="ag-card"><h2>${esc(label)} <span class="muted">${list.length}</span></h2><ul class="tm-tasks">${list.map(row).join("")}</ul></section>` : "";
      }).join("");
      document.getElementById("tm").innerHTML = `<div class="page-head"><h1>Tasks</h1><p class="muted ag-sub">Work the project manager handed out. <a href="#/pm">Open the chat</a></p></div>
        <section class="ag-card tm-limits">${tasks.paused
          ? `<b>Paused. New tasks wait.</b><button class="btn small" data-act="resume">Resume</button>`
          : `<button class="btn small danger" data-act="stop-all">Stop everything</button>`}
          <label>Tasks at the same time <input type="number" id="tm-max" min="1" max="20" value="${tasks.max_running}"></label></section>
        ${html || `<section class="ag-card"><p>No tasks yet. Ask the project manager for something and it hands the work out from here.</p></section>`}`;
      const hit = wanted && document.querySelector(`[data-task="${wanted}"]`);
      if (hit) { hit.classList.add("hit"); if (!found) { found = true; hit.scrollIntoView({ block: "center" }); } }
    }
    const root = () => document.getElementById("tm");
    const onClick = async (e) => {
      const tog = e.target.closest("[data-toggle]");
      if (tog) { const id = Number(tog.closest("[data-task]").dataset.task); tog.classList.toggle("open"); tog.classList.contains("open") ? openResult.add(id) : openResult.delete(id); return; }
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      const id = b.closest("[data-task]")?.dataset.task, act = b.dataset.act;
      if (act === "stop-all" && !confirm("Cancel every open task and close the workers' tabs? Their changes so far stay on their branches.")) return;
      if (act === "discard" && !confirm(`Delete the changes of task #${id}? This can't be undone.`)) return;
      b.disabled = true;
      try {
        if (b.dataset.act === "approve") await api(`/api/pm/tasks/${id}/approve`, { method: "POST", body: {} });
        if (b.dataset.act === "cancel") await api(`/api/pm/tasks/${id}/cancel`, { method: "POST" });
        if (act === "merge" || act === "discard") { await api(`/api/pm/tasks/${id}/${act}`, { method: "POST" }); toast(act === "merge" ? "Merged" : "Discarded"); }
        if (act === "review") await api(`/api/pm/tasks/${id}/review`, { method: "POST", body: { on: true } });
        if (act === "stop-all") { const r = await api("/api/pm/stop-all", { method: "POST" }); toast(`Stopped ${r.stopped} task${r.stopped === 1 ? "" : "s"}`); }
        if (act === "resume") await api("/api/pm/limits", { method: "PUT", body: { paused: false } });
        await load(); pollState();
      } catch (ex) { toast(ex.message, 8000); b.disabled = false; if (act === "merge") load(); }
    };
    const onToggle = async (e) => {
      const el = e.target, id = Number(el.closest?.("[data-task]")?.dataset.task);
      if (!id) return;
      const set = el.matches("[data-diff]") ? openDiff : el.matches("[data-goal]") ? openGoal : null;
      if (!set) return;
      el.open ? set.add(id) : set.delete(id);
      if (set !== openDiff || !el.open || diffs.has(id)) return;
      try { diffs.set(id, (await api(`/api/pm/tasks/${id}/diff`)).diff || "No changes."); }
      catch (ex) { toast(ex.message, 6000); return; }
      const pre = document.querySelector(`[data-task="${id}"] .tm-diff`);
      if (pre) pre.innerHTML = diffHtml(diffs.get(id));
    };
    const onChange = async (e) => {
      if (e.target.id === "tm-max") {
        const v = Number(e.target.value);
        e.target.blur();
        try { await api("/api/pm/limits", { method: "PUT", body: { max_running: v } }); toast("Saved"); } catch (ex) { toast(ex.message, 6000); }
        return;
      }
      if (e.target.matches("[data-review]")) {
        const box = e.target, on = box.checked;
        box.blur();
        try { await api(`/api/pm/tasks/${box.closest("[data-task]").dataset.task}/review`, { method: "POST", body: { on } }); } catch (ex) { toast(ex.message, 6000); }
        load();
        return;
      }
      const sel = e.target.closest("select[data-pick]");
      if (!sel || !sel.value) return;
      const id = sel.closest("[data-task]").dataset.task;
      try { await api(`/api/pm/tasks/${id}/approve`, { method: "POST", body: { agent: sel.value } }); await load(); pollState(); }
      catch (ex) { toast(ex.message, 6000); }
    };
    root().addEventListener("click", onClick);
    root().addEventListener("change", onChange);
    root().addEventListener("toggle", onToggle, true);
    load();
    const timer = setInterval(() => !document.hidden && load(), 5000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  window.sidus.registerRoute(/^#\/team\/?$/, () => teamView());
  window.sidus.registerRoute(/^#\/team\/([a-z0-9-]+)$/, (m) => agentView(m[1]));
  window.sidus.registerRoute(/^#\/tasks\/?$/, () => tasksView());
  window.sidus.registerRoute(/^#\/tasks\/(\d+)$/, (m) => tasksView(Number(m[1])));
})();
