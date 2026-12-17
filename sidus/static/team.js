/* Project manager pages: Team (agents, their settings and soul files), Tasks (handoffs, approvals), and the
   link that opens the PM's chat. Reads /api/pm; polls only while a page is open, plus a small state check for
   the sidebar badge. */
(() => {
  const { api, esc, toast, topbar, setMain, state } = window.sidus;

  const TIER = { local: "Local, free", free: "Free", paid: "Paid", plan: "Uses a plan" };
  const RUNTIME = { claude: "Claude Code", codex: "Codex", opencode: "OpenCode" };
  const PROVIDER = { anthropic: "Anthropic (your Claude plan)", openai: "OpenAI (your ChatGPT plan)",
    openrouter: "OpenRouter", local: "Local model server" };
  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const AUTO = { ask: "Always ask me", auto: "Start without asking", under: "Start without asking while Claude usage is under the limit" };

  const avatar = (a, size = 34) => `<span class="tm-av" style="--c:${esc(a.color)};--s:${size}px">${esc((a.nick || "?").trim().charAt(0).toUpperCase())}</span>`;
  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
  const chip = (s) => `<span class="tm-chip tm-${esc(s)}">${esc(STATUS[s] || s)}</span>`;
  const opts = (map, cur) => Object.entries(map).map(([k, v]) => `<option value="${esc(k)}"${k === cur ? " selected" : ""}>${esc(v)}</option>`).join("");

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

  /* ---------------- #/pm: open the PM's chat ---------------- */
  async function openPm() {
    setMain(`${topbar("Project manager")}<div class="scroll"><div class="page"><p class="muted">Opening the project manager's chat…</p></div></div>`);
    try {
      const s = await api("/api/pm/session", { method: "POST" });
      location.replace(`#/t/${encodeURIComponent(s.session)}`);
    } catch (e) {
      setMain(`${topbar("Project manager")}<div class="scroll"><div class="page"><p>${esc(e.message)}</p></div></div>`);
    }
    return { dispose() {} };
  }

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
      const pm = data.agents.find((a) => a.is_pm);
      const workers = data.agents.filter((a) => !a.is_pm);
      const card = (a) => {
        const open = busy[a.id] || [];
        const running = open.some((t) => t.status === "running");
        return `<a class="tm-card${a.enabled ? "" : " off"}" href="#/team/${esc(a.id)}">
          <span class="tm-head">${avatar(a)}<span class="tm-name"><b>${esc(a.nick)}</b><span>${esc(a.role)}</span></span>
            <span class="tm-dot${running ? " busy" : ""}" title="${running ? "Working" : "Idle"}"></span></span>
          <span class="tm-meta">${esc(RUNTIME[a.runtime])} · ${esc(a.model || "default model")}</span>
          <span class="tm-meta"><span class="tm-tier tm-t-${esc(a.tier)}">${esc(TIER[a.tier])}</span>${a.enabled ? (a.needs_approval ? " · asks first" : " · starts on its own") : " · turned off"}${open.length ? ` · ${open.length} open` : ""}</span>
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
        </div>`;
    }
    load();
    const timer = setInterval(() => !document.hidden && load(), 10000);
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
        <div class="tm-title">${avatar(a, 48)}<div><h1>${esc(a.nick)}</h1><div class="muted">${esc(a.role)}${a.is_pm ? "" : ` · ${esc(TIER[a.tier])}`}</div></div></div>
        <form class="ag-card tm-form" id="tm-form">
          <h2>Who they are</h2>
          <div class="tm-row">
            <label>Name<input name="nick" maxlength="60" required value="${esc(a.nick)}"></label>
            <label>Role<input name="role" maxlength="60" value="${esc(a.role)}"></label>
          </div>
          <div class="tm-colors" role="radiogroup" aria-label="Colour">${data.colors.map((c) => `<label class="tm-color" style="--c:${esc(c)}"><input type="radio" name="color" value="${esc(c)}"${c === a.color ? " checked" : ""} aria-label="Colour ${esc(c)}"><span></span></label>`).join("")}</div>
          <h2>How they run</h2>
          <div class="tm-row">
            <label>Runs in<select name="runtime"${a.is_pm ? " disabled" : ""}>${opts(RUNTIME, a.runtime)}</select></label>
            <label>Model from<select name="provider"${a.is_pm ? " disabled" : ""}>${opts(PROVIDER, a.provider)}</select></label>
          </div>
          <div class="tm-row">
            <label>Model<input name="model" value="${esc(a.model)}" placeholder="default"></label>
            <label class="tm-server"${a.provider === "local" ? "" : " hidden"}>Model server<select name="server"><option value="">Pick one</option>${srv}</select></label>
          </div>
          ${a.is_pm ? "" : `<div class="tm-row">
            <label>Cost<select name="tier">${opts(TIER, a.tier)}</select></label>
            <label>Starting tasks<select name="auto">${opts(AUTO, a.auto)}</select></label>
          </div>
          <label class="tm-limit"${a.auto === "under" ? "" : " hidden"}>Claude 5-hour usage limit (%)<input name="auto_limit" type="number" min="0" max="100" value="${a.auto_limit}"></label>
          <p class="muted tm-note">Local and free workers always start on their own.</p>
          <label>Good at (the project manager reads this)<textarea name="strengths" rows="2">${esc(a.strengths)}</textarea></label>
          <label>Limits<textarea name="limits" rows="2">${esc(a.limits)}</textarea></label>
          <label class="check"><input type="checkbox" name="enabled"${a.enabled ? " checked" : ""}> Turned on</label>`}
          <div class="tm-actions"><button class="btn" type="submit">Save</button></div>
        </form>
        <form class="ag-card tm-form" id="tm-soul">
          <h2>Soul file <code>${esc(soul.path)}</code></h2>
          <p class="muted">Personality and rules. Added to ${esc(a.nick)}'s instructions at the start of each task${a.is_pm ? " and each new chat" : ""}. ${soul.custom ? "" : "This is the default text; saving writes the file."}</p>
          <textarea name="text" rows="16" class="tm-soul" spellcheck="false">${esc(soul.text)}</textarea>
          <div class="tm-actions"><button class="btn" type="submit">Save soul file</button><button class="btn ghost" type="button" data-reset>Reset to default</button></div>
        </form>`;
      const f = root.querySelector("#tm-form");
      f.addEventListener("change", (e) => {
        if (e.target.name === "provider") f.querySelector(".tm-server").hidden = e.target.value !== "local";
        if (e.target.name === "auto") f.querySelector(".tm-limit").hidden = e.target.value !== "under";
      });
      f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(f), body = {};
        for (const k of ["nick", "role", "color", "runtime", "provider", "server", "model", "tier", "auto", "strengths", "limits"]) {
          if (fd.has(k) && !f.elements[k]?.disabled) body[k] = fd.get(k);
        }
        if (fd.has("auto_limit")) body.auto_limit = Number(fd.get("auto_limit"));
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

  /* ---------------- #/tasks ---------------- */
  function tasksView() {
    setMain(`${topbar("Tasks")}<div class="scroll"><div class="page tm-page" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const openResult = new Set();
    async function load() {
      let tasks, agents;
      try { [tasks, agents] = await Promise.all([api("/api/pm/tasks?limit=100"), api("/api/pm/agents")]); }
      catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (disposed) return;
      const by = Object.fromEntries(agents.agents.map((a) => [a.id, a]));
      const others = agents.agents.filter((a) => !a.is_pm && a.enabled);
      const row = (t) => {
        const a = by[t.agent] || { nick: t.agent, role: "", color: "#6b6a65" };
        return `<li class="tm-task" data-task="${t.id}">
          <div class="tm-task-head">${avatar(a, 28)}<div class="tm-task-main"><b>#${t.id} ${esc(t.title)}</b>
            <span class="muted">${esc(a.nick)}${a.role ? `, ${esc(a.role)}` : ""} · ${esc(when(t.started || t.created))}${t.after.length ? ` · after #${t.after.join(", #")}` : ""}</span></div>${chip(t.status)}</div>
          ${t.result ? `<p class="tm-result${openResult.has(t.id) ? " open" : ""}" data-toggle>${esc(t.result)}</p>` : ""}
          <div class="tm-task-actions">
            ${t.session ? `<a class="btn small ghost" href="#/t/${esc(t.session)}">Open tab</a>` : ""}
            ${t.status === "needs_ok" ? `<button class="btn small" data-act="approve">Approve</button>
              <select data-pick aria-label="Give it to someone else"><option value="">or give it to…</option>${others.filter((o) => o.id !== t.agent).map((o) => `<option value="${esc(o.id)}">${esc(o.nick)} (${esc(o.role)})</option>`).join("")}</select>` : ""}
            ${["waiting", "needs_ok", "queued", "running", "needs_you"].includes(t.status) ? `<button class="btn small ghost" data-act="cancel">Cancel</button>` : ""}
          </div>
          <details class="tm-brief"><summary>Brief</summary><pre>${esc(t.brief)}</pre><span class="muted">${esc(t.cwd)}</span></details>
        </li>`;
      };
      const groups = [["Needs your OK", (t) => t.status === "needs_ok"], ["Blocked", (t) => t.status === "needs_you"],
        ["Running", (t) => ["running", "queued"].includes(t.status)], ["Waiting", (t) => t.status === "waiting"],
        ["Finished", (t) => ["done", "failed", "cancelled"].includes(t.status)]];
      const html = groups.map(([label, fn]) => {
        const list = tasks.tasks.filter(fn);
        return list.length ? `<section class="ag-card"><h2>${esc(label)} <span class="muted">${list.length}</span></h2><ul class="tm-tasks">${list.map(row).join("")}</ul></section>` : "";
      }).join("");
      document.getElementById("tm").innerHTML = `<div class="page-head"><h1>Tasks</h1><p class="muted ag-sub">Work the project manager handed out. <a href="#/pm">Open the chat</a></p></div>
        ${html || `<section class="ag-card"><p>No tasks yet. Ask the project manager for something and it hands the work out from here.</p></section>`}`;
    }
    const root = () => document.getElementById("tm");
    const onClick = async (e) => {
      const tog = e.target.closest("[data-toggle]");
      if (tog) { const id = Number(tog.closest("[data-task]").dataset.task); tog.classList.toggle("open"); tog.classList.contains("open") ? openResult.add(id) : openResult.delete(id); return; }
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      const id = b.closest("[data-task]").dataset.task;
      b.disabled = true;
      try {
        if (b.dataset.act === "approve") await api(`/api/pm/tasks/${id}/approve`, { method: "POST", body: {} });
        if (b.dataset.act === "cancel") await api(`/api/pm/tasks/${id}/cancel`, { method: "POST" });
        await load(); pollState();
      } catch (ex) { toast(ex.message, 6000); b.disabled = false; }
    };
    const onChange = async (e) => {
      const sel = e.target.closest("select[data-pick]");
      if (!sel || !sel.value) return;
      const id = sel.closest("[data-task]").dataset.task;
      try { await api(`/api/pm/tasks/${id}/approve`, { method: "POST", body: { agent: sel.value } }); await load(); pollState(); }
      catch (ex) { toast(ex.message, 6000); }
    };
    root().addEventListener("click", onClick);
    root().addEventListener("change", onChange);
    load();
    const timer = setInterval(() => !document.hidden && load(), 5000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  window.sidus.registerRoute(/^#\/pm\/?$/, () => openPm());
  window.sidus.registerRoute(/^#\/team\/?$/, () => teamView());
  window.sidus.registerRoute(/^#\/team\/([a-z0-9-]+)$/, (m) => agentView(m[1]));
  window.sidus.registerRoute(/^#\/tasks\/?$/, () => tasksView());
})();
