/* Agents page: jobs that run on their own (cron through sidus-run), what they did, and what needs you.
   Reads /api/agents; polls only while the page is open and visible. */
(() => {
  const { api, esc, toast, fmt, topbar, setMain, viewHref, state } = window.sidus;

  const STATE_TEXT = { running: "Running", ok: "OK", failed: "Failing", paused: "Paused", new: "Not run yet" };
  const RUN_TEXT = { running: "Running", ok: "OK", failed: "Failed", lost: "Lost" };
  const LEVEL_TEXT = { info: "Info", done: "Done", attention: "Needs you", error: "Error", reply: "You" };
  const WAKE_TEXT = { started: "started to read it", running: "is running and reads it on its next step", queued: "reads it on its next run" };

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
  const agentHref = (name) => `#/agents/${encodeURIComponent(name)}`;
  const safeLink = (link) => {
    if (!link) return "";
    if (/^https?:\/\//i.test(link)) return `<a href="${esc(link)}" target="_blank" rel="noopener">Open ↗</a>`;
    if (link.startsWith("/")) return `<a href="${esc(viewHref(link))}">Open</a>`;
    return "";
  };
  const pill = (level) => `<span class="ag-pill ag-${esc(level)}">${esc(LEVEL_TEXT[level] || level)}</span>`;
  const runPill = (status) => `<span class="ag-pill ag-run-${esc(status)}">${esc(RUN_TEXT[status] || status)}</span>`;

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
      if (i.kind === "task") {
        return `<li>${pill("error")}
          <span class="ag-needs-text"><a href="#/schedules"><b>${esc(i.agent)}</b></a> <span class="muted">scheduled task:</span> ${esc(i.text)}</span>
          <span class="muted">${esc(fmt.ago(i.ts))}</span>
          <span class="ag-needs-act"><a href="#/schedules">Open task</a></span></li>`;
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

  /* ---------------- adding and editing crontab jobs ---------------- */

  const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const EVERY = [1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30];

  /* A cron expression as the form's fields, so an existing schedule opens the way it would have been entered. */
  function schedFromCron(expr) {
    let m;
    if (expr === "* * * * *") return { type: "minutes", every: 1 };
    if ((m = expr.match(/^\*\/(\d+) \* \* \* \*$/)) && EVERY.includes(+m[1])) return { type: "minutes", every: +m[1] };
    if ((m = expr.match(/^(\d+) \* \* \* \*$/))) return { type: "hourly", minute: +m[1] };
    const hhmm = (h, mi) => `${String(h).padStart(2, "0")}:${String(mi).padStart(2, "0")}`;
    if ((m = expr.match(/^(\d+) (\d+) \* \* \*$/))) return { type: "daily", time: hhmm(m[2], m[1]) };
    if ((m = expr.match(/^(\d+) (\d+) \* \* ([0-7](?:,[0-7])*)$/))) return { type: "weekly", time: hhmm(m[2], m[1]), days: [...new Set(m[3].split(",").map((d) => +d % 7))] };
    if ((m = expr.match(/^(\d+) (\d+) \* \* 1-5$/))) return { type: "weekly", time: hhmm(m[2], m[1]), days: [1, 2, 3, 4, 5] };
    return { type: "cron", expr };
  }

  function schedFields(sc) {
    return `<div class="row2">
      <label class="field"><span>Repeat</span><select id="jf-type">
        ${[["minutes", "Every few minutes"], ["hourly", "Every hour"], ["daily", "Every day"], ["weekly", "Every week"], ["cron", "Custom (cron)"]]
          .map(([v, l]) => `<option value="${v}"${sc.type === v ? " selected" : ""}>${l}</option>`).join("")}</select></label>
      <label class="field" data-for="minutes"><span>Every</span><select id="jf-every">${EVERY.map((n) => `<option value="${n}"${(sc.every || 15) === n ? " selected" : ""}>${n} min</option>`).join("")}</select></label>
      <label class="field" data-for="hourly"><span>Minutes past the hour</span><input type="number" id="jf-minute" min="0" max="59" value="${sc.minute ?? 0}"></label>
      <label class="field" data-for="daily weekly"><span>Time</span><input type="time" id="jf-time" value="${esc(sc.time || "07:00")}"></label>
      <label class="field" data-for="cron"><span>Cron expression</span><input type="text" id="jf-cron" spellcheck="false" placeholder="0 9 * * 1-5" value="${esc(sc.expr || "")}"></label>
    </div>
    <fieldset class="field agent-pick" data-for="weekly"><legend>Days</legend>
      ${DAYS.map((d, i) => `<label class="seg"><input type="checkbox" name="jf-day" value="${i}"${(sc.days || [1]).includes(i) ? " checked" : ""}><span>${d}</span></label>`).join("")}
    </fieldset>
    <p class="hint" data-for="cron">Minute, hour, day of month, month, day of week. <code>0 9 * * 1-5</code> is 09:00 on weekdays.</p>`;
  }

  function readSched(dlg) {
    const type = dlg.querySelector("#jf-type").value;
    const sc = { type };
    if (type === "minutes") sc.every = parseInt(dlg.querySelector("#jf-every").value, 10);
    if (type === "hourly") sc.minute = parseInt(dlg.querySelector("#jf-minute").value, 10);
    if (type === "daily" || type === "weekly") sc.time = dlg.querySelector("#jf-time").value;
    if (type === "weekly") sc.days = [...dlg.querySelectorAll("[name=jf-day]:checked")].map((c) => +c.value);
    if (type === "cron") sc.expr = dlg.querySelector("#jf-cron").value;
    return sc;
  }

  /* Opens the job dialog. job: null for a new job, or an agent (with .schedule from the crontab) to edit. */
  function jobDialog(agent, done) {
    const dlg = $("#dialog");
    const job = agent?.schedule;
    const sc = job ? schedFromCron(job.schedule) : { type: "minutes", every: 15 };
    const folders = [...new Set([...(state.me?.workspaces || []), ...(state.sessions || []).map((s) => s.cwd).filter(Boolean)])].slice(0, 30);
    dlg.innerHTML = `<form method="dialog" id="job-form">
      <h2>${job ? `Edit ${esc(agent.name)}` : "New job"}</h2>
      ${job ? "" : `<label class="field"><span>Name <small>(a-z, 0-9, . _ -)</small></span><input type="text" id="jf-name" maxlength="64" required pattern="[a-z0-9][a-z0-9._\\-]*" placeholder="e.g. nightly-backup" spellcheck="false" autocapitalize="off"></label>
      <label class="field"><span>Folder</span><input type="text" id="jf-cwd" list="jf-folders" required spellcheck="false" value="${esc(folders[0] || "")}">
        <datalist id="jf-folders">${folders.map((f) => `<option value="${esc(f)}">`).join("")}</datalist></label>`}
      <label class="field"><span>${job ? "Command <small>(everything after the schedule)</small>" : "Command"}</span>
        <input type="text" id="jf-cmd" required spellcheck="false" placeholder="e.g. .venv/bin/python backup.py" value="${esc(job ? job.command : "")}"></label>
      ${schedFields(sc)}
      <p class="hint">${job ? "Changes your crontab line. Sidus saves the previous crontab first." : "Adds a line to your crontab that runs the command in the folder through sidus-run, so every run shows here. A run is skipped while the previous one is still going."}
        Times are in the server's time zone${state.serverTz ? ` (${esc(state.serverTz)})` : ""}.</p>
      <p class="error" id="jf-err"></p>
      <div class="dialog-actions"><button type="button" class="btn" id="jf-cancel">Cancel</button><button class="btn primary" id="jf-save" type="submit">${job ? "Save" : "Add job"}</button></div>
    </form>`;
    dlg.showModal();
    const sync = () => {
      const type = dlg.querySelector("#jf-type").value;
      dlg.querySelectorAll("[data-for]").forEach((el) => { el.hidden = !el.dataset.for.split(" ").includes(type); });
    };
    dlg.querySelector("#jf-type").addEventListener("change", sync);
    dlg.querySelector("#jf-cancel").addEventListener("click", () => dlg.close());
    sync();
    dlg.querySelector("#job-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const save = dlg.querySelector("#jf-save");
      save.disabled = true;
      try {
        if (job) {
          const command = dlg.querySelector("#jf-cmd").value.trim();
          await api(`/api/agents/a/${encodeURIComponent(agent.name)}/job`, { method: "PUT",
            body: { line: job.line, schedule: readSched(dlg), command: command === job.command ? null : command } });
          toast(`${agent.name} saved`);
        } else {
          const name = dlg.querySelector("#jf-name").value.trim();
          await api("/api/agents/jobs", { method: "POST", body: { name, cwd: dlg.querySelector("#jf-cwd").value.trim(),
            command: dlg.querySelector("#jf-cmd").value.trim(), schedule: readSched(dlg) } });
          toast(`${name} added`);
        }
        dlg.close();
        done?.();
      } catch (ex) {
        dlg.querySelector("#jf-err").textContent = ex.message;
        save.disabled = false;
      }
    });
  }

  function trackDialog(line, name, done) {
    const dlg = $("#dialog");
    dlg.innerHTML = `<form method="dialog" id="track-form"><h2>Track this job</h2>
      <code class="ag-code">${esc(line)}</code>
      <label class="field"><span>Name on the Agents page <small>(a-z, 0-9, . _ -)</small></span>
        <input type="text" id="tr-name" maxlength="64" required spellcheck="false" autocapitalize="off" value="${esc(name)}"></label>
      <p class="hint">The line is changed to run through sidus-run; its schedule and command stay the same. Sidus saves the previous crontab first.</p>
      <p class="error" id="tr-err"></p>
      <div class="dialog-actions"><button type="button" class="btn" id="tr-cancel">Cancel</button><button class="btn primary" type="submit" id="tr-go">Track</button></div></form>`;
    dlg.showModal();
    dlg.querySelector("#tr-cancel").addEventListener("click", () => dlg.close());
    dlg.querySelector("#track-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const go = dlg.querySelector("#tr-go"), n = dlg.querySelector("#tr-name").value.trim();
      go.disabled = true;
      try {
        await api("/api/agents/track", { method: "POST", body: { line, name: n } });
        dlg.close();
        toast(`Tracking ${n}`);
        done?.();
      } catch (ex) { dlg.querySelector("#tr-err").textContent = ex.message; go.disabled = false; }
    });
  }

  /* Scheduled tasks: Sidus's own (a prompt sent to an agent session). Managed on their page; summarized here. */
  const TASK_RESULT = { sent: "Sent", started: "Started", skipped: "Skipped", missed: "Missed", error: "Failed" };
  function tasksCard(tasks) {
    if (!tasks?.length) return "";
    return `<section class="ag-card"><h2>Scheduled tasks <span class="muted">prompts Sidus sends to an agent session</span>
        <a class="btn small ghost" href="#/schedules">Manage</a></h2>
      <div class="ag-table">${tasks.map((t) => {
        const r = t.last_run;
        const last = r ? `<span class="ag-pill ${r.result === "error" ? "ag-error" : r.result === "missed" || r.result === "skipped" ? "ag-attention" : "ag-done"}">${esc(TASK_RESULT[r.result] || r.result)}</span>
          <span class="muted">${esc(fmt.ago(r.at))}</span>` : `<span class="muted">No runs yet</span>`;
        const state = !t.enabled ? "paused" : r?.result === "error" ? "failed" : r ? "ok" : "new";
        return `<div class="ag-row ag-task-row">
          <a class="ag-name" href="#/schedules"><span class="ag-dot ag-state-${state}"></span><b>${esc(t.name)}</b></a>
          <div class="ag-sched">${t.enabled ? `${esc(t.summary)}<span class="muted">${t.next_run ? ` · next ${esc(inTime(t.next_run))}` : ""}</span>` : `<span class="muted">Off</span>`}</div>
          <div class="ag-last">${last}</div>
          <div class="ag-24h muted">${t.agent === "codex" ? "Codex" : "Claude Code"}</div>
          <div class="ag-event">${r?.detail ? `<span title="${esc(r.detail)}">${esc(r.detail)}</span>` : ""}</div>
          <div class="ag-actions"></div></div>`;
      }).join("")}</div></section>`;
  }

  /* ---------------- #/agents ---------------- */

  function listView() {
    setMain(`${topbar("Agents")}<div class="scroll"><div class="page ag-page" id="ag">
      <div class="page-head"><div><h1>Agents</h1><p class="muted ag-sub" id="ag-sub"></p></div>
        <button class="btn primary" data-aa="new-job">New job</button></div>
      <div id="ag-body"><p class="muted">Loading…</p></div></div></div>`);
    let disposed = false, data = null, feed = { items: [], more: false };

    function render() {
      if (disposed || !data) return;
      const { agents, needs, other_jobs: other, setup, tasks } = data;
      const running = agents.filter((a) => a.state === "running").length;
      const failing = agents.filter((a) => a.failing).length;
      $("#ag-sub").textContent = agents.length
        ? [`${agents.length} agent${agents.length === 1 ? "" : "s"}`, running && `${running} running`,
          failing ? `${failing} failing` : "no failures", needs.length && `${needs.length} need${needs.length === 1 ? "s" : ""} you`].filter(Boolean).join(" · ")
        : "";
      const groups = {};
      for (const a of agents) (groups[a.project || "Other"] ||= []).push(a);
      const body = [];
      if (needs.length) {
        body.push(`<section class="ag-card ag-needs-card"><h2>Needs you
          <button class="btn small ghost" data-aa="dismiss-all"${needs.some((i) => i.kind === "event") ? "" : " hidden"}>Dismiss all</button></h2>
          ${needsList(needs)}</section>`);
      }
      if (agents.length) {
        body.push(`<section class="ag-card"><h2>Agents</h2>${Object.keys(groups).sort().map((g) => `
          ${Object.keys(groups).length > 1 ? `<h3 class="ag-group">${esc(g)}</h3>` : ""}
          <div class="ag-table">${groups[g].map(row).join("")}</div>`).join("")}</section>`);
        body.push(`<section class="ag-card"><h2>Activity</h2><div id="ag-feed">${activityList(feed.items)}</div>
          ${feed.more ? `<button class="btn small ghost" data-aa="more">Show older</button>` : ""}</section>`);
      } else {
        body.push(emptyState(setup));
      }
      body.push(tasksCard(tasks));
      if (other.length) {
        body.push(`<details class="ag-card ag-other" data-k="other"><summary><h2>Other cron jobs <span class="muted">(${(n => n ? `${n} in your crontab, not tracked` : "everything in your crontab is tracked")(other.filter((j) => j.source === "crontab").length)})</span></h2></summary>
          <p class="muted"><b>Track</b> changes the crontab line to run through <code>sidus-run</code> under the name you give it; nothing else about the job changes. Sidus saves the previous crontab first.</p>
          ${otherJobs(other.filter((j) => j.source === "crontab"), true)}
          ${other.some((j) => j.source !== "crontab") ? `<h3>System jobs (/etc/crontab, /etc/cron.d)</h3>${otherJobs(other.filter((j) => j.source !== "crontab"), false)}` : ""}</details>`);
      }
      if (agents.length && !setup.on_path) body.push(setupNote(setup));
      keepOpen(() => { $("#ag-body").innerHTML = body.join(""); });
    }

    function row(a) {
      const ev = a.last_event;
      return `<div class="ag-row" data-agent="${esc(a.name)}">
        <a class="ag-name" href="${agentHref(a.name)}"><span class="ag-dot ag-state-${esc(a.state)}" title="${esc(STATE_TEXT[a.state])}"></span><b>${esc(a.name)}</b></a>
        <div class="ag-sched">${scheduleText(a)}</div>
        <div class="ag-last">${lastRunText(a)}</div>
        <div class="ag-24h muted">${a.runs_24h} run${a.runs_24h === 1 ? "" : "s"} today${a.failed_24h ? ` · <span class="ag-bad">${a.failed_24h} failed</span>` : ""}</div>
        <div class="ag-event">${ev ? `${ev.level !== "info" ? pill(ev.level) : ""}<span title="${esc(stamp(ev.ts))}">${esc(ev.text)}</span>` : `<span class="dim">No events reported</span>`}</div>
        ${actions(a)}</div>`;
    }

    async function load() {
      try {
        const [d, f] = await Promise.all([api("/api/agents"), api("/api/agents/activity?limit=40")]);
        if (disposed) return;
        data = d;
        // Keep older pages the person loaded; refresh only the newest.
        const older = feed.items.filter((i) => f.items.length && i.ts < f.items[f.items.length - 1].ts);
        feed = { items: [...f.items, ...older], more: older.length ? feed.more : f.more };
        render();
      } catch (ex) { if (!disposed) $("#ag-body").innerHTML = `<p class="error">${esc(ex.message)}</p>`; }
    }

    $("#ag").addEventListener("click", (e) => onAction(e, data, load, async (b) => {
      if (b.dataset.aa === "new-job") { jobDialog(null, load); return true; }
      if (b.dataset.aa === "track") { trackDialog(b.dataset.line, b.dataset.name, load); return true; }
      if (b.dataset.aa === "more") {
        const last = feed.items[feed.items.length - 1];
        const f = await api(`/api/agents/activity?limit=40&before=${last.ts}`);
        feed = { items: [...feed.items, ...f.items], more: f.more };
        render();
        return true;
      }
      return false;
    }));
    onReply(load);
    load();
    const timer = setInterval(() => !document.hidden && load(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }

  function otherJobs(jobs, suggest) {
    return jobs.map((j) => `<div class="ag-job"><div><b>${esc(j.summary)}</b> <span class="muted">${esc(j.source)}${j.user ? ` · ${esc(j.user)}` : ""}</span></div>
      <code class="ag-code">${esc(j.command)}</code>
      ${suggest ? `<div class="ag-suggest"><span class="muted">Suggested:</span> <code class="ag-code">${esc(j.suggest)}</code>
      <span class="ag-actions">${j.editable ? `<button class="btn small" data-aa="track" data-line="${esc(j.line)}" data-name="${esc(j.name)}">Track</button>` : ""}
      <button class="btn small ghost" data-copy="${esc(j.suggest)}">Copy</button></span></div>` : ""}</div>`).join("");
  }

  function emptyState(setup) {
    const cmd = setup.cmd;
    return `<section class="ag-card ag-empty"><h2>Track a job</h2>
      <p>Agents shows jobs that run on their own: what ran, when, whether it worked, its output, and what it reports doing. It reads a small database the jobs write to, so it uses no tokens and runs nothing in the background.</p>
      <p><b>New job</b> (top right) adds one: a command, a folder and a schedule. To track a job already in your crontab, use <b>Track</b> under Other cron jobs below. By hand:</p>
      <ol>
        <li>In <code>crontab -e</code>, run the job through <code>sidus-run</code> with a short name:
          <code class="ag-code">*/15 * * * * cd /path/to/project &amp;&amp; ${esc(cmd)} my-job -- python job.py</code></li>
        <li>Optional: have the job say what it did:
          <code class="ag-code">${esc(cmd)} event "Created 3 draft listings"</code>
          <code class="ag-code">${esc(cmd)} event --level attention "Order 3715 needs a reply"</code>
          From Python, copy <code>sidus/agents/report.py</code> into the project and call <code>report("…")</code>.</li>
      </ol>
      ${setup.on_path ? "" : setupText(setup)}</section>`;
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
      } else if (act === "dismiss-all") {
        await api("/api/agents/events/dismiss", { method: "POST", body: { agent: data?.agent?.name || "" } });
      }
      await reload();
      window.sidus.loadOverview();
    } catch (ex) { toast(ex.message, 6000); }
    finally { b.disabled = false; }
  }

  /* ---------------- #/agents/<name> ---------------- */

  function agentView(name, openRun) {
    setMain(`${topbar(name)}<div class="scroll"><div class="page ag-page" id="ag">
      <div class="ag-back"><a href="#/agents">← Agents</a></div>
      <div id="ag-body"><p class="muted">Loading…</p></div></div></div>`);
    let disposed = false, data = null, runs = { runs: [], more: false, quiet_count: 0 }, feed = { items: [], more: false };
    let showQuiet = false;
    const open = new Map();   // run id -> detail (null while loading)
    if (openRun) open.set(openRun, null);

    function render() {
      if (disposed || !data) return;
      const a = data.agent;
      if (!a) { $("#ag-body").innerHTML = `<h1>${esc(name)}</h1><p class="muted">No agent by this name. <a href="#/agents">Back to Agents</a></p>`; return; }
      const needs = data.needs.filter((i) => i.agent === name);
      const forget = !a.schedule ? `<button class="btn small ghost danger" data-aa="forget" title="Delete its run history">Forget</button>` : "";
      keepOpen(() => { $("#ag-body").innerHTML = `
        <div class="page-head ag-head" data-agent="${esc(a.name)}">
          <div><h1><span class="ag-dot ag-state-${esc(a.state)}"></span>${esc(a.name)} <span class="ag-state-text">${esc(STATE_TEXT[a.state])}</span></h1>
            <p class="muted ag-sub">${scheduleText(a)}${a.project ? ` · ${esc(a.project)}` : ""}</p></div>
          <div class="ag-actions">${actions(a).replace(/^<div class="ag-actions">|<\/div>$/g, "")}${a.schedule?.editable ? `<button class="btn small ghost" data-aa="edit-job">Edit</button>` : ""}${forget}</div>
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
        <details class="ag-card ag-about" data-k="about"${a.schedule ? "" : " open"}><summary><h2>How it runs</h2></summary>
          ${a.schedule ? `<p><b>Crontab</b> <span class="muted">${esc(a.schedule.source)}</span></p><code class="ag-code">${esc(a.schedule.line)}</code>
            ${a.schedule.editable ? `<p class="ag-job-acts"><button class="btn small" data-aa="edit-job">Edit schedule or command</button>
              <button class="btn small ghost danger" data-aa="remove-job">Remove from crontab</button></p>`
              : `<p class="muted">Sidus only reads ${esc(a.schedule.source)}. Edit it as root to change this job.</p>`}`
            : `<p class="muted">No crontab line runs <code>sidus-run ${esc(a.name)}</code>. Run now repeats its last command.</p>`}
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
      if (act === "edit-job") { jobDialog(data.agent, load); return true; }
      if (act === "remove-job") {
        if (!confirm(`Remove ${name} from the crontab? It stops running on its schedule. Its run history stays until you Forget it.`)) return true;
        await api(`/api/agents/a/${encodeURIComponent(name)}/job/remove`, { method: "POST", body: { line: data.agent.schedule.line } });
        toast(`${name} removed from the crontab`);
        if (!data.agent.seen && !runs.runs.length && !runs.quiet_count) { location.hash = "#/agents"; return true; }  // never ran: nothing left to show
        await load();
        return true;
      }
      if (act === "forget") {
        if (!confirm(`Forget ${name}? Its runs, output and events are deleted.`)) return true;
        await api(`/api/agents/a/${encodeURIComponent(name)}`, { method: "DELETE" });
        location.hash = "#/agents";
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

  function onReply(reload) {
    const root = $("#ag");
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
    const opened = new Set([...document.querySelectorAll("#ag details[data-k]")].filter((d) => d.open).map((d) => d.dataset.k));
    const scrolls = new Map([...document.querySelectorAll("#ag .ag-run[data-run] .ag-out")].map((p) => [p.closest("[data-run]").dataset.run, p.scrollTop]));
    const active = document.activeElement?.closest?.("#ag form.ag-replybox") && document.activeElement;
    const focus = active ? { key: active.form.dataset.reply, start: active.selectionStart, end: active.selectionEnd } : null;
    paint();
    for (const d of document.querySelectorAll("#ag details[data-k]")) if (opened.has(d.dataset.k)) d.open = true;
    for (const f of document.querySelectorAll("#ag form.ag-replybox")) {
      const ta = f.querySelector("textarea");
      if (drafts.has(f.dataset.reply)) ta.value = drafts.get(f.dataset.reply);
      if (focus && focus.key === f.dataset.reply) { ta.focus(); ta.setSelectionRange(focus.start, focus.end); }
    }
    keepOpen.scrolls = scrolls;
  }

  window.sidus.registerRoute(/^#\/agents\/?$/, () => listView());
  window.sidus.registerRoute(/^#\/agents\/([a-z0-9._-]+)(?:\?run=(\d+))?$/, (m) => agentView(decodeURIComponent(m[1]), m[2] ? Number(m[2]) : null));
})();
