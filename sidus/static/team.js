/* Project manager pages: Team (agents, their settings and soul files), Tasks (handoffs, approvals), and the
   link that opens the PM's chat. Reads /api/pm; polls only while a page is open, plus a small state check for
   the sidebar badge. */
(() => {
  const { api, esc, toast, topbar, setMain, state, ui } = window.sidus;
  const confirmAsk = (msg, opts) => (ui ? ui.confirm(msg, opts) : Promise.resolve(confirm(msg)));

  const TIER = { local: "Local, free", free: "Free", paid: "Paid", plan: "Uses a plan" };
  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const AUTO = { ask: "Always ask me", auto: "Start without asking", under: "Start without asking while Claude usage is under the limit" };

  const OPERATOR_RISK = "It runs as root on this machine, outside the sandbox, without permission prompts. A bad instruction can damage or delete things on this machine.";

  const avatar = (a, size = 34) => `<span class="tm-av" style="--c:${esc(a.color)};--s:${size}px">${esc((a.nick || "?").trim().charAt(0).toUpperCase())}</span>`;
  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
  const chip = (s) => (ui ? ui.statusBadge(s, STATUS[s] || s) : `<span class="tm-chip tm-${esc(s)}">${esc(STATUS[s] || s)}</span>`);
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
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page ag-host" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    async function load() {
      let data, tasks, auto, jobs;
      const sj = window.sidus.scheduled;
      try {
        [data, tasks, auto, jobs] = await Promise.all([api("/api/pm/agents"), api("/api/pm/tasks?status=open"), api("/api/pm/automation"), api("/api/agents")]);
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
        const needs = open.some((t) => t.status === "needs_ok" || t.status === "needs_you");
        const stKey = !a.enabled ? "off" : running ? "working" : needs ? "needs" : "idle";
        const stLabel = !a.enabled ? "Off" : running ? "Working" : needs ? "Needs you" : "Idle";
        const badge = ui ? ui.statusBadge(stKey, stLabel) : `<span class="tm-chip">${stLabel}</span>`;
        return `<div class="tm-card${a.enabled ? "" : " off"}"><a class="tm-card-link" href="#/team/${esc(a.id)}">
          <span class="tm-head">${avatar(a)}<span class="tm-name"><b>${esc(a.nick)}</b><span>${esc(a.role)}</span></span>
            ${badge}</span>
          <span class="tm-meta">${esc(data.adapters.find((p) => p.id === a.adapter)?.label || a.adapter)} · ${esc(a.model || "default model")}</span>
          <span class="tm-meta"><span class="tm-tier tm-t-${esc(a.tier)}">${esc(TIER[a.tier])}</span>${a.enabled ? (a.needs_approval ? " · asks first" : " · starts on its own") : " · turned off"}${open.length ? ` · ${open.length} open` : ""}</span>
          ${a.operator && a.enabled ? `<span class="tm-meta tm-down">${data.sandbox.on ? `Runs as root on this machine${a.needs_approval ? ", asks first" : " without asking"}` : "Won't start: the sandbox is off"}</span>` : ""}
          ${a.unavailable ? `<span class="tm-meta tm-down">${esc(a.unavailable)}</span>` : ""}
        </a>${sj.jobList(jobs, a.id)}</div>`;
      };
      sj.keepOpen(() => { document.getElementById("tm").innerHTML = `<div class="page-head"><h1>Team</h1>
          <p class="muted ag-sub">Click anyone to change their name, role, model or soul file.${data.claude_pct != null ? ` Claude 5-hour window: ${Math.round(data.claude_pct)}%.` : ""} <a href="#/team/tools">Tools and access</a> · <a href="#/team/changes">Changes</a>${auto.templates ? ` · <a href="#/team/templates">Templates</a>` : ""}</p></div>
        ${sj.allNeeds(jobs)}
        <div class="tm-org">
          <div class="tm-you">You</div><div class="tm-line"></div>
          ${pm ? `<div class="tm-card tm-pm"><a class="tm-card-link" href="#/team/${esc(pm.id)}"><span class="tm-head">${avatar(pm, 40)}<span class="tm-name"><b>${esc(pm.nick)}</b><span>${esc([pm.role, data.adapters.find((p) => p.id === pm.adapter)?.label, pm.model].filter(Boolean).join(" · "))}</span></span></span></a>${sj.jobList(jobs, pm.id)}</div>
            <a class="btn small" href="#/pm">Open chat</a>` : ""}
          <div class="tm-line"></div>
          <div class="tm-grid">${workers.map(card).join("")}</div>
        </div>
        ${sj.unassigned(jobs, data.agents)}
        ${sj.extras(jobs)}
        ${data.sandbox.problem ? `<div class="notice"><span>Workers can't start: ${esc(data.sandbox.problem)}</span></div>` : ""}
        <form class="ag-card tm-form" id="tm-auto"><h2>Automation</h2>
          ${[["daily", "Daily check: ask the project manager to start up to 2 backlog items"], ["briefing", "Morning briefing to your phone"]].map(([k, label]) => `<div class="tm-auto">
            <label class="check"><input type="checkbox" name="${k}"${auto[k] ? " checked" : ""}> ${label}</label>
            <input type="time" name="${k}_time" value="${esc(auto[`${k}_time`])}" aria-label="Time for ${k}"></div>`).join("")}
          <label class="check"><input type="checkbox" name="alerts"${auto.alerts ? " checked" : ""}> Usage alerts at 80% and 95%, and when usage data is stale</label></form>
        <details class="ag-card tm-brief"><summary>Let another session hand out tasks</summary><p class="muted">Run this once on this computer. Every Claude Code session you start in that folder can then use these workers.</p><pre>${esc(data.connect)}</pre></details>
        <form class="ag-card tm-form" id="tm-add"><h2>Add a worker</h2>
          <div class="tm-row"><label>Name<input name="nick" maxlength="40" required></label>
            <label>Platform<select name="adapter">${platforms(data.adapters, "claude")}</select></label></div>
          <div class="tm-actions"><button class="btn" type="submit">Add</button></div>
          <p class="muted tm-note">It starts turned off. Set it up on its own page, then turn it on.</p></form>`; });
      document.getElementById("tm-auto").addEventListener("change", async (e) => {
        const el = e.target, box = el.type === "checkbox";
        if (!el.value) return;
        try { await api("/api/pm/automation", { method: "PUT", body: { [el.name]: box ? el.checked : el.value } }); toast("Saved"); }
        catch (ex) { toast(ex.message, 6000); }
        if (box) el.blur();
      });
      document.getElementById("tm-auto").addEventListener("submit", (e) => e.preventDefault());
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
    window.sidus.scheduled.bind(document.getElementById("tm"), load);
    load();
    const timer = setInterval(() => !document.hidden && !document.querySelector("#dialog[open]") && document.activeElement?.tagName !== "SELECT" && !document.activeElement?.closest?.("#tm-auto") && load(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  /* An agent's own connections. The page never gets a private key or a token back. */
  function connectionsCard(a, data) {
    if (data.refused) return `<h2>Connections</h2><p class="muted tm-note">${esc(data.refused)}</p>`;
    const fields = (c) => `<div class="tm-row">
        <label>Name (used as ssh NAME)<input name="name" maxlength="40" required autocomplete="off" value="${esc(c.name || "")}"></label>
        <label>Host<input name="host" maxlength="253" required autocomplete="off" value="${esc(c.host || "")}"></label>
        <label>Port<input name="port" type="number" min="1" max="65535" value="${esc(c.port || "")}" placeholder="22, or 443 without SSH"></label>
        <label>Account<input name="user" maxlength="64" autocomplete="off" value="${esc(c.user || "")}"></label>
      </div>
      <div class="tm-row">
        <label>API token (optional)<input name="token" type="password" autocomplete="new-password" placeholder="${c.has_token ? "Saved. Type to replace it" : ""}"></label>
        <label>Given as the variable<input name="token_env" maxlength="64" autocomplete="off" value="${esc(c.token_env || "")}" placeholder="GITLAB_TOKEN"></label>
      </div>`;
    const hostKey = (c) => !c.ssh ? "" : `
      <label>Public key: add it to ${esc(c.user)} on ${esc(c.host)}<textarea rows="2" readonly spellcheck="false">${esc(c.public_key)}</textarea></label>
      ${c.fingerprint ? `<p class="muted tm-note">Host key: <code>${esc(c.fingerprint)}</code></p>` : `<p class="error">The host key isn't confirmed, so tasks don't start.</p>`}
      ${c.offered.length ? `<p class="tm-note">${esc(c.host)} answered with these. Confirm one that matches what the host itself shows (<code>ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</code>):</p>
        ${c.offered.map((k) => `<div class="tm-actions"><code>${esc(k.type)} ${esc(k.fingerprint)}</code><button class="btn ghost" type="button" data-do="confirm" data-id="${c.id}" data-fingerprint="${esc(k.fingerprint)}">Confirm</button></div>`).join("")}` : ""}`;
    return `<h2>Connections</h2>
      <p class="muted">Other systems that only ${esc(a.nick)} can sign in to, in its own tasks. Not in homelab tasks, reviews, teammates' questions or webhook runs. Its tasks never move to another worker, and the project manager has to name it to use it.</p>
      ${data.problem ? `<p class="error">${data.connections.length ? "Its tasks don't start." : "With a connection, its tasks wouldn't start now."} ${esc(data.problem)}</p>` : ""}
      ${data.connections.map((c) => `<details><summary>${esc(c.name)}: ${esc(c.user ? `${c.user} on ` : "")}${esc(c.host)}, port ${c.port}${c.ssh ? ", SSH" : ""}${c.has_token ? `, token in ${esc(c.token_env)}` : ""}${c.ssh && !c.fingerprint ? " (host key not confirmed)" : ""}</summary>
        <form class="tm-form" data-id="${c.id}">${hostKey(c)}${fields(c)}
          <div class="tm-actions"><button class="btn" type="submit">Save</button>${c.ssh ? `<button class="btn ghost" type="button" data-do="scan" data-id="${c.id}">Get host key</button>` : ""}<button class="btn ghost" type="button" data-do="delete" data-id="${c.id}">Delete</button></div>
        </form></details>`).join("")}
      <details${data.connections.length ? "" : " open"}><summary>Add a connection</summary>
        <form class="tm-form">${fields({})}
          <label class="check"><input type="checkbox" name="ssh" checked> SSH: Sidus makes a key and shows you the public part</label>
          <div class="tm-actions"><button class="btn" type="submit">Add</button></div>
        </form></details>`;
  }

  /* ---------------- #/team/<id> ---------------- */
  function agentView(id) {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page ag-host" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    async function loadJobs() {
      let jobs;
      try { jobs = await api("/api/agents"); } catch { return; }
      const el = document.getElementById("tm-jobs");
      if (!disposed && el) window.sidus.scheduled.keepOpen(() => { el.innerHTML = window.sidus.scheduled.jobList(jobs, id); });
    }
    async function loadConnections(a, answer) {
      const url = `/api/pm/agents/${encodeURIComponent(id)}/connections`;
      if (!document.getElementById("tm-conn")) return;
      let data = answer;
      try { data ||= await api(url); } catch (ex) { toast(ex.message, 6000); return; }
      const el = document.getElementById("tm-conn");
      if (disposed || !el) return;
      const open = new Set([...el.querySelectorAll("details[open] > form")].map((f) => f.dataset.id));
      el.innerHTML = connectionsCard(a, data);
      for (const f of el.querySelectorAll("details > form[data-id]")) f.parentElement.open = open.has(f.dataset.id);
      const send = async (path, method, body) => {
        try { await loadConnections(a, await api(url + path, { method, ...(body ? { body } : {}) })); return true; }
        catch (ex) { toast(ex.message, 8000); return false; }
      };
      el.onclick = async (e) => {
        const b = e.target.closest("button[data-do]"), c = b && data.connections.find((x) => x.id === Number(b.dataset.id));
        if (!c) return;
        b.disabled = true;
        if (b.dataset.do === "scan") await send(`/${c.id}/scan`, "POST");
        else if (b.dataset.do === "confirm") await send(`/${c.id}/host-key`, "POST", { fingerprint: b.dataset.fingerprint });
        else if (await confirmAsk(`Delete ${c.name}? Its key and token are deleted here. Also remove them on ${c.host}.`, { title: "Delete connection", confirmLabel: "Delete", danger: true })) await send(`/${c.id}`, "DELETE");
        b.disabled = false;
      };
      el.onsubmit = async (e) => {
        e.preventDefault();
        const f = e.target, v = (k) => f.elements[k].value.trim();
        const body = { name: v("name"), host: v("host"), user: v("user"), token_env: v("token_env") };
        if (v("port")) body.port = Number(v("port"));
        if (v("token")) body.token = v("token");
        if (f.dataset.id) await send(`/${f.dataset.id}`, "PATCH", body);
        else await send("", "POST", { ...body, ssh: f.elements.ssh.checked });
      };
    }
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
        <section class="ag-card" id="tm-jobs"></section>
        ${a.is_pm ? `<section class="ag-card"><h2>What it runs on</h2><div id="tm-backer"><p class="muted">Loading…</p></div>
          <p class="muted tm-note">The running chat writes a handoff note and a new one starts on the new platform. One that only proposes is closed at once. Changing only its authority restarts it with the same conversation.</p></section>` : ""}
        <form class="ag-card tm-form" id="tm-form">
          <h2>Who they are</h2>
          <div class="tm-row">
            <label>Name<input name="nick" maxlength="60" required value="${esc(a.nick)}"></label>
            <label>Role<input name="role" maxlength="60" value="${esc(a.role)}"></label>
          </div>
          <div class="tm-colors" role="radiogroup" aria-label="Colour">${data.colors.map((c) => `<label class="tm-color" style="--c:${esc(c)}"><input type="radio" name="color" value="${esc(c)}"${c === a.color ? " checked" : ""} aria-label="Colour ${esc(c)}"><span></span></label>`).join("")}</div>
          ${a.is_pm ? "" : `<h2>How they run</h2>
          <div class="tm-row">
            <label>Platform<select name="adapter">${platforms(data.adapters, a.adapter)}</select></label>
            <label>Model<input name="model" value="${esc(a.model)}"></label>
            <label class="tm-server">Model server<select name="server"><option value="">Pick one</option>${srv}</select></label>
          </div>
          <p class="muted tm-note" id="tm-platform"></p>`}
          ${a.is_pm ? "" : `<div class="tm-row">
            <label>Cost<select name="tier">${opts(TIER, a.tier)}</select></label>
            <label>Approval<select name="auto">${opts(AUTO, a.auto)}</select></label>
          </div>
          <label class="tm-limit"${a.auto === "under" ? "" : " hidden"}>Usage limit (%): Claude's 5-hour window, or the ChatGPT plan for Codex<input name="auto_limit" type="number" min="0" max="100" value="${a.auto_limit}"></label>
          <div class="tm-row">
            <label>Tasks at the same time<input name="max_tasks" type="number" min="1" max="10" value="${a.max_tasks}"></label>
          </div>
          <div class="tm-row">${[["task_tokens", "Token cap per task"], ["task_minutes", "Minute cap per task"], ["month_tokens", "Token budget, 30 days"]].map(([k, label]) => `<label>${label} (0: none)<input name="${k}" type="number" min="0" value="${a[k]}"></label>`).join("")}</div>
          <label>Allowed folders, one per line (empty: any workspace folder)<textarea name="folders" rows="2" spellcheck="false">${esc(a.folders.join("\n"))}</textarea></label>
          <p class="muted tm-note">${a.operator ? "The folders only limit what a task may be about: an operator can open and change everything on this machine." : data.sandbox.on ? "A worker sees only its own copy of the project, and these folders read-only." : "The sandbox is off, so a running worker can open any file."}</p>
          <label class="check"><input type="checkbox" name="homelab"${a.homelab ? " checked" : ""}> Homelab access: look things up and propose changes (the worker in SIDUS_HOMELAB_WORKER can also make them)</label>
          ${a.operator ? "" : `<fieldset><legend>Denied access</legend>${[["code", "Change project code"], ["homelab", "Homelab"], ["ask_member", "Ask a teammate"], ["request_hire", "Request a hire"], ["memory_read", "Read team memory"], ["memory_write", "Write to team memory"]].map(([key, label]) => `<label class="check"><input type="checkbox" name="denied" value="${key}"${(a.denied || []).includes(key) ? " checked" : ""}> ${label}</label>`).join("")}<p class="muted tm-note">Denials only remove access the worker would otherwise have.</p></fieldset>`}
          <label class="check"><input type="checkbox" name="operator"${a.operator ? " checked" : ""}> Operator: changes this machine as root, outside the sandbox, and gets no other work</label>
          <div class="tm-row" data-fallback${a.operator ? " hidden" : ""}>${[0, 1, 2].map((i) => `<label>${["If unavailable, give it to", "then", "then"][i]}<select name="fallback"><option value="">Nobody</option>${data.agents.filter((x) => !x.is_pm && !x.operator && x.id !== a.id).map((x) => `<option value="${esc(x.id)}"${a.fallback[i] === x.id ? " selected" : ""}>${esc(x.nick)} (${esc(x.role)})</option>`).join("")}</select></label>`).join("")}</div>
          <p class="muted tm-note" data-fallback${a.operator ? " hidden" : ""}>Used when the platform is down or at its limit. Their own approval setting still counts. Free models never take over private work, and Opus only takes hard tasks.</p>
          <label>Good at (the project manager reads this)<textarea name="strengths" rows="2">${esc(a.strengths)}</textarea></label>
          <label>Limits<textarea name="limits" rows="2">${esc(a.limits)}</textarea></label>
          <p class="error" data-operator${a.operator ? "" : " hidden"}>${OPERATOR_RISK} Only you and the project manager can give it tasks. Turning it off cancels a running task and closes its tab.${data.sandbox.on ? "" : " The sandbox is off (SIDUS_SANDBOX), so an operator won't start."}</p>
          <label class="check"><input type="checkbox" name="enabled"${a.enabled ? " checked" : ""}> Turned on</label>`}
          <div class="tm-actions"><button class="btn" type="submit">Save</button>${a.is_pm ? "" : `<button class="btn ghost" type="button" data-remove>Remove worker</button>`}</div>
        </form>
        ${a.is_pm || a.operator ? "" : `<section class="ag-card" id="tm-conn"></section>`}
        <form class="ag-card tm-form" id="tm-soul">
          <h2>Soul file <code>${esc(soul.path)}</code></h2>
          <p class="muted">Personality and rules. Added to ${esc(a.nick)}'s instructions at the start of each task${a.is_pm ? " and each new chat" : ""}. ${soul.custom ? "" : "This is the default text; saving writes the file."}</p>
          <textarea name="text" rows="16" class="tm-soul" spellcheck="false">${esc(soul.text)}</textarea>
          <div class="tm-actions"><button class="btn" type="submit">Save soul file</button><button class="btn ghost" type="button" data-reset>Reset to default</button></div>
        </form>`;
      window.sidus.scheduled.bind(root.querySelector("#tm-jobs"), loadJobs);
      loadJobs();
      const f = root.querySelector("#tm-form");
      if (a.is_pm) window.sidus.backer.mount(root.querySelector("#tm-backer"), { button: "Save platform" });
      const platform = () => {
        if (a.is_pm) return;
        const p = data.adapters.find((x) => x.id === f.elements.adapter.value);
        f.querySelector(".tm-server").hidden = !p?.needs_server;
        f.elements.model.required = !!p?.needs_model;
        f.elements.model.placeholder = p?.model_hint || "default";
        f.querySelector("#tm-platform").textContent = p?.note || "";
      };
      platform();
      f.querySelector("[data-remove]")?.addEventListener("click", async () => {
        if (!(await confirmAsk(`Remove ${a.nick}? Finished tasks and the soul file stay.`, { title: "Remove worker", confirmLabel: "Remove", danger: true }))) return;
        try { await api(`/api/pm/agents/${encodeURIComponent(id)}`, { method: "DELETE" }); location.hash = "#/team"; }
        catch (ex) { toast(ex.message, 6000); }
      });
      f.addEventListener("change", (e) => {
        if (e.target.name === "adapter") platform();
        if (e.target.name === "operator") {
          for (const el of f.querySelectorAll("[data-fallback]")) el.hidden = e.target.checked;
          f.querySelector("[data-operator]").hidden = !e.target.checked;
          if (e.target.checked) f.elements.homelab.checked = false;
        }
        if (e.target.name === "auto") f.querySelector(".tm-limit").hidden = e.target.value !== "under";
      });
      f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(f), body = {};
        for (const k of ["nick", "role", "color", "adapter", "server", "model", "tier", "auto", "strengths", "limits"]) {
          if (fd.has(k) && !f.elements[k]?.disabled) body[k] = fd.get(k);
        }
        if (fd.has("auto_limit")) body.auto_limit = Number(fd.get("auto_limit"));
        for (const k of ["max_tasks", "task_tokens", "task_minutes", "month_tokens"]) if (fd.has(k)) body[k] = Number(fd.get(k));
        if (fd.has("folders")) body.folders = fd.get("folders").split("\n").map((x) => x.trim()).filter(Boolean);
        if (fd.has("fallback")) body.fallback = fd.getAll("fallback").filter(Boolean);
        if (f.elements.denied) body.denied = [...f.querySelectorAll('input[name="denied"]:checked')].map((x) => x.value);
        if (f.elements.homelab) body.homelab = f.elements.homelab.checked;
        if (f.elements.operator) body.operator = f.elements.operator.checked;
        if (!a.is_pm) body.enabled = !!f.elements.enabled.checked;
        if (body.operator && body.enabled && !(a.operator && a.enabled) && !(await confirmAsk(`Turn ${a.nick} on as operator? ${OPERATOR_RISK}`, { title: "Turn on operator", confirmLabel: "Turn on", danger: true }))) return;
        try { await api(`/api/pm/agents/${encodeURIComponent(id)}`, { method: "PATCH", body }); toast("Saved"); load(); }
        catch (ex) { toast(ex.message, 6000); }
      });
      loadConnections(a);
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
    const timer = setInterval(() => !document.hidden && !document.querySelector("#dialog[open]") && loadJobs(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  /* Also used by the Inbox's side panel (inbox.js). */
  const hireConfig = (c, options) => [options[c.option] || c.model, `${c.max_tasks} task at a time`, `${c.task_tokens.toLocaleString()} tokens and ${c.task_minutes} min a task`,
    `folders: ${c.folders.join(", ") || "its own"}`, c.homelab ? "homelab access" : "no homelab", "sandboxed"].join(" · ");
  const hasBranch = (t) => t.branch && t.collected && !["merged", "discarded"].includes(t.merge);
  const pmNick = () => state.pm?.agent?.nick || "The project manager";
  const facts = (t) => {
    const out = [];
    if (t.finished && t.started) out.push(`${Math.max(1, Math.round((t.finished - t.started) / 60))} min`);
    if (t.tokens) out.push(`${t.tokens.toLocaleString()} tokens`);
    if (t.cost_usd) out.push(`$${t.cost_usd.toFixed(t.cost_usd < 0.1 ? 4 : 2)}`);
    if (t.merge === "merged" || t.merge === "discarded") out.push(t.merge);
    if (t.mode === "script") out.push("script, no model");
    if (t.operator) out.push("operator, as root");
    if (t.manager !== "pm") out.push(`from ${t.manager}`);
    return out.map((x) => ` · ${esc(x)}`).join("");
  };
  const OPEN = ["waiting", "needs_ok", "queued", "running", "needs_you"];
  const reviewText = (t, by) => {
    const made = t.reviews || [];
    if (!made.length) return t.reviewed ? "Review: nobody could take it." : "Review: starts when the task is done.";
    return "Review: " + made.map((r) => `${esc(by[r.agent]?.nick || r.agent)} (#${r.id}) ${r.verdict === "approve" ? "approves" : r.verdict === "changes" ? "<b>wants changes</b>" : OPEN.includes(r.status) ? (r.status === "needs_ok" ? "needs your OK" : "is working on it") : "gave no verdict"}`).join(", ");
  };
  // What damage a Sidus change could do, as the reviewers and the project manager answered.
  const damageHtml = (t, by) => {
    const made = t.damage_reviews || [];
    const answered = made.some((r) => r.damage?.answer);
    if (t.review_of || !(t.damage?.answer || answered)) return "";
    const one = (who, x) => `<li class="${x?.answer === "no" && !x.void ? "ok" : x?.answer && !x.void ? "bad" : ""}">${who}: ${x?.answer ? `<b>${esc(x.answer)}</b>${x.reason ? ` ${esc(x.reason)}` : ""} <span class="muted">at <code>${esc(x.commit.slice(0, 8))}</code>${x.void ? ", void: the branch has changed since" : ""}</span>` : "no answer"}</li>`;
    return `<p class="tm-note muted">Could it change access, reach or secrets, or delete stored data?</p><ul class="tm-tests">${made.length ? made.map((r) => one(`Reviewer ${esc(by[r.agent]?.nick || r.agent)}`, r.damage)).join("") : one("Reviewer")}${one("Project manager", t.damage)}</ul>`;
  };
  // Sidus's own run of the owner's test command on the merge result, next to what the worker reported.
  // The API computes whether the current merge would be refused; void alone doesn't decide it.
  const mergeButton = (t) => {
    const refused = !!t.merge_refusal;
    const label = refused ? "Merge unavailable" : `Merge into ${esc(t.base_branch || "?")}`;
    const button = `<button class="btn small${refused ? " ghost" : ""}" data-act="merge"${refused ? " disabled" : ""}>${label}</button>`;
    if (!refused) return button;
    const again = t.kind === "code" && t.sidus_check?.state !== "pending" ? `<button class="btn small ghost" data-act="test-again">Test again</button>` : "";
    return `${button}<span class="muted">${esc(t.merge_refusal)}</span>${again}`;
  };
  const checkHtml = (t) => {
    if (t.kind !== "code") return "";
    const c = t.sidus_check || {};
    if (c.state === "pending") return `<p class="tm-note">Sidus's test of the merge result: waiting or running…</p>`;
    const label = { passed: "Passed", failed: "Failed", timeout: "Timed out" }[c.state] || "Not checked";
    const cls = c.void ? "" : c.state === "passed" ? "ok" : label === "Not checked" ? "" : "bad";
    return `<ul class="tm-tests"><li class="${cls}">Sidus's test of the merge result: <b>${label}</b>${c.base ? ` <span class="muted"><code>${esc(c.commit.slice(0, 8))}</code> into <code>${esc(c.base.slice(0, 8))}</code>${c.void ? ", void: a branch has moved since" : ""}</span>` : ""}${c.command ? ` <code>${esc(c.command)}</code>` : ""}${c.details ? (c.state === "not_checked" ? ` ${esc(c.details)}` : `<details><summary>Output</summary><pre>${esc(c.details)}</pre></details>`) : ""}</li></ul>`;
  };
  const diffHtml = (text) => text.split("\n").map((l) => {
    const c = /^(\+\+\+|---|diff |index )/.test(l) ? "h" : l[0] === "+" ? "a" : l[0] === "-" ? "r" : l.startsWith("@@") ? "h" : "";
    return c ? `<span class="${c}">${esc(l)}</span>` : esc(l);
  }).join("\n");
  const callsHtml = (r) => {
    const none = r.recorded ? "No tool calls recorded." : "Tool calls are only recorded for Claude Code workers.";
    if (!r.calls.length) return `<p class="tm-note muted">${none}</p>`;
    const rows = r.calls.map((c) => `<tr class="${c.ok === 0 ? "bad" : ""}"><td>${esc(new Date(c.ts * 1000).toLocaleTimeString())}</td><td>${esc(c.tool)}</td><td><code>${esc(c.summary)}</code></td><td>${c.ok === null ? "no result" : c.ok ? "ok" : "error"}</td></tr>`).join("");
    return `${r.total > r.calls.length ? `<p class="tm-note">First ${r.calls.length} of ${r.total}.</p>` : ""}<table>${rows}</table>`;
  };
  const deployCard = (r) => {
    const more = (shown, total) => (total > shown ? `<li class="muted">and ${total - shown} more</li>` : "");
    const commits = r.live_commit ? `${r.commits_total} commit${r.commits_total === 1 ? "" : "s"}` : "Latest commits (the installed code matches no recent commit, so what is new can't be told)";
    return `<section class="ag-card" id="tm-deploy"><h2>Deploy request</h2><ul class="tm-tasks"><li class="tm-task">
      <div class="tm-task-main"><b>Sidus ${esc(r.live_version)} → ${esc(r.version)}</b><span class="muted">Asked by ${esc(r.requester || pmNick())} · ${esc(when(r.created))} · <code>${esc(r.commit.slice(0, 7))}</code> on ${esc(r.branch)}</span></div>
      <p class="tm-note">${esc(r.note)}</p>
      <details class="tm-brief"><summary>${commits}</summary><ul>${r.commits.map((c) => `<li><code>${esc(c.id)}</code> ${esc(c.subject)}</li>`).join("")}${more(r.commits.length, r.commits_total)}</ul></details>
      <details class="tm-brief"><summary>${r.files_total} changed file${r.files_total === 1 ? "" : "s"}</summary><ul>${r.files.map((f) => `<li>${esc(f.status)} <code>${esc(f.path)}</code></li>`).join("")}${more(r.files.length, r.files_total)}</ul></details>
      <div class="tm-task-actions"><button class="btn small" data-act="deploy-approve">Deploy</button><button class="btn small ghost" data-act="deploy-dismiss">Dismiss</button></div></li></ul></section>`;
  };
  window.sidus.taskBits = { hireConfig, deployCard, hasBranch, reviewText, damageHtml, mergeButton, checkHtml, diffHtml, callsHtml };

  /* ---------------- #/tasks, #/tasks/<id> to point at one ---------------- */
  /* All tasks, or with embed = {project} one project's Tasks tab, drawn into the page projects.js made.
     Rows are one line with one action; the rest is in the side panel. */
  function tasksView(wanted, embed) {
    if (!embed) setMain(`${topbar("Tasks")}<div class="inbox work"><div class="scroll"><div class="page tm-page">
      <div class="page-head"><h1>All tasks</h1><div class="tl-head">
        <select id="tm-only" aria-label="Show tasks of project"></select>
        <a class="btn primary" href="#/pm">New task</a>
        <details class="tl-menu" id="tm-menu"><summary class="icon-btn" aria-label="More actions" title="More actions">${ui.icon("more")}</summary>
          <div class="tl-menu-list"><button type="button" class="btn small danger" data-act="stop-all">Stop everything</button>
            <label>Tasks at the same time <input type="number" id="tm-max" min="1" max="20"></label></div></details></div></div>
      <div id="tm" class="tm-page"><p class="muted">Loading…</p></div></div></div></div>`);
    let disposed = false, data = null, drawn = "", panelDrawn = "", openId = null, only = "";
    const openDiff = new Set(), closedGoal = new Set(), diffs = new Map();
    const page = () => document.querySelector(".work") || document.getElementById("tm");
    const panel = ui.createSidePanel({ id: "tasks-panel", parent: document.querySelector(".work"), onClose: () => {
      const id = openId;
      openId = null; panelDrawn = "";
      document.querySelector(`[data-open="${id}"]`)?.focus();
    } });
    const openCalls = new Set(), calls = new Map();
    let picked;   // project the owner chose for new backlog items; undefined: follow the page
    let found = false, hireData = { hires: [], options: {} }, deployReq = null;
    const enableNow = new Set();   // hire requests ticked "enable now", kept across redraws
    const hireRow = (h) => {
      const c = h.config, mine = h.status === "owner";
      const config = hireConfig(c, hireData.options);
      return `<li class="tm-task" data-hire="${h.id}">
        <div class="tm-task-main"><b>${esc(h.role)}</b><span class="muted">Asked by ${esc(h.requester_nick)} on <a href="#/tasks/${h.task}">#${h.task}</a> · ${esc(when(h.created))} · ${mine ? "Needs your OK" : "Waiting for the project manager"}</span></div>
        <p class="tm-note"><b>Reason:</b> ${esc(h.why)}</p>
        <p class="tm-note"><b>Workload:</b> ${esc(h.workload)}</p>
        <p class="tm-note"><b>Estimated monthly cost:</b> ${esc(h.cost)}</p>
        <p class="tm-note"><b>Proposed config:</b> ${esc(config)}</p>
        ${c.soul ? `<p class="tm-note"><b>Soul draft:</b> ${esc(c.soul)}</p>` : ""}
        ${h.thread ? `<p class="tm-note"><a href="#/conversations/${h.thread}">Discussion (thread #${h.thread})</a></p>` : ""}
        ${h.notes ? `<p class="tm-note"><b>${esc(pmNick())}:</b> ${esc(h.notes)}</p>` : ""}
        <div class="tm-task-actions">
          ${mine ? `<button class="btn small" data-act="hire-approve">Approve</button><button class="btn small ghost" data-act="hire-edit">Edit then approve</button>` : ""}
          <button class="btn small ghost" data-act="hire-decline">Decline</button>
          ${mine ? `<label class="check"><input type="checkbox" data-enable${enableNow.has(h.id) ? " checked" : ""}> Enable now</label>` : ""}
        </div></li>`;
    };
    function editHire(h) {
      const c = h.config, dlg = document.querySelector("#dialog");
      const num = (k, label) => `<label>${label}<input name="${k}" type="number" required value="${c[k]}"></label>`;
      dlg.innerHTML = `<form class="tm-form" method="dialog"><h2>Hire: ${esc(h.role)}</h2>
        <label>Name<input name="nick" maxlength="60" required value="${esc(c.nick)}"></label>
        <label>Role<input name="role" maxlength="60" required value="${esc(c.role)}"></label>
        <label>Model<select name="option">${opts(hireData.options, c.option)}</select></label>
        <label>Soul draft<textarea name="soul" rows="3" maxlength="2000">${esc(c.soul)}</textarea></label>
        <label>Allowed folders, one per line (empty: its own)<textarea name="folders" rows="2" spellcheck="false">${esc(c.folders.join("\n"))}</textarea></label>
        ${num("task_tokens", "Token cap per task")}${num("task_minutes", "Minute cap per task")}${num("month_tokens", "Token budget, 30 days")}
        <label class="check"><input type="checkbox" name="homelab"${c.homelab ? " checked" : ""}> Homelab access (look up and propose)</label>
        <label class="check"><input type="checkbox" name="enable_now"${enableNow.has(h.id) ? " checked" : ""}> Enable now</label>
        <p class="error" role="alert"></p>
        <div class="dialog-actions"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Approve</button></div></form>`;
      const form = dlg.querySelector("form");
      dlg.querySelector("[data-close]").onclick = () => dlg.close();
      form.onsubmit = async (e) => {
        e.preventDefault();
        const f = form.elements, edits = { nick: f.nick.value, role: f.role.value, option: f.option.value, soul: f.soul.value,
          folders: f.folders.value.split("\n").map((x) => x.trim()).filter(Boolean), homelab: f.homelab.checked };
        for (const k of ["task_tokens", "task_minutes", "month_tokens"]) edits[k] = Number(f[k].value);
        try {
          await api(`/api/pm/hires/${h.id}/approve`, { method: "POST", body: { enable_now: f.enable_now.checked, edits } });
          dlg.close(); toast("Hired"); load(); pollState();
        } catch (ex) { form.querySelector(".error").textContent = ex.message; }
      };
      dlg.showModal();
    }
    const loadCalls = async (id) => {
      try { calls.set(id, await api(`/api/pm/tasks/${id}/calls`)); }
      catch (ex) { toast(ex.message, 6000); return; }
      const box = document.querySelector(`[data-task="${id}"] .tm-calls`);
      const next = callsHtml(calls.get(id));
      if (!box || box.dataset.drawn === next) return;
      box.innerHTML = next;
      box.dataset.drawn = next;
      const t = openId === id && data.tasks.tasks.find((x) => x.id === id);
      if (t) panelDrawn = detail(t, Object.fromEntries(data.agents.agents.map((a) => [a.id, a])));   // already on screen: don't rebuild the panel for it
    };
    const projectName = (id) => (state.projects || []).find((p) => p.id === id)?.name || "";
    const inView = (x) => {
      const want = embed ? embed.project : only === "" ? undefined : only === "none" ? null : Number(only);
      return want === undefined || (x.project ?? null) === want;
    };
    async function load() {
      if (document.querySelector(".work select:focus, .work input:focus")) return;   // don't redraw under someone's hands
      let tasks, agents, backlog;
      try { [tasks, agents, { backlog }, hireData, { request: deployReq }] = await Promise.all([api(`/api/pm/tasks?limit=${embed ? 1000 : 100}`), api("/api/pm/agents"), api("/api/pm/backlog"), api("/api/pm/hires"), api("/api/pm/deploy-request")]); }
      catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (wanted && !tasks.tasks.some((t) => t.id === wanted)) {
        try { tasks.tasks.push(await api(`/api/pm/tasks/${wanted}`)); } catch { /* no such task */ }
      }
      if (disposed) return;
      data = { tasks, agents, backlog };
      draw();
      if (wanted && !found && tasks.tasks.some((t) => t.id === wanted)) { found = true; show(wanted); }
    }
    const who = (by, t) => by[t.agent] || { nick: t.agent, role: "", color: "#6b6a65" };
    const canRetry = (t) => t.mode !== "script" && (["failed", "needs_you", "cancelled"].includes(t.status) || (t.unreported && !["merged", "discarded"].includes(t.merge))) && !data.tasks.tasks.some((x) => x.retry_of === t.id && OPEN.includes(x.status));
    const retryButton = (t, cls) => `<button type="button" class="btn small${cls}" data-act="retry">${t.status === "failed" ? "Retry" : "Resume"}</button>`;
    const badge = (t) => {
      if (t.status === "needs_ok") return ui.statusBadge("needs_ok");
      if (hasBranch(t) && !OPEN.includes(t.status)) return ui.statusBadge("needs", t.merge === "proposed" ? "Merge proposed" : "Not merged");
      const label = { running: "Working", queued: "Queued", waiting: t.after.length ? `After #${t.after.join(", #")}` : "Waiting",
        needs_you: "Needs you", done: "Done", failed: "Failed", cancelled: "Cancelled" }[t.status] || t.status;
      return ui.statusBadge(t.status, label);
    };
    const row = (t, by) => {
      const a = who(by, t);
      const primary = t.status === "needs_ok" ? `<button type="button" class="btn small" data-act="approve">Approve</button>`
        : hasBranch(t) && !OPEN.includes(t.status) ? `<button type="button" class="btn small" data-open="${t.id}">Review</button>`
        : canRetry(t) ? retryButton(t, "")
        : t.session && t.status === "running" ? `<a class="btn small ghost" href="#/t/${esc(t.session)}">Open tab</a>` : "";
      const sub = [a.nick, !embed && projectName(t.project), when(t.started || t.created)].filter(Boolean).join(" · ");
      return `<li class="tl-row" data-task="${t.id}"><button type="button" class="tl-main" data-open="${t.id}">${avatar(a, 28)}
          <span class="tl-text"><b>#${t.id} ${esc(t.title)}</b><span class="muted">${esc(sub)}${facts(t)}</span></span></button>
        <span class="tl-act">${badge(t)}${primary}</span></li>`;
    };
    const detail = (t, by) => {
      const a = who(by, t);
      const others = data.agents.agents.filter((o) => !o.is_pm && o.enabled);
      return `<div class="ib-panel" data-task="${t.id}">${badge(t)}
          <span class="muted">${esc(a.nick)}${a.role ? `, ${esc(a.role)}` : ""} · ${esc(when(t.started || t.created))}${projectName(t.project) ? ` · ${esc(projectName(t.project))}` : ""}${t.after.length ? ` · after #${t.after.join(", #")}` : ""}${t.retry_of ? ` · retry of <a href="#/tasks/${t.retry_of}">#${t.retry_of}</a>` : ""}${facts(t)}</span>
          ${t.result ? `<p class="tm-result open">${esc(t.result)}</p>` : ""}
          ${t.unreported ? `<p class="tm-note"><b>Ended without report: not verified</b></p>` : ""}
          ${t.attempts.map((x) => `<p class="tm-note">Moved on from ${esc(by[x.agent]?.nick || x.agent)}: ${esc(x.why)}</p>`).join("")}
          ${t.held ? `<p class="tm-note">Waiting: ${esc(t.held)}</p>` : ""}
          ${t.verdict ? `<p class="tm-note"><b>${t.verdict === "approve" ? "Approved" : "Wants changes"}</b></p>` : ""}
          ${t.review && !t.review_of ? `<p class="tm-note">${reviewText(t, by)}</p>` : ""}
          ${t.tests.length ? `<p class="tm-note muted">Reported by the worker:</p><ul class="tm-tests">${t.tests.map((x) => `<li class="${x.passed ? "ok" : "bad"}"><b>${x.passed ? "Passed" : "Failed"}</b> <code>${esc(x.command)}</code>${x.details ? ` ${esc(x.details)}` : ""}</li>`).join("")}</ul>` : ""}
          ${damageHtml(t, by)}
          ${checkHtml(t)}
          ${t.merge_note ? `<p class="tm-note ${t.merge === "merged" ? "muted" : ""}">${t.merge === "proposed" ? `${esc(t.manager === "pm" ? pmNick() : t.manager[0].toUpperCase() + t.manager.slice(1))} suggests merging: ` : ""}${esc(t.merge_note)}</p>` : ""}
          ${hasBranch(t) ? `<details class="tm-brief" data-diff${openDiff.has(t.id) ? " open" : ""}><summary>${t.files.length} file${t.files.length === 1 ? "" : "s"} on <code>${esc(t.branch)}</code></summary><pre class="tm-diff">${diffs.has(t.id) ? diffHtml(diffs.get(t.id)) : "Loading…"}</pre></details>` : ""}
          ${t.threads?.length ? `<p class="tm-note">Conversations: ${t.threads.map((i) => `<a href="#/conversations/${i}">#${i}</a>`).join(", ")}</p>` : ""}
          ${t.scheduled ? `<p class="tm-note"><a href="#/job/${esc(t.scheduled)}">Scheduled task ${esc(t.scheduled)}</a>${t.mode === "script" ? " (latest run)" : ""}</p>` : ""}
          <div class="tm-task-actions">
            ${hasBranch(t) ? `${mergeButton(t)}<button class="btn small ghost" data-act="discard">Discard changes</button>` : ""}
            ${t.kind === "code" && !t.review && hasBranch(t) ? `<button class="btn small ghost" data-act="review">Have it reviewed</button>` : ""}
            ${t.kind === "code" && OPEN.includes(t.status) ? `<label class="check"><input type="checkbox" data-review${t.review ? " checked" : ""}> Review when done</label>` : ""}
            ${t.session ? `<a class="btn small ghost" href="#/t/${esc(t.session)}">Open tab</a>` : ""}
            ${t.status === "needs_ok" ? `<button class="btn small" data-act="approve">Approve</button>
              <select data-pick aria-label="Give it to someone else"><option value="">or give it to…</option>${others.filter((o) => o.id !== t.agent && !o.release && !!o.operator === !!t.operator).map((o) => `<option value="${esc(o.id)}">${esc(o.nick)} (${esc(o.role)})</option>`).join("")}</select>` : ""}
            ${canRetry(t) ? retryButton(t, " ghost") : ""}
            ${t.mode !== "script" && OPEN.includes(t.status) ? `<button class="btn small ghost" data-act="cancel">Cancel</button>` : ""}
          </div>
          ${t.started && t.mode !== "script" ? `<details class="tm-brief" data-calls${openCalls.has(t.id) ? " open" : ""}><summary>Tool calls</summary><div class="tm-calls">${calls.has(t.id) ? callsHtml(calls.get(t.id)) : "Loading…"}</div></details>` : ""}
          <details class="tm-brief" data-goal${closedGoal.has(t.id) ? "" : " open"}><summary>Goal</summary>${t.why ? `<p class="tm-note">Why ${esc(a.nick)}: ${esc(t.why)}</p>` : ""}${t.risk ? `<p class="tm-note">Before you approve: ${esc(t.risk)}</p>` : ""}<pre>${esc(t.brief)}</pre>${t.criteria.length ? `<b>Done when</b><ul>${t.criteria.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}<span class="muted">${esc(t.cwd)}</span></details>
        </div>`;
    };
    const backlogProject = () => picked !== undefined ? picked : embed ? embed.project : Number(only) || null;
    function draw() {
      const { tasks, agents, backlog } = data;
      const by = Object.fromEntries(agents.agents.map((a) => [a.id, a]));
      const all = tasks.tasks.filter(inView), items = backlog.filter(inView);
      const groups = [["In progress", (t) => ["running", "queued", "needs_you"].includes(t.status)],
        ["Waiting", (t) => ["needs_ok", "waiting"].includes(t.status)],
        ["Not merged yet", (t) => !OPEN.includes(t.status) && hasBranch(t)],
        ["Finished", (t) => !hasBranch(t) && ["done", "failed", "cancelled"].includes(t.status)]];
      const html = groups.map(([label, fn]) => {
        const list = all.filter(fn);
        return list.length ? `<section class="ag-card"><h2>${label} <span class="muted">${list.length}</span></h2><ul class="tl-list">${list.map((t) => row(t, by)).join("")}</ul></section>` : "";
      }).join("");
      const pending = embed ? [] : hireData.hires.filter((h) => h.status === "owner" || h.status === "review");
      const hireCard = pending.length ? `<section class="ag-card" id="tm-hires"><h2>Hire requests <span class="muted">${pending.length}</span></h2><ul class="tm-tasks">${pending.map(hireRow).join("")}</ul></section>` : "";
      const draft = document.querySelector("#tm-backlog input")?.value || "";
      const mergeable = tasks.tasks.filter((t) => t.merge === "proposed" && hasBranch(t)).length > 1;
      const bar = embed ? "" : `${tasks.paused ? `<section class="ag-card tm-limits"><b>Paused. New tasks wait.</b><button class="btn small" data-act="resume">Resume</button></section>` : ""}
        ${mergeable ? `<div><button class="btn small" data-act="merge-all">Merge all proposed</button></div>` : ""}`;
      const into = backlogProject();
      const next = `${bar}
        ${!embed && deployReq ? deployCard(deployReq) : ""}
        ${hireCard}
        ${html || ui.emptyState({ title: "No tasks here yet", body: embed ? "Tasks appear here when they belong to this project: through a milestone of its goals, or by running in its folder."
          : "Work the project manager hands to the team shows up here.", action: `<a class="btn small" href="#/pm">Message the project manager</a>` })}
        <section class="ag-card"><h2>Backlog <span class="muted">${items.length}</span></h2>
          ${items.length ? "" : `<p class="muted">Ideas not handed out yet. Add one below.</p>`}
          <ul class="tm-backlog">${items.map((x) => `<li><span>${esc(x.text)}${!embed && projectName(x.project) ? ` <span class="muted">${esc(projectName(x.project))}</span>` : ""}</span><button class="btn small ghost" data-act="unlist" data-item="${x.id}">Remove</button></li>`).join("")}</ul>
          <form class="tm-form" id="tm-backlog"><input name="text" maxlength="2000" required placeholder="Something for later" aria-label="New backlog item" value="${esc(draft)}">
            <div class="tm-actions"><select name="project" aria-label="Project of the new item">${window.sidus.projectOptions?.(into) || ""}</select><button class="btn small" type="submit">Add</button></div></form></section>`;
      const box = document.getElementById("tm");
      if (next !== drawn) {
        const at = document.activeElement?.closest?.("#tm [data-task] button");
        const focus = at && `[data-task="${at.closest("[data-task]").dataset.task}"] ${at.dataset.act ? `[data-act="${at.dataset.act}"]` : ".tl-main"}`;
        box.innerHTML = drawn = next;
        if (focus) document.querySelector(focus)?.focus();
      }
      const filter = document.querySelector("#tm-only");
      if (filter) {
        filter.innerHTML = [["", "All projects"], ...(state.projects || []).map((p) => [String(p.id), p.name]), ["none", "No project"]]
          .map(([v, label]) => `<option value="${v}"${v === only ? " selected" : ""}>${esc(label)}</option>`).join("");
      }
      const max = document.querySelector("#tm-max");
      if (max) max.value = tasks.max_running;
      const stop = document.querySelector('#tm-menu [data-act="stop-all"]');
      if (stop) stop.hidden = !!tasks.paused;
      drawPanel(by);
    }
    function drawPanel(by) {
      if (openId === null) return;
      const t = data.tasks.tasks.find((x) => x.id === openId);
      if (!t) return panel.close();
      const next = detail(t, by || Object.fromEntries(data.agents.agents.map((a) => [a.id, a])));
      if (next === panelDrawn) { if (openCalls.has(openId)) loadCalls(openId); return; }
      const inside = panel.el.contains(document.activeElement) && document.activeElement;
      panel.open({ title: `#${t.id} ${t.title}`, body: panelDrawn = next });
      if (inside?.dataset?.act) panel.el.querySelector(`[data-act="${inside.dataset.act}"]`)?.focus();
      openCalls.forEach(loadCalls);
    }
    function show(id) {
      openId = id;
      panelDrawn = "";
      drawPanel();
      panel.el.querySelector(".ui-panel-close")?.focus();
    }
    async function mergeAll() {
      const { tasks: plan } = await api("/api/pm/merge-all");
      if (!plan.length) { toast("Nothing to merge"); return load(); }
      const dlg = document.querySelector("#dialog");
      const item = (t) => `<li><b>#${t.id} ${esc(t.title)}</b> <span class="muted">into ${esc(t.base_branch || "?")}</span>
        ${t.brings.length ? `<p class="tm-note">Also brings in the unmerged work of #${t.brings.join(", #")}, which isn't proposed.</p>` : ""}
        <p class="tm-note">${t.files.length} file${t.files.length === 1 ? "" : "s"}: ${t.files.map((f) => `<code>${esc(f.path)}</code>`).join(", ")}</p>
        ${t.tests.length ? `<ul class="tm-tests">${t.tests.map((x) => `<li class="${x.passed ? "ok" : "bad"}"><b>${x.passed ? "Passed" : "Failed"}</b> <code>${esc(x.command)}</code></li>`).join("")}</ul>` : `<p class="tm-note">No tests reported.</p>`}${checkHtml({ ...t, kind: "code" })}</li>`;
      dlg.innerHTML = `<form method="dialog"><h2>Merge ${plan.length} proposed</h2><p class="muted">In this order. It stops at the first conflict or error, and where Sidus runs tests also at the next merge into the same branch: its merge result has to be tested again first.</p>
        <ol class="tm-merge-list">${plan.map(item).join("")}</ol>
        <div class="dialog-actions"><button type="button" class="btn" data-close>Cancel</button><button type="button" class="btn primary" data-go>Merge all</button></div></form>`;
      const close = dlg.querySelector("[data-close]"), go = dlg.querySelector("[data-go]");
      close.onclick = () => dlg.close();
      go.onclick = async () => {
        go.disabled = close.disabled = true;
        try {
          const { results } = await api("/api/pm/merge-all", { method: "POST", body: { ids: plan.map((t) => t.id) } });
          const label = { merged: "Merged", failed: "Failed", not_merged: "Not merged" };
          dlg.querySelector("h2").textContent = `Merged ${results.filter((r) => r.status === "merged").length} of ${results.length}`;
          dlg.querySelector("p").remove();
          dlg.querySelector("ol").innerHTML = results.map((r) => `<li><b>${label[r.status]}</b>: #${r.id} ${esc(r.title)}<p class="tm-note">${esc(r.detail || "")}</p></li>`).join("");
          go.remove();
          close.textContent = "Close";
        } catch (ex) { toast(ex.message, 8000); dlg.close(); }
        close.disabled = false;
        load(); pollState();
      };
      dlg.showModal();
    }
    const onClick = async (e) => {
      const menu = document.querySelector("#tm-menu");
      if (menu?.open && !e.target.closest("#tm-menu")) menu.open = false;
      const opener = e.target.closest("[data-open]");
      if (opener) return show(Number(opener.dataset.open));
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      const id = b.closest("[data-task]")?.dataset.task, act = b.dataset.act;
      if (menu) menu.open = false;
      if (act === "stop-all" && !(await confirmAsk("Cancel every open task and close the workers' tabs? Their changes so far stay on their branches. What an operator already changed on this machine stays changed.", { title: "Stop all tasks", confirmLabel: "Stop all", danger: true }))) return;
      if (act === "discard" && !(await confirmAsk(`Delete the changes of task #${id}? This can't be undone.`, { title: "Discard changes", confirmLabel: "Delete", danger: true }))) return;
      if (act.startsWith("deploy-")) {
        b.disabled = true;
        const path = act.slice(7);
        try {
          await api(`/api/pm/deploy-request/${deployReq.id}/${path}`, { method: "POST" });
          toast(path === "approve" ? "Deploying. Sidus restarts in a moment." : "Dismissed", 6000);
          await load(); pollState();
        } catch (ex) { toast(ex.message, 8000); load(); }
        return;
      }
      if (act.startsWith("hire-")) {
        const h = hireData.hires.find((x) => x.id === Number(b.closest("[data-hire]").dataset.hire));
        if (act === "hire-edit") return editHire(h);
        let path = "approve", body = { enable_now: enableNow.has(h.id) };
        if (act === "hire-decline") {
          const reason = prompt(`Decline the hire request for ${h.role}? Reason (optional):`);
          if (reason === null) return;
          path = "decline"; body = { reason };
        }
        b.disabled = true;
        try { await api(`/api/pm/hires/${h.id}/${path}`, { method: "POST", body }); toast(path === "approve" ? "Hired" : "Declined"); await load(); pollState(); }
        catch (ex) { toast(ex.message, 8000); b.disabled = false; }
        return;
      }
      if (act === "merge-all") { try { await mergeAll(); } catch (ex) { toast(ex.message, 8000); } return; }
      b.disabled = true;
      try {
        if (b.dataset.act === "approve") await api(`/api/pm/tasks/${id}/approve`, { method: "POST", body: {} });
        if (b.dataset.act === "cancel") await api(`/api/pm/tasks/${id}/cancel`, { method: "POST" });
        if (act === "merge" || act === "discard") { await api(`/api/pm/tasks/${id}/${act}`, { method: "POST" }); toast(act === "merge" ? "Merged" : "Discarded"); }
        if (act === "test-again") await api(`/api/pm/tasks/${id}/test-again`, { method: "POST" });
        if (act === "retry") { const r = await api(`/api/pm/tasks/${id}/retry`, { method: "POST" }); toast(`Started again as #${r.id}`); }
        if (act === "unlist") await api(`/api/pm/backlog/${b.dataset.item}`, { method: "DELETE" });
        if (act === "review") await api(`/api/pm/tasks/${id}/review`, { method: "POST", body: { on: true } });
        if (act === "stop-all") { const r = await api("/api/pm/stop-all", { method: "POST" }); toast(`Stopped ${r.stopped} task${r.stopped === 1 ? "" : "s"}`); }
        if (act === "resume") await api("/api/pm/limits", { method: "PUT", body: { paused: false } });
        await load(); pollState();
        b.disabled = false;   // the menu button is not redrawn
      } catch (ex) { toast(ex.message, 8000); b.disabled = false; if (act === "merge") load(); }
    };
    const onToggle = async (e) => {
      const el = e.target, id = Number(el.closest?.("[data-task]")?.dataset.task);
      if (!id) return;
      if (el.matches("[data-calls]")) {
        if (!el.open) openCalls.delete(id);
        else if (!openCalls.has(id)) { openCalls.add(id); loadCalls(id); }   // a redraw reopens it: load() refreshes those
        return;
      }
      if (el.matches("[data-goal]")) { el.open ? closedGoal.delete(id) : closedGoal.add(id); return; }
      if (!el.matches("[data-diff]")) return;
      el.open ? openDiff.add(id) : openDiff.delete(id);
      if (!el.open || diffs.has(id)) return;
      try { diffs.set(id, (await api(`/api/pm/tasks/${id}/diff`)).diff || "No changes."); }
      catch (ex) { toast(ex.message, 6000); return; }
      const pre = document.querySelector(`[data-task="${id}"] .tm-diff`);
      if (pre) pre.innerHTML = diffHtml(diffs.get(id));
    };
    const onChange = async (e) => {
      if (e.target.id === "tm-only") { only = e.target.value; picked = undefined; drawn = ""; e.target.blur(); if (data) draw(); return; }
      if (e.target.closest("#tm-backlog")) { if (e.target.name === "project") picked = Number(e.target.value) || null; return; }
      if (e.target.id === "tm-max") {
        const v = Number(e.target.value);
        e.target.blur();
        try { await api("/api/pm/limits", { method: "PUT", body: { max_running: v } }); toast("Saved"); } catch (ex) { toast(ex.message, 6000); }
        return;
      }
      if (e.target.matches("[data-enable]")) {
        const id = Number(e.target.closest("[data-hire]").dataset.hire);
        e.target.checked ? enableNow.add(id) : enableNow.delete(id);
        e.target.blur();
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
    page().addEventListener("submit", async (e) => {
      if (e.target.id !== "tm-backlog") return;
      e.preventDefault();
      const input = e.target.elements.text;
      try { await api("/api/pm/backlog", { method: "POST", body: { text: input.value, project_id: backlogProject() } }); input.value = ""; input.blur(); await load(); }
      catch (ex) { toast(ex.message, 6000); }
    });
    page().addEventListener("click", onClick);
    page().addEventListener("change", onChange);
    page().addEventListener("toggle", onToggle, true);
    page().addEventListener("keydown", (e) => { const m = document.querySelector("#tm-menu"); if (e.key === "Escape" && m?.open) { m.open = false; m.querySelector("summary").focus(); } });
    load();
    const timer = setInterval(() => !document.hidden && load(), 5000);
    // Projects can arrive after the first draw.
    const onSessions = () => { if (data && !document.querySelector(".work select:focus, .work input:focus")) draw(); };
    return { onSessions, dispose() { disposed = true; clearInterval(timer); } };
  }

  /* ---------------- #/team/tools ---------------- */
  function toolsView() {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page ag-host" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const used = (ts) => (ts ? when(ts) : "not recorded");
    const row = (label, value, why, denied) => `<div class="tm-access"><b>${label}</b><div><span class="tm-chip${denied ? " tm-failed" : ""}">${esc(value)}</span><p class="muted tm-note">${esc(why)}</p></div></div>`;
    const mcpTool = (t) => `<li${t.when.length ? "" : ' class="no"'}><code>${esc(t.name)}</code>
      <span class="muted">${esc(t.when.length ? t.when.join(", ") : "")}${t.denied ? `${t.when.length ? " · " : ""}<span class="tm-denied">denied by owner</span>` : ""}</span>
      <span class="muted">Last used: ${esc(used(t.last))}</span></li>`;
    async function load() {
      let data;
      try { data = await api("/api/pm/tools"); }
      catch (e) { if (!disposed) document.getElementById("tm").innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (disposed) return;
      document.getElementById("tm").innerHTML = `<div class="ag-back"><a href="#/team">← Team</a></div>
        <div class="page-head"><h1>Tools</h1><p class="muted ag-sub">What each agent can use, and why. Read-only. Last use comes from the tool-call log: <b>Claude workers only</b>.</p></div>
        ${data.agents.map((a) => `<section class="ag-card tm-tool-agent"><h2><a class="tm-head" href="#/team/${esc(a.id)}">${avatar(a, 28)}<span class="tm-name"><b>${esc(a.nick)}</b><span>${esc(a.role)}${a.enabled ? "" : " · turned off"}</span></span></a></h2>
          ${row("CLI", a.cli.name, a.cli.why)}
          ${row("SSH", a.ssh.access, a.ssh.why, a.ssh.denied)}
          ${row("Operator", a.operator.access ? "yes" : "no", a.operator.why)}
          <div class="tm-access"><b>MCP</b><ul class="tm-mcp">${a.mcp.map(mcpTool).join("")}</ul></div></section>`).join("")}
        <section class="ag-card"><h2>Last use by tool</h2><p class="muted tm-note">Claude workers only. The project manager's chat and other platforms aren't logged.</p>
          <ul class="tm-mcp">${data.tools.map((t) => `<li><code>${esc(t.name)}</code><span class="muted">${t.mcp ? "Sidus MCP" : "Other"}</span><span class="muted">${t.last ? `${esc(when(t.last.ts))} · ${esc(t.last.agent)}` : "not recorded"}</span></li>`).join("")}</ul></section>`;
    }
    load();
    return { dispose() { disposed = true; } };
  }

  /* ---------------- #/team/changes ---------------- */
  function changesView() {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page ag-host" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const root = document.getElementById("tm");
    const ACTION = { add: "Added", retire: "Turned off", restore: "Turned on", change_role: "Changed the role of", move: "Moved a task to", tailor: "Tailored", tailor_on: "Tailored and turned on" };
    const FIELD = { enabled: "Turned on", role: "Role", role_note: "Role note", agent: "Worker", approved: "Your approval", nick: "Name", strengths: "Strengths", soul: "SOUL.md" };
    async function load() {
      let data;
      try { data = await api("/api/pm/team-changes"); }
      catch (e) { if (!disposed) root.innerHTML = `<p>${esc(e.message)}</p>`; return; }
      if (disposed) return;
      const nick = (id) => data.agents[id] || id;
      const value = (k, v) => (k === "enabled" ? (v ? "yes" : "no") : k === "agent" ? nick(v) : k === "approved" ? (v ? when(v) : "none") : v || "none");
      const what = (c) => (c.undoes ? `Undid change #${c.undoes}: ${nick(c.agent)}` : `${ACTION[c.action] || c.action} ${nick(c.agent)}`);
      const row = (c) => `<li class="tm-task">
        <div class="tm-task-main"><b>${esc(what(c))}</b><span class="muted">#${c.id} · ${c.by === "pm" ? esc(state.pm?.agent?.nick || "The project manager") : "You"} · ${esc(when(c.at))}${c.task ? ` · <a href="#/tasks/${c.task}">Task #${c.task}</a>` : ""}</span></div>
        <p class="tm-note"><b>Reason:</b> ${esc(c.why)}</p>
        ${Object.keys(c.after).map((k) => `<p class="tm-note"><b>${esc(FIELD[k] || k)}:</b> ${esc(value(k, c.before[k]))} → ${esc(value(k, c.after[k]))}</p>`).join("")}
        ${c.undone_by ? `<p class="tm-note muted">Undone by change #${c.undone_by}.</p>` : (data.on && !c.undoes_action?.startsWith("tailor")) || c.action.startsWith("tailor") ? `<div class="tm-task-actions"><button class="btn small ghost" data-undo="${c.id}">Undo</button></div>` : ""}</li>`;
      root.innerHTML = `<div class="ag-back"><a href="#/team">← Team</a></div>
        <div class="page-head"><h1>Changes</h1><p class="muted ag-sub">The last 100 changes the project manager made to its team, and what was undone. Undoing an added worker turns it off.${data.on ? "" : " To undo one, turn on “Project manager changes its team” in Settings > Automation."}</p></div>
        <section class="ag-card">${data.changes.length ? `<ul class="tm-tasks">${data.changes.map(row).join("")}</ul>` : `<p class="muted">No changes yet.</p>`}</section>`;
    }
    root.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-undo]");
      if (!b) return;
      b.disabled = true;
      try { await api(`/api/pm/team-changes/${b.dataset.undo}/undo`, { method: "POST" }); toast("Undone"); }
      catch (ex) { toast(ex.message, 8000); }
      load();
    });
    load();
    return { dispose() { disposed = true; } };
  }

  /* ---------------- #/team/templates ---------------- */
  function templatesView() {
    setMain(`${topbar("Team")}<div class="scroll"><div class="page tm-page ag-host" id="tm"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const root = document.getElementById("tm");
    const back = `<div class="ag-back"><a href="#/team">← Team</a></div>`;
    const again = `<p class="tm-note"><a href="#/welcome/work">Run the setup questions again</a></p>`;
    const noted = (x) => `<b>${esc(x.title)}</b>${x.note ? `<br><span class="muted">${esc(x.note)}</span>` : ""}`;
    async function load() {
      let data;
      try { data = await api("/api/pm/templates"); }
      catch (e) { if (!disposed) root.innerHTML = `${back}<p>${esc(e.message)}</p>${again}`; return; }
      if (disposed) return;
      const w = data.worker;
      const active = new Map(data.applications.filter((x) => !x.undone).map((x) => [x.template, x]));
      const card = (t) => {
        const app = active.get(t.id);
        return `<section class="ag-card tm-tool-agent"><h2>${esc(t.name)}</h2><p class="tm-note">${esc(t.summary)}</p>
          <details><summary>${app ? "What the template holds" : "What Apply adds"}</summary>
            ${t.goals.map((g) => `<p class="tm-note">Goal: ${noted(g)}</p><ol class="tm-note">${g.milestones.map((m) => `<li>${noted(m)}</li>`).join("")}</ol>`).join("")}
            <p class="tm-note">Workers, turned off (${esc(w.model)}, no homelab access, ${Number(w.task_tokens).toLocaleString()} tokens and ${Number(w.task_minutes)} minutes a task, ${Number(w.month_tokens).toLocaleString()} tokens a month):</p>
            <ul class="tm-note">${t.workers.map((x) => `<li><b>${esc(x.nick)}</b> · ${esc(x.role)}<br><span class="muted">${esc(x.strengths)}</span></li>`).join("")}</ul></details>
          <div class="tm-actions">${app ? `<span class="muted">Applied ${esc(when(app.at))}</span><button class="btn small ghost" data-undo="${Number(app.id)}">Undo</button>`
            : `<button class="btn small" data-apply="${esc(t.id)}">Apply</button>`}</div></section>`;
      };
      const items = (title, list) => (list.length ? `<p class="tm-note"><b>${title}:</b></p><ul class="tm-note">${list.map((i) => `<li>${esc(i.kind)} ${esc(i.name)}${i.why ? `: ${esc(i.why)}` : ""}</li>`).join("")}</ul>` : "");
      const undone = data.applications.filter((x) => x.undone);
      root.innerHTML = `${back}<div class="page-head"><h1>Templates</h1><p class="muted ag-sub">Apply adds goals with milestones, and workers that are turned off. It adds no tasks or schedules and changes no settings.${data.planning ? "" : " Applying needs Planning: turn it on in Settings > Automation."}</p>${again}</div>
        ${data.templates.map(card).join("")}
        ${undone.length ? `<section class="ag-card tm-tool-agent"><h2>Undone</h2>${undone.map((x) => `<div><p class="tm-note"><b>${esc(x.name)}</b> <span class="muted">${esc(when(x.undone))} · ${x.result.removed.length} removed, ${x.result.kept.length} kept</span></p>
          ${items("Kept", x.result.kept)}${items("Already gone", x.result.gone)}</div>`).join("")}</section>` : ""}`;
    }
    root.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-apply], [data-undo]");
      if (!b) return;
      const { apply, undo } = b.dataset;
      b.disabled = true;
      try {
        await api(apply ? `/api/pm/templates/${encodeURIComponent(apply)}/apply` : `/api/pm/template-applications/${undo}/undo`, { method: "POST" });
        toast(apply ? "Applied" : "Undone");
      } catch (ex) { toast(ex.message, 8000); }
      load();
    });
    load();
    return { dispose() { disposed = true; } };
  }

  window.sidus.registerRoute(/^#\/team\/?$/, () => teamView());
  window.sidus.registerRoute(/^#\/team\/tools$/, () => toolsView());
  window.sidus.registerRoute(/^#\/team\/changes$/, () => changesView());
  window.sidus.registerRoute(/^#\/team\/templates$/, () => templatesView());
  window.sidus.registerRoute(/^#\/team\/([a-z0-9-]+)$/, (m) => agentView(m[1]));
  window.sidus.tasksView = tasksView;
  window.sidus.registerRoute(/^#\/tasks\/?$/, () => tasksView());
  window.sidus.registerRoute(/^#\/tasks\/(\d+)$/, (m) => tasksView(Number(m[1])));
})();
