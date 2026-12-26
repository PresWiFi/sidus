/* Scheduled tasks: the lists on the Team pages (team.js), the New/Edit dialog, and a task's own page with its runs.
   Reads /api/agents; polls only while a page is open and visible. */
(() => {
  const { api, esc, toast, fmt, topbar, setMain, viewHref, ui } = window.sidus;
  const confirmAsk = (msg, opts) => (ui ? ui.confirm(msg, opts) : Promise.resolve(confirm(msg)));

  const STATE_TEXT = { running: "Running", ok: "OK", failed: "Failing", paused: "Paused", blocked: "Blocked", new: "Not run yet" };
  const RUN_TEXT = { running: "Running", ok: "OK", failed: "Failed", lost: "Lost", blocked: "Blocked" };
  const LEVEL_TEXT = { info: "Info", done: "Done", attention: "Needs you", error: "Error", reply: "You" };
  const WAKE_TEXT = { started: "started to read it", running: "is running and reads it on its next step", queued: "reads it on its next run", continuing: "continues with your answer" };

  /* A reply box (under a question) or a message box (on an agent's page). Drafts survive the 10 s refresh. */
  const replyForm = (key, agent, placeholder) => `<form class="ag-replybox" data-reply="${esc(key)}" data-to="${esc(agent)}">
    <textarea rows="2" maxlength="4000" placeholder="${esc(placeholder)}" aria-label="${esc(placeholder)}"></textarea>
    <div class="ag-replybox-foot"><span class="muted">Ctrl+Enter to send</span><button class="btn small" type="submit">Send</button></div></form>`;

  function dur(a, b) {
    if (!a) return "";
    const s = Math.max(0, (b || Date.now() / 1000) - a);
    if (s < 10) return `${s.toFixed(1)} s`;
    if (s < 60) return `${Math.round(s)} s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }
  function inTime(ts) {
    if (!ts) return "";
    const s = ts - Date.now() / 1000;
    if (s < 60) return "in <1m";
    if (s < 3600) return `in ${Math.round(s / 60)}m`;
    if (s < 86400) return `in ${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`;
    return new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" });
  }
  const stamp = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
  const agentHref = (name) => `#/job/${encodeURIComponent(name)}`;
  const ownerHref = (owner) => (owner ? `#/team/${encodeURIComponent(owner)}` : "#/team");
  const safeLink = (link) => {
    if (!link) return "";
    if (/^https?:\/\//i.test(link)) return `<a href="${esc(link)}" target="_blank" rel="noopener">Open ↗</a>`;
    if (link.startsWith("/")) return `<a href="${esc(viewHref(link))}">Open</a>`;
    return "";
  };
  const pill = (level) => (ui ? ui.statusBadge(level, LEVEL_TEXT[level] || level) : `<span class="ag-pill ag-${esc(level)}">${esc(LEVEL_TEXT[level] || level)}</span>`);
  const runPill = (status) => (ui ? ui.statusBadge(status, RUN_TEXT[status] || status) : `<span class="ag-pill ag-run-${esc(status)}">${esc(RUN_TEXT[status] || status)}</span>`);

  function lastRunText(a) {
    if (a.running) return `<span class="ag-ok">Running</span> <span class="muted">for ${esc(dur(a.running.started))}</span>`;
    const r = a.last_run;
    if (!r) return `<span class="muted">No runs yet</span>`;
    const exit = r.status === "failed" ? ` (exit ${r.exit_code})` : "";
    return `${runPill(r.status)} <span class="muted">${esc(fmt.ago(r.ended || r.started))} · ${esc(dur(r.started, r.ended))}${esc(exit)}</span>`;
  }

  function scheduleText(a) {
    if (a.paused) {
      const skipped = a.skipped ? ` · skipped ${a.skipped}` : "";
      return `<span class="muted">Paused${esc(skipped)}</span>`;
    }
    if (!a.schedule) return `<span class="muted" title="No crontab line runs sidus-run ${esc(a.name)}">Not scheduled</span>`;
    const next = a.schedule.next_run ? ` · next ${inTime(a.schedule.next_run)}` : "";
    return `${esc(a.schedule.summary)}<span class="muted">${esc(next)}</span>`;
  }

  function actions(a) {
    return `<div class="ag-actions">
      <button class="btn small" data-aa="run" ${a.running ? "disabled" : ""} title="Start it now, outside its schedule">Run now</button>
      <button class="btn small ghost" data-aa="${a.paused ? "resume" : "pause"}">${a.paused ? "Resume" : "Pause"}</button></div>`;
  }

  function needsList(items, { showAgent = true } = {}) {
    if (!items.length) return "";
    return `<ul class="ag-needs">${items.map((i) => {
      if (i.kind === "failing") {
        const what = i.status === "lost" ? "stopped without finishing" : `failed (exit ${i.exit_code})`;
        const times = i.count > 1 ? `, ${i.count} runs in a row` : "";
        return `<li data-agent="${esc(i.agent)}">${pill("error")}
          <span class="ag-needs-text">${showAgent ? `<a href="${agentHref(i.agent)}"><b>${esc(i.agent)}</b></a> ` : ""}${esc(what + times)}</span>
          <span class="muted">${esc(fmt.ago(i.ts))}</span>
          <span class="ag-needs-act"><a href="${agentHref(i.agent)}?run=${i.run_id}">View run</a></span></li>`;
      }
      return `<li data-event="${i.id}" data-agent="${esc(i.agent)}"${i.reply ? ` class="ag-ask"` : ""}>${pill(i.level)}
        <span class="ag-needs-text">${showAgent ? `<a href="${agentHref(i.agent)}"><b>${esc(i.agent)}</b></a> ` : ""}${esc(i.text)}</span>
        <span class="muted">${esc(fmt.ago(i.ts))}</span>
        <span class="ag-needs-act">${safeLink(i.link)}${i.run_id ? ` <a href="${agentHref(i.agent)}?run=${i.run_id}">Run</a>` : ""}
          <button class="btn small ghost" data-aa="dismiss">Dismiss</button></span>
        ${i.reply ? replyForm(`e${i.id}`, i.agent, `Reply to ${i.agent}…`) : ""}</li>`;
    }).join("")}</ul>`;
  }

  function activityList(items, { showAgent = true } = {}) {
    if (!items.length) return `<p class="empty">Nothing yet. Events appear here when agents report them, and failed runs show up too.</p>`;
    let day = "";
    return `<ol class="ag-feed">${items.map((i) => {
      const d = new Date(i.ts * 1000).toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
      const head = d !== day ? `<li class="ag-day">${esc((day = d))}</li>` : "";
      const time = new Date(i.ts * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
      const who = showAgent ? `<a class="ag-who" href="${agentHref(i.agent)}">${esc(i.agent)}</a>` : "";
      if (i.kind === "reply") {
        const what = i.event_id ? "Replied" : "Message";
        return `${head}<li class="ag-item ag-mine"><span class="ag-time">${esc(time)}</span>${pill("reply")}${who}
          <span class="ag-text"><span class="muted">${what}${i.taken ? "" : " · not read yet"}:</span> ${esc(i.text)}</span></li>`;
      }
      if (i.kind === "run") {
        const r = i.run;
        const what = r.status === "lost" ? "Run stopped without finishing" : `Run failed (exit ${r.exit_code}) after ${dur(r.started, r.ended)}`;
        return `${head}<li class="ag-item"><span class="ag-time">${esc(time)}</span>${pill("error")}${who}
          <span class="ag-text">${esc(what)} · <a href="${agentHref(i.agent)}?run=${r.id}">output</a></span></li>`;
      }
      return `${head}<li class="ag-item${i.dismissed ? " ag-dismissed" : ""}"><span class="ag-time">${esc(time)}</span>${pill(i.level)}${who}
        <span class="ag-text">${esc(i.text)} ${safeLink(i.link)}</span></li>`;
    }).join("")}</ol>`;
  }

  /* ---------------- parts for the Team pages ---------------- */

  /* One scheduled task, with what it is asking and its buttons. */
  function jobRow(a, needs) {
    const ev = a.last_event;
    const mine = needs.filter((i) => i.agent === a.name);
    return `<div class="sj" data-agent="${esc(a.name)}">
      <div class="sj-head"><a class="ag-name" href="${agentHref(a.name)}"><span class="ag-dot ag-state-${esc(a.state)}" title="${esc(STATE_TEXT[a.state])}"></span><b>${esc(a.title)}</b></a>
        <span class="sj-tag">${a.mode === "agent" ? "Agent" : "Script"}</span>${a.group ? `<span class="muted">${esc(a.group)}</span>` : ""}</div>
      <div class="sj-facts"><span>${scheduleText(a)}</span><span>${lastRunText(a)}</span>
        <span class="muted">${a.runs_24h} run${a.runs_24h === 1 ? "" : "s"} today${a.failed_24h ? ` · <span class="ag-bad">${a.failed_24h} failed</span>` : ""}</span></div>
      <div class="sj-event">${ev && mine.some((i) => i.id === ev.id || i.text === ev.text) ? "" : ev ? `${ev.level !== "info" ? pill(ev.level) : ""}<span title="${esc(stamp(ev.ts))}">${esc(ev.text)}</span>` : `<span class="dim">No events reported</span>`}</div>
      ${mine.length ? `<div class="sj-needs"><b>Needs you</b>${needsList(mine, { showAgent: false })}</div>` : ""}
      <div class="sj-actions">${actions(a).replace(/^<div class="ag-actions">|<\/div>$/g, "")}<button class="btn small ghost" data-aa="edit">Edit</button></div></div>`;
  }

  const ownedBy = (data, owner) => data.agents.filter((a) => a.owner === owner);
  function jobList(data, owner) {
    const list = ownedBy(data, owner).sort((a, b) => a.group.localeCompare(b.group) || a.title.localeCompare(b.title));
    return `<div class="sj-list"><div class="sj-title"><h2>Scheduled tasks</h2>
        <button class="btn small ghost" data-aa="new" data-owner="${esc(owner)}">New</button></div>
      ${list.map((a) => jobRow(a, data.needs)).join("") || `<p class="dim">None</p>`}</div>`;
  }

  const picks = new Map();   // job -> owner chosen but not confirmed yet; kept across redraws

  /* Jobs with no owner, and the owners suggested for migrated ones. */
  function unassigned(data, team) {
    const list = ownedBy(data, "");
    if (!list.length) return "";
    team = team.filter((m) => !m.operator);
    const chosen = (a) => (team.some((m) => m.id === picks.get(a.name)) ? picks.get(a.name) : a.suggested);
    const pick = (a) => `<div class="sj-confirm" data-agent="${esc(a.name)}"><span>Suggested owner for <b>${esc(a.title)}</b>:</span>
      <select aria-label="Owner for ${esc(a.title)}">${team.map((m) => `<option value="${esc(m.id)}"${m.id === chosen(a) ? " selected" : ""}>${esc(m.nick)} (${esc(m.role)})</option>`).join("")}</select>
      <button class="btn small" data-aa="confirm">Confirm</button><button class="btn small ghost" data-aa="decline">Leave unassigned</button></div>`;
    const ask = list.filter((a) => a.suggested);
    return `<section class="ag-card"><h2>Unassigned <span class="muted">${list.length}</span></h2>
      ${ask.length ? `<div class="sj-asks"><p class="muted">These jobs were already there. Say who they belong to. Their crontab lines and history don't change.</p>${ask.map(pick).join("")}</div>` : ""}
      <div class="sj-list">${list.map((a) => jobRow(a, data.needs)).join("")}</div></section>`;
  }

  /* Everything that needs you, across all scheduled tasks. */
  function allNeeds(data) {
    if (!data.needs.length) return "";
    return `<section class="ag-card ag-needs-card"><h2>Needs you <span class="muted">${data.needs.length}</span>
      <button class="btn small ghost" data-aa="dismiss-all"${data.needs.some((i) => i.kind === "event") ? "" : " hidden"}>Dismiss all</button></h2>
      ${needsList(data.needs.map((i) => ({ ...i, reply: 0 })))}
      ${data.needs.some((i) => i.reply) ? `<p class="muted">Reply boxes are under each task below.</p>` : ""}</section>`;
  }

  function extras(data) {
    const { other_jobs: other, setup, agents } = data;
    const mine = other.filter((j) => j.source === "crontab"), system = other.filter((j) => j.source !== "crontab");
    return `${other.length ? `<details class="ag-card ag-other" data-k="other"><summary><h2>Other cron jobs <span class="muted">(${mine.length} in your crontab, not tracked)</span></h2></summary>
        <p class="muted">To track one, run it through <code>sidus-run</code>. Change its crontab line (<code>crontab -e</code>) to the suggested one; pick any short name.</p>
        ${otherJobs(mine, true)}${system.length ? `<h3>System jobs (/etc/crontab, /etc/cron.d)</h3>${otherJobs(system, false)}` : ""}</details>` : ""}
      ${agents.length && !setup.on_path ? setupNote(setup) : ""}`;
  }

  function otherJobs(jobs, suggest) {
    return jobs.map((j) => `<div class="ag-job"><div><b>${esc(j.summary)}</b> <span class="muted">${esc(j.source)}${j.user ? ` · ${esc(j.user)}` : ""}</span></div>
      <code class="ag-code">${esc(j.command)}</code>
      ${suggest ? `<div class="ag-suggest"><span class="muted">Suggested:</span> <code class="ag-code">${esc(j.suggest)}</code>
      <button class="btn small ghost" data-copy="${esc(j.suggest)}">Copy</button></div>` : ""}</div>`).join("");
  }

  const setupText = (setup) => `<p class="muted">Use the full path in crontab lines: cron's PATH is only <code>/usr/bin:/bin</code>. For a shorter, stable path (<code>/usr/local/bin/sidus-run</code>), run <code>python -m sidus install-sidus-run</code> once as root on this machine (the Proxmox install does this for you). Until then use <code>${esc(setup.shim)}</code>.</p>`;
  const setupNote = (setup) => `<section class="ag-card">${setupText(setup)}</section>`;

  /* Shared buttons: run now, pause/resume, dismiss, copy. `extra` handles page-specific ones; returns true if it did. */
  async function onAction(e, data, reload, extra) {
    const copy = e.target.closest("[data-copy]");
    if (copy) return window.sidus.copyWithToast(copy.dataset.copy);
    const b = e.target.closest("button[data-aa]");
    if (!b) return;
    const name = b.closest("[data-agent]")?.dataset.agent || data?.agent?.name;
    if (b.dataset.aa === "new" || b.dataset.aa === "edit") {
      return dialog(b.dataset.aa === "edit" ? name : null, b.dataset.owner || "", reload);
    }
    b.disabled = true;
    try {
      if (extra && (await extra(b))) return;
      const act = b.dataset.aa;
      if (act === "run") {
        await api(`/api/agents/a/${encodeURIComponent(name)}/run`, { method: "POST" });
        toast(`${name} started`);
        setTimeout(reload, 1200);
      } else if (act === "pause" || act === "resume") {
        await api(`/api/agents/a/${encodeURIComponent(name)}/pause`, { method: "POST", body: { paused: act === "pause" } });
        toast(act === "pause" ? `${name} paused: scheduled runs are skipped until you resume it` : `${name} resumed`, 4000);
      } else if (act === "dismiss") {
        const li = b.closest("[data-event]");
        await api(`/api/agents/events/${li.dataset.event}/dismiss`, { method: "POST" });
        li.remove();
      } else if (act === "confirm" || act === "decline") {
        const owner = act === "confirm" ? b.closest(".sj-confirm").querySelector("select").value : "";
        await api(`/api/agents/tasks/${encodeURIComponent(name)}/confirm`, { method: "POST", body: { owner } });
        picks.delete(name);
        b.blur();
      } else if (act === "dismiss-all") {
        await api("/api/agents/events/dismiss", { method: "POST", body: { agent: data?.agent?.name || "" } });
      }
      await reload();
      window.sidus.loadOverview();
    } catch (ex) { toast(ex.message, 6000); }
    finally { b.disabled = false; }
  }

  /* ---------------- New and Edit ---------------- */

  const DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  const two = (n) => String(n).padStart(2, "0");
  /* A cron expression as the dialog's fields. */
  function preset(expr) {
    let m;
    if (!expr) return { type: "none" };
    if ((m = expr.match(/^\*\/(\d+) \* \* \* \*$/))) return { type: "every", n: m[1] };
    if ((m = expr.match(/^(\d+) (\d+) \* \* (\*|[0-6])$/))) return { type: m[3] === "*" ? "daily" : "weekly", time: `${two(m[2])}:${two(m[1])}`, day: m[3] };
    return { type: "cron", expr };
  }
  function expression(f) {
    const type = f.stype.value;
    if (type === "none") return "";
    if (type === "every") return `*/${f.every.value} * * * *`;
    if (type === "cron") return f.cron.value.trim();
    const [h, m] = f.time.value.split(":").map(Number);
    return `${m} ${h} * * ${type === "weekly" ? f.day.value : "*"}`;
  }

  async function dialog(name, owner, reload) {
    let t, team;
    try {
      const [d, a] = await Promise.all([api("/api/agents"), api("/api/pm/agents")]);
      team = a.agents.filter((x) => !x.operator);   // an operator can't own one
      t = name ? d.agents.find((x) => x.name === name) : { title: "", group: "", owner, mode: "script", cron: "", brief: "", command_text: "", folder: "", kind: "read", minutes: 20, token_budget: 60000 };
    } catch (ex) { toast(ex.message, 6000); return true; }
    if (!t) return true;
    const s = preset(t.cron), dlg = document.querySelector("#dialog");
    const opt = (v, label, cur) => `<option value="${esc(v)}"${String(v) === String(cur) ? " selected" : ""}>${esc(label)}</option>`;
    dlg.innerHTML = `<form class="tm-form sj-form"><h2>${name ? "Edit" : "New"} scheduled task</h2>
      <div class="tm-row"><label>Name<input name="title" maxlength="200" required value="${esc(t.title)}"></label>
        <label>Group<input name="grp" maxlength="60" value="${esc(t.group)}"></label></div>
      <div class="tm-row"><label>Owner<select name="owner">${opt("", "Unassigned", t.owner)}${team.map((m) => opt(m.id, `${m.nick} (${m.role})`, t.owner)).join("")}</select></label>
        <label>Mode<select name="mode"${t.in_crontab ? " disabled" : ""}>${opt("script", "Script: runs a command, no model", t.mode)}${opt("agent", "Agent: the owner's model works from a brief", t.mode)}</select></label></div>
      ${t.in_crontab ? `<p class="muted tm-note">Cron starts this one (${esc(t.schedule.summary)}). Change its schedule or command with <code>crontab -e</code>.</p>` : `
      <div class="tm-row"><label>Schedule<select name="stype">${[["none", "Not scheduled"], ["every", "Every N minutes"], ["daily", "Daily"], ["weekly", "Weekly"], ["cron", "Cron expression"]].map(([v, l]) => opt(v, l, s.type)).join("")}</select></label>
        <label data-s="every">Minutes<input name="every" type="number" min="1" max="59" value="${esc(s.n || 15)}"></label>
        <label data-s="weekly">Day<select name="day">${DAY_NAMES.map((d, i) => opt(i, d, s.day)).join("")}</select></label>
        <label data-s="daily weekly">Time<input name="time" type="time" value="${esc(s.time || "08:00")}"></label>
        <label data-s="cron">Expression<input name="cron" value="${esc(s.expr || "")}" placeholder="0 8 * * 1-5"></label></div>
      <label data-m="script">Command<textarea name="command" rows="3" spellcheck="false">${esc(t.command_text)}</textarea></label>`}
      <label data-m="agent">Brief<textarea name="brief" rows="6">${esc(t.brief || "")}</textarea></label>
      <label>Folder<input name="cwd" value="${esc(t.folder)}" spellcheck="false"></label>
      <div class="tm-row" data-m="agent"><label>Kind<select name="kind">${opt("read", "Read and report", t.kind)}${opt("code", "Change code (own branch)", t.kind)}</select></label>
        <label>Minutes cap<input name="minutes" type="number" min="1" max="1440" value="${esc(t.minutes || 20)}"></label>
        <label>Token cap<input name="token_budget" type="number" min="1000" step="1000" value="${esc(t.token_budget || 60000)}"></label></div>
      <p class="error" role="alert"></p>
      <div class="dialog-actions"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Save</button></div></form>`;
    const form = dlg.querySelector("form"), f = form.elements;
    const show = () => {
      for (const el of form.querySelectorAll("[data-m]")) el.hidden = el.dataset.m !== f.mode.value;
      for (const el of form.querySelectorAll("[data-s]")) el.hidden = !el.dataset.s.split(" ").includes(f.stype.value);
    };
    show();
    form.onchange = show;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    form.onsubmit = async (e) => {
      e.preventDefault();
      const body = { title: f.title.value, grp: f.grp.value, owner: f.owner.value, mode: f.mode.value, cwd: f.cwd.value.trim(),
        brief: f.brief.value, kind: f.kind.value, minutes: Number(f.minutes.value) || 20, token_budget: Number(f.token_budget.value) || 60000 };
      if (!t.in_crontab) Object.assign(body, { schedule: expression(f), command: f.command.value });
      try {
        await api(name ? `/api/agents/tasks/${encodeURIComponent(name)}` : "/api/agents/tasks", { method: name ? "PATCH" : "POST", body });
        dlg.close();
        toast("Saved");
        await reload();
      } catch (ex) { form.querySelector(".error").textContent = ex.message; }
    };
    dlg.showModal();
    return true;
  }

  /* ---------------- #/job/<name> ---------------- */

  function agentView(name, openRun) {
    setMain(`${topbar(name)}<div class="scroll"><div class="page ag-page ag-host" id="ag">
      <div class="ag-back"><a href="#/team">← Team</a></div>
      <div id="ag-body"><p class="muted">Loading…</p></div></div></div>`);
    let disposed = false, data = null, runs = { runs: [], more: false, quiet_count: 0 }, feed = { items: [], more: false };
    let showQuiet = false;
    const open = new Map();   // run id -> detail (null while loading)
    if (openRun) open.set(openRun, null);

    function render() {
      if (disposed || !data) return;
      const a = data.agent;
      const back = document.querySelector("#ag .ag-back a");
      if (a?.owner) back.setAttribute("href", ownerHref(a.owner));
      if (!a) { $("#ag-body").innerHTML = `<h1>${esc(name)}</h1><p class="muted">No scheduled task by this name. <a href="#/team">Back to the Team</a></p>`; return; }
      const needs = data.needs.filter((i) => i.agent === name);
      const forget = !a.in_crontab ? `<button class="btn small ghost danger" data-aa="forget" title="Delete it and its run history">Delete</button>` : "";
      keepOpen(() => { $("#ag-body").innerHTML = `
        <div class="page-head ag-head" data-agent="${esc(a.name)}">
          <div><h1><span class="ag-dot ag-state-${esc(a.state)}"></span>${esc(a.title)} <span class="ag-state-text">${esc(STATE_TEXT[a.state])}</span></h1>
            <p class="muted ag-sub">${scheduleText(a)}${a.project ? ` · ${esc(a.project)}` : ""}</p></div>
          <div class="ag-actions">${actions(a).replace(/^<div class="ag-actions">|<\/div>$/g, "")}<button class="btn small ghost" data-aa="edit">Edit</button>${forget}</div>
        </div>
        ${needs.length ? `<section class="ag-card ag-needs-card"><h2>Needs you
          <button class="btn small ghost" data-aa="dismiss-all"${needs.some((i) => i.kind === "event") ? "" : " hidden"}>Dismiss all</button></h2>${needsList(needs, { showAgent: false })}</section>` : ""}
        ${a.accepts_replies ? `<section class="ag-card"><h2>Message ${esc(a.name)}</h2>
          <p class="muted">The agent reads it on its next step${a.running ? "" : "; sending starts it"}.</p>
          ${replyForm(`m:${a.name}`, a.name, `Message ${a.name}…`)}</section>` : ""}
        <section class="ag-card"><h2>Runs <span class="muted">${a.runs_24h} today${a.failed_24h ? `, ${a.failed_24h} failed` : ""}</span>
          ${runs.quiet_count ? `<label class="check"><input type="checkbox" data-aa-quiet${showQuiet ? " checked" : ""}> Show quiet runs (${runs.quiet_count})</label>` : ""}</h2>
          ${shownRuns().length ? `<div class="ag-runs">${shownRuns().map(runRow).join("")}</div>` : `<p class="empty">${runs.quiet_count ? "Every run so far finished OK without output or events. Tick “Show quiet runs” to see them." : "No runs yet."}</p>`}
          ${runs.more ? `<button class="btn small ghost" data-aa="more-runs">Show older</button>` : ""}</section>
        <section class="ag-card"><h2>Events</h2>${activityList(feed.items, { showAgent: false })}
          ${feed.more ? `<button class="btn small ghost" data-aa="more-events">Show older</button>` : ""}</section>
        <details class="ag-card ag-about" data-k="about"><summary><h2>How it runs</h2></summary>
          ${a.schedule ? `<p><b>Crontab</b> <span class="muted">${esc(a.schedule.source)}</span></p><code class="ag-code">${esc(a.schedule.schedule)} ${esc(a.schedule.command)}</code>` : `<p class="muted">${a.mode === "agent" ? "Each run is a task for its owner." : `No crontab line runs <code>sidus-run ${esc(a.name)}</code>. Run now repeats its command.`}</p>`}
          ${a.command ? `<p><b>Command</b></p><code class="ag-code">${esc(a.command)}</code><p><b>Folder</b> <code>${esc(a.cwd || "")}</code></p>` : ""}
        </details>`; });
      for (const [id, d] of open) if (d) fillRun(id, d);
    }

    function shownRuns() {
      const ids = new Set(runs.runs.map((r) => r.id));
      const extra = [...open.values()].filter((d) => d && !ids.has(d.run.id)).map((d) => d.run);
      return [...runs.runs, ...extra].sort((a, b) => b.started - a.started);
    }

    function runRow(r) {
      const isOpen = open.has(r.id);
      const bits = [stamp(r.started), r.status === "running" ? `for ${dur(r.started)}` : dur(r.started, r.ended)];
      if (r.trigger === "manual") bits.push("run by hand");
      if (r.events) bits.push(`${r.events} event${r.events === 1 ? "" : "s"}`);
      if (r.output_bytes) bits.push(`${fmt.size(r.output_bytes)} output`);
      if (r.status === "failed") bits.push(`exit ${r.exit_code}`);
      return `<div class="ag-run${isOpen ? " open" : ""}" data-run="${r.id}">
        <button class="ag-run-head" data-aa="toggle-run" aria-expanded="${isOpen}">${runPill(r.status)}<span>${esc(bits.join(" · "))}</span><span class="ag-chev">${isOpen ? "▾" : "▸"}</span></button>
        <div class="ag-run-body"${isOpen ? "" : " hidden"}><p class="muted">Loading…</p></div></div>`;
    }

    function fillRun(id, d) {
      const el = document.querySelector(`#ag .ag-run[data-run="${id}"] .ag-run-body`);
      if (!el) return;
      const sessions = d.sessions.length ? `<p><b>Agent sessions during this run</b></p><ul class="ag-sessions">${d.sessions.map((s) => {
        const t = s.tokens || {};
        const total = (t.input || 0) + (t.output || 0) + (t.cache_write || 0) + (t.cache_read || 0);
        return `<li><a href="#/s/${encodeURIComponent(s.id)}">${esc(s.title)}</a> <span class="muted">${s.agent === "codex" ? "Codex" : "Claude"}${total ? ` · ${fmt.tokens(total)} tokens` : ""}</span></li>`;
      }).join("")}</ul>` : "";
      const events = d.events.length ? `<ul class="ag-run-events">${d.events.map((e) => `<li>${pill(e.level)} ${esc(e.text)} ${safeLink(e.link)}</li>`).join("")}</ul>` : "";
      const out = d.output == null ? `<p class="muted">No saved output.</p>`
        : d.output.trim() ? `<pre class="ag-out">${esc(d.output)}</pre>` : `<p class="muted">No output.</p>`;
      el.innerHTML = `${events}${sessions}${out}<p class="muted ag-run-meta">Run ${d.run.id} · ${esc(d.run.cwd || "")} · <code>${esc(d.run.command || "")}</code></p>`;
      const pre = el.querySelector(".ag-out");
      const kept = keepOpen.scrolls?.get(String(id));
      if (pre && d.run.status === "running") pre.scrollTop = pre.scrollHeight;
      else if (pre && kept != null) pre.scrollTop = kept;
    }

    async function loadRun(id) {
      try {
        const d = await api(`/api/agents/runs/${id}`);
        if (disposed || !open.has(id)) return;
        const known = document.querySelector(`#ag .ag-run[data-run="${id}"]`);
        open.set(id, d);
        if (known) fillRun(id, d); else render();
      } catch (ex) { toast(ex.message, 5000); }
    }

    async function load() {
      try {
        const [d, r, f] = await Promise.all([
          api("/api/agents"),
          api(`/api/agents/a/${encodeURIComponent(name)}/runs?limit=${Math.max(30, runs.runs.length)}${showQuiet ? "&quiet=true" : ""}`),
          api(`/api/agents/activity?agent=${encodeURIComponent(name)}&limit=${Math.max(30, feed.items.length)}`),
        ]);
        if (disposed) return;
        data = { ...d, agent: d.agents.find((a) => a.name === name) };
        runs = r; feed = f;
        // A run linked from elsewhere (?run=) may be older than this page of runs; still show it.
        render();
        for (const [id, det] of open) if (!det || det.run.status === "running") loadRun(id);
      } catch (ex) { if (!disposed) $("#ag-body").innerHTML = `<p class="error">${esc(ex.message)}</p>`; }
    }

    $("#ag").addEventListener("change", (e) => {
      if (e.target.matches("[data-aa-quiet]")) { showQuiet = e.target.checked; load(); }
    });
    $("#ag").addEventListener("click", (e) => onAction(e, data, load, async (b) => {
      const act = b.dataset.aa;
      if (act === "toggle-run") {
        const id = Number(b.closest("[data-run]").dataset.run);
        if (open.has(id)) open.delete(id); else { open.set(id, null); loadRun(id); }
        const wrap = b.closest(".ag-run");
        wrap.classList.toggle("open", open.has(id));
        wrap.querySelector(".ag-run-body").hidden = !open.has(id);
        b.setAttribute("aria-expanded", open.has(id));
        b.querySelector(".ag-chev").textContent = open.has(id) ? "▾" : "▸";
        return true;
      }
      if (act === "more-runs") {
        const last = runs.runs[runs.runs.length - 1];
        const r = await api(`/api/agents/a/${encodeURIComponent(name)}/runs?limit=30&before=${last.started}${showQuiet ? "&quiet=true" : ""}`);
        runs = { ...r, runs: [...runs.runs, ...r.runs] };
        render();
        return true;
      }
      if (act === "more-events") {
        const last = feed.items[feed.items.length - 1];
        const f = await api(`/api/agents/activity?agent=${encodeURIComponent(name)}&limit=30&before=${last.ts}`);
        feed = { items: [...feed.items, ...f.items], more: f.more };
        render();
        return true;
      }
      if (act === "forget") {
        if (!(await confirmAsk(`Delete ${name}? Its schedule, runs, output and events are deleted.`, { title: "Delete scheduled task", confirmLabel: "Delete", danger: true }))) return true;
        await api(`/api/agents/a/${encodeURIComponent(name)}`, { method: "DELETE" });
        location.hash = ownerHref(data.agent?.owner);
        return true;
      }
      return false;
    }));
    onReply(load);
    load();
    if (openRun) loadRun(openRun);
    const timer = setInterval(() => !document.hidden && load(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  function onReply(reload, root = $("#ag")) {
    async function send(form) {
      const ta = form.querySelector("textarea"), btn = form.querySelector("button");
      const text = ta.value.trim();
      if (!text || btn.disabled) return;
      const key = form.dataset.reply, agent = form.dataset.to;
      btn.disabled = true;
      try {
        const url = key.startsWith("e") ? `/api/agents/events/${key.slice(1)}/reply` : `/api/agents/a/${encodeURIComponent(agent)}/message`;
        const r = await api(url, { method: "POST", body: { text } });
        drafts.delete(key);
        ta.value = "";
        toast(`Sent. ${agent} ${WAKE_TEXT[r.status] || ""}`.trim(), 4000);
        await reload();
        window.sidus.loadOverview();
      } catch (ex) { toast(ex.message, 6000); }
      finally { btn.disabled = false; }
    }
    root.addEventListener("submit", (e) => { e.preventDefault(); send(e.target.closest("form.ag-replybox")); });
    root.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.matches("form.ag-replybox textarea")) { e.preventDefault(); send(e.target.form); }
    });
    root.addEventListener("input", (e) => {
      const f = e.target.closest("form.ag-replybox");
      if (f) drafts.set(f.dataset.reply, e.target.value);
    });
  }
  const drafts = new Map();  // form key -> text typed so far

  function $(sel) { return document.querySelector(sel); }

  /* Re-rendering replaces the page; keep the <details> the person opened (and the scroll of open outputs). */
  function keepOpen(paint) {
    const opened = new Set([...document.querySelectorAll(".ag-host details[data-k]")].filter((d) => d.open).map((d) => d.dataset.k));
    const scrolls = new Map([...document.querySelectorAll(".ag-host .ag-run[data-run] .ag-out")].map((p) => [p.closest("[data-run]").dataset.run, p.scrollTop]));
    const active = document.activeElement?.closest?.(".ag-host form.ag-replybox") && document.activeElement;
    const focus = active ? { key: active.form.dataset.reply, start: active.selectionStart, end: active.selectionEnd } : null;
    paint();
    for (const d of document.querySelectorAll(".ag-host details[data-k]")) if (opened.has(d.dataset.k)) d.open = true;
    for (const f of document.querySelectorAll(".ag-host form.ag-replybox")) {
      const ta = f.querySelector("textarea");
      if (drafts.has(f.dataset.reply)) ta.value = drafts.get(f.dataset.reply);
      if (focus && focus.key === f.dataset.reply) { ta.focus(); ta.setSelectionRange(focus.start, focus.end); }
    }
    keepOpen.scrolls = scrolls;
  }

  window.sidus.scheduled = {
    jobList, unassigned, allNeeds, extras, keepOpen,
    bind(root, reload) {
      root.addEventListener("click", (e) => onAction(e, null, reload));
      root.addEventListener("change", (e) => {
        const row = e.target.closest(".sj-confirm");
        if (row) picks.set(row.dataset.agent, e.target.value);
      });
      onReply(reload, root);
    },
  };

  /* Old addresses: the Agents page is now the Team, and a job is on its owner's page. */
  function moved(name) {
    let gone = false;
    (name ? api("/api/agents") : Promise.resolve(null))
      .then((d) => { if (!gone) location.replace(ownerHref(d?.agents.find((a) => a.name === name)?.owner)); })
      .catch(() => { if (!gone) location.replace("#/team"); });
    return { dispose() { gone = true; } };
  }
  window.sidus.registerRoute(/^#\/agents\/?$/, () => moved(null));
  window.sidus.registerRoute(/^#\/agents\/([a-z0-9._-]+)(?:\?.*)?$/, (m) => moved(m[1]));
  window.sidus.registerRoute(/^#\/job\/([a-z0-9._-]+)(?:\?run=(\d+))?$/, (m) => agentView(m[1], m[2] ? Number(m[2]) : null));
})();
