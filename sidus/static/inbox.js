/* The Inbox: one queue of what waits on the owner and what is running, one action per row, and a side panel.
   Every action goes through the same endpoint as the page it comes from. */
(() => {
  const { api, esc, toast, topbar, setMain, state, ui, fmt } = window.sidus;
  const GROUPS = [["ok", "Needs your OK"], ["blocked", "Blocked or failed"], ["working", "Working now"]];
  const KINDS = {
    task_approval: ["ok", "Approval"], merge: ["ok", "Merge"], hire: ["ok", "Hire request"], deploy: ["ok", "Deploy"],
    question: ["blocked", "Question"], session: ["blocked", "Chat waiting for you"], job: ["blocked", "Scheduled task"],
    task_blocked: ["blocked", "Blocked"], task_failed: ["blocked", "Failed"], job_failing: ["blocked", "Scheduled task failing"],
    phone: ["blocked", "Phone"], working: ["working", "Working"],
  };
  const TIER = { local: "local", free: "free", paid: "paid", plan: "on your plan" };
  const keyOf = (i) => `${i.kind}:${i.id ?? i.tmux}`;
  const actionOf = (i) => ({
    task_approval: "Approve", merge: "Review", hire: "Review", deploy: "Review", question: "Reply", session: "Reply",
    job: i.reply ? "Reply" : "Dismiss", task_blocked: i.tab ? "Reply" : "Retry", task_failed: "Retry", job_failing: "Retry",
  }[i.kind] || "Open");
  const drafts = new Map();   // half-typed replies, kept when the panel closes
  const busy = new Set();     // keys with a request in flight, kept across visits to the page
  let seen = null;            // keys already in the Inbox, so only new ones are announced

  const items = () => {
    const n = window.sidus.phoneNeeds();
    return [...(state.attention || []), ...(n ? [{ kind: "phone", id: 0, title: `${n} open phone alert${n === 1 ? "" : "s"}` }] : [])];
  };

  function inboxView() {
    setMain(`${topbar("Inbox")}<div class="inbox"><div class="scroll"><div class="page inbox-home">
      <div class="page-head inbox-head"><div><h1>Inbox</h1><p class="muted" id="ib-sum"></p></div>
        <div class="inbox-head-act"><a class="btn inbox-new" href="#/new">New chat</a><button class="btn primary" data-act="new" id="ib-pm">Message the project manager</button></div></div>
      <p class="error" role="alert" id="ib-error" hidden></p><p class="muted" id="ib-empty">Loading…</p>
      ${GROUPS.map(([g, name]) => `<section class="card inbox-group" data-group="${g}" hidden><h2>${name} <span></span></h2><ul></ul></section>`).join("")}
      <div class="sr-only" role="status" aria-live="polite" id="ib-live"></div></div></div></div>`);
    const root = document.querySelector(".inbox");
    const rows = new Map();     // key -> {li, html}
    let open = null, chat = null, disposed = false;
    const panel = ui.createSidePanel({ id: "inbox-panel", parent: root, onClose: closed });
    const $p = (s) => panel.el.querySelector(s);
    const mainOf = (key) => rows.get(key)?.li.querySelector(".ib-main");
    const rowKeys = () => [...root.querySelectorAll(".ib-row")].map((li) => li.dataset.key);   // as shown

    /* The row after this one in `order` that is still there, else the one before, else the heading. */
    function focusNear(order, key) {
      const at = order.indexOf(key);
      const near = order.slice(at + 1).find((k) => rows.has(k)) || order.slice(0, Math.max(at, 0)).reverse().find((k) => rows.has(k));
      const target = mainOf(near || key);
      if (target) {
        for (const m of root.querySelectorAll(".ib-main")) m.tabIndex = m === target ? 0 : -1;
        return target.focus();
      }
      const h = root.querySelector("h1, h2");
      if (h) { h.tabIndex = -1; h.focus(); }
    }

    function rowHtml(i) {
      const action = actionOf(i), label = KINDS[i.kind]?.[1] || i.kind;
      const sub = [i.agent?.nick, i.project, i.priority === "High" && "high priority", i.note].filter(Boolean).join(" · ") || label;
      const who = i.agent?.nick || i.title || label;
      const badge = i.kind === "task_failed" || i.kind === "job_failing" ? ui.statusBadge("failed") : i.kind === "working" ? ui.statusBadge("working") : "";
      return `<button type="button" class="ib-main"><span class="tm-av" style="--c:${esc(i.agent?.color || "#6b6a65")};--s:32px" aria-hidden="true">${esc(who.charAt(0).toUpperCase())}</span>
          <span class="ib-text"><span class="ui-row-title">${esc(i.title || label)}</span><span class="ui-row-sub">${esc(sub)}</span></span></button>
        <button type="button" class="btn small ghost ib-details">Details</button>
        <span class="ib-act">${badge}<button type="button" class="btn small" data-row-act aria-label="${esc(`${action}: ${i.title || label}`)}"${busy.has(keyOf(i)) ? " disabled" : ""}>${action}</button></span>`;
    }

    function render() {
      if (disposed) return;
      const list = items(), loaded = !!state.attention;
      document.querySelector("#ib-pm").textContent = `Message ${state.pm?.agent?.nick || "the project manager"}`;
      const err = document.querySelector("#ib-error"), empty = document.querySelector("#ib-empty");
      err.hidden = !state.attentionError;
      err.textContent = state.attentionError ? `Couldn't load the Inbox: ${state.attentionError}` : "";
      empty.textContent = !loaded ? (state.attentionError ? "" : "Loading…") : list.length ? "" : "Nothing is waiting for you.";
      empty.hidden = !empty.textContent;
      const keys = new Set(list.map(keyOf));
      const focused = document.activeElement?.closest?.(".ib-row")?.dataset.key;
      const order = rowKeys();
      for (const [k, r] of rows) if (!keys.has(k)) { r.li.remove(); rows.delete(k); }
      for (const [g] of GROUPS) {
        const section = root.querySelector(`[data-group="${g}"]`), ul = section.querySelector("ul");
        const mine = list.filter((i) => (KINDS[i.kind]?.[0] || "blocked") === g);
        section.hidden = !mine.length;
        section.querySelector("h2 span").textContent = mine.length;
        mine.forEach((i, n) => {
          const k = keyOf(i), html = rowHtml(i);
          let r = rows.get(k);
          if (!r) {
            const li = document.createElement("li");
            li.className = "ib-row";
            li.dataset.key = k;
            rows.set(k, r = { li, html: "" });
          }
          if (r.html !== html) {
            const part = r.li.contains(document.activeElement) ? document.activeElement.className : null;
            r.li.innerHTML = r.html = html;
            if (part != null) [...r.li.querySelectorAll("button")].find((b) => b.className === part)?.focus();
          }
          if (ul.children[n] !== r.li) {   // moving a node drops its focus
            const had = r.li.contains(document.activeElement) ? document.activeElement : null;
            ul.insertBefore(r.li, ul.children[n] || null);
            had?.focus();
          }
          r.li.classList.toggle("sel", k === open?.key);
        });
      }
      // The focused row is gone: go to its neighbour, unless the panel has the person's attention.
      if (focused && !rows.has(focused)) focusNear(order, focused);
      // One row is in the Tab order; arrows reach the rest.
      const mains = [...root.querySelectorAll(".ib-main")];
      const current = mains.find((b) => b === document.activeElement) || mains.find((b) => b.tabIndex === 0) || mains[0];
      for (const b of mains) b.tabIndex = b === current ? 0 : -1;
      if (!loaded) return;
      const waiting = list.filter((i) => i.kind !== "working"), working = list.length - waiting.length;
      const n = window.sidusNavigation.waiting(state.attention).length + window.sidus.phoneNeeds();
      document.querySelector("#ib-sum").textContent = `${n} ${n === 1 ? "thing needs" : "things need"} you · ${working} working`;
      const fresh = seen ? waiting.filter((i) => !seen.has(keyOf(i))) : [];
      if (fresh.length) document.querySelector("#ib-live").textContent = `${fresh.length} new in Inbox: ${fresh.map((i) => i.title || KINDS[i.kind]?.[1]).join(", ")}`;
      seen = new Set(waiting.map(keyOf));
      follow(list);
    }

    /* The open panel after a refresh: never replaced while someone is using it. */
    function follow(list) {
      if (!open || open.gone) return;
      const i = list.find((x) => keyOf(x) === open.key);
      if (!i) {
        open.gone = true;
        $p(".ui-panel-foot").hidden = true;
        $p(".ib-panel")?.insertAdjacentHTML("afterbegin", `<p class="notice" role="status">This is no longer waiting.</p>`);
      } else if (JSON.stringify(i) !== open.sig && !chat && !panel.el.contains(document.activeElement) && !$p("textarea")?.value) show(i, false);
    }

    function closed() {
      const key = open?.key;
      chat?.dispose(); chat = null;
      open = null;
      for (const r of rows.values()) r.li.classList.remove("sel");
      if (!disposed) (mainOf(key) || root.querySelector(".ib-main"))?.focus();
    }

    const facts = (pairs) => `<dl>${pairs.filter(([, v]) => v).map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
    const act = (name, label, cls = "ghost") => `<button type="button" class="btn ${cls}" data-do="${name}">${label}</button>`;
    const link = (href, label) => `<a class="btn ghost" href="${esc(href)}">${label}</a>`;
    const replyBox = (key, label) => `<label class="field"><span>${label}</span><textarea rows="4" data-reply>${esc(drafts.get(key) || "")}</textarea></label>`;

    async function taskPanel(i, key) {
      const [t, team] = await Promise.all([api(`/api/pm/tasks/${i.id}`), i.kind === "task_approval" ? api("/api/pm/agents") : null]);
      const bits = window.sidus.taskBits, by = team ? Object.fromEntries(team.agents.map((a) => [a.id, a])) : {};
      const merge = i.kind === "merge", approve = t.status === "needs_ok";
      let foot = "";
      if (approve) foot = act("approve", "Approve", "primary") + act("reassign", "Reassign") + act("cancel", "Cancel task");
      else if (i.kind === "task_failed") foot = act("retry", "Retry", "primary") + act("dismiss", "Dismiss");
      else if (i.kind === "task_blocked") foot = act("retry", "Retry", i.tab ? "ghost" : "primary") + act("cancel", "Cancel task");
      else if (i.kind === "working") foot = act("cancel", "Cancel task");
      foot += t.session && i.kind === "working" ? link(`#/t/${encodeURIComponent(t.session)}`, "Open tab") : link(`#/tasks/${t.id}`, "Open task");
      const others = (team?.agents || []).filter((a) => !a.is_pm && a.enabled && a.id !== t.agent && !a.release && !!a.operator === !!t.operator);
      const body = `${facts([["Agent", i.agent && `${i.agent.nick}, ${i.agent.role}`], ["Model", i.model && `${i.model}${TIER[i.tier] ? `, ${TIER[i.tier]}` : ""}`],
          ["Project", i.project], ["Can change", i.access], ["Priority", i.priority]])}
        ${t.risk ? `<h3>${approve || merge ? "Before you approve" : "Risk"}</h3><p class="tm-note">${esc(t.risk)}</p>` : ""}
        <h3>Goal</h3><pre>${esc(t.brief)}</pre>
        ${t.criteria.length ? `<h3>Done when</h3><ul>${t.criteria.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
        ${t.result ? `<h3>Result</h3><pre>${esc(t.result)}</pre>` : ""}
        ${t.unreported ? `<p class="tm-note"><b>Ended without report: not verified</b></p>` : ""}
        ${t.verdict ? `<p class="tm-note"><b>${t.verdict === "approve" ? "Approved" : "Wants changes"}</b></p>` : ""}
        ${t.review && !t.review_of && !approve ? `<p class="tm-note">${bits.reviewText(t, by)}</p>` : ""}
        ${t.tests.length ? `<p class="tm-note muted">Reported by the worker:</p><ul class="tm-tests">${t.tests.map((x) => `<li class="${x.passed ? "ok" : "bad"}"><b>${x.passed ? "Passed" : "Failed"}</b> <code>${esc(x.command)}</code>${x.details ? ` ${esc(x.details)}` : ""}</li>`).join("")}</ul>` : ""}
        ${bits.damageHtml(t, by)}${merge ? bits.checkHtml(t) : ""}
        ${t.merge_note ? `<p class="tm-note">${esc(t.merge_note)}</p>` : ""}
        ${bits.hasBranch(t) ? `<details class="tm-brief" data-load="diff"><summary>${t.files.length} file${t.files.length === 1 ? "" : "s"} on <code>${esc(t.branch)}</code></summary><pre class="tm-diff">Loading…</pre></details>` : ""}
        ${t.started ? `<details class="tm-brief" data-load="calls"><summary>Tool calls</summary><div class="tm-calls">Loading…</div></details>` : ""}
        ${merge && bits.hasBranch(t) ? `<div class="tm-task-actions">${bits.mergeButton(t)}</div>` : ""}
        <div data-reassign hidden><label class="field"><span>Give it to</span><select>${others.map((o) => `<option value="${esc(o.id)}">${esc(o.nick)} (${esc(o.role)})</option>`).join("")}</select></label>
          <button type="button" class="btn" data-do="give"${others.length ? "" : " disabled"}>Reassign and approve</button></div>
        ${i.tab ? `<h3>Reply in its chat</h3><div class="ib-chat"></div>` : ""}`;
      return { body, foot, chatFor: i.tab && { name: i.tab, sid: t.conversation } };
    }

    async function content(i, key) {
      if (["task_approval", "task_blocked", "task_failed", "merge", "working"].includes(i.kind)) return taskPanel(i, key);
      if (i.kind === "question") {
        const d = await api(`/api/pm/threads/${i.id}`);
        return { body: d.messages.map((m) => `<div><h3>${esc(m.sender === "owner" ? "You" : d.agents[m.sender]?.nick || m.sender)}</h3><pre>${esc(m.text)}</pre></div>`).join("") + replyBox(key, "Your answer"),
          foot: act("answer", "Send reply", "primary") + link(`#/conversations/${i.id}`, "Open conversation") };
      }
      if (i.kind === "session") return { body: `<div class="ib-chat"></div>`, foot: link(i.link, "Open chat"), chatFor: { sid: i.id, name: i.tmux } };
      if (i.kind === "job") return { body: `<pre>${esc(i.note || "")}</pre>${i.reply ? replyBox(key, "Your reply") : ""}`,
        foot: (i.reply ? act("job-reply", "Send reply", "primary") : "") + act("job-dismiss", "Dismiss") + link(i.link, "Open") };
      if (i.kind === "job_failing") return { body: `<p>The latest run of ${esc(i.job)} failed.</p>`, foot: act("run", "Retry", "primary") + link(i.link, "Open run log") };
      if (i.kind === "hire") {
        const d = await api("/api/pm/hires"), h = d.hires.find((x) => x.id === i.id);
        if (!h) throw new Error("This hire request is gone.");
        const c = h.config;
        return { body: `${facts([["Asked by", h.requester_nick], ["Reason", h.why], ["Workload", h.workload], ["Estimated monthly cost", h.cost],
          ["Proposed config", window.sidus.taskBits.hireConfig(c, d.options)], ["Soul draft", c.soul], ["Project manager", h.notes]])}
          ${h.thread ? `<p class="tm-note"><a href="#/conversations/${h.thread}">Discussion (thread #${h.thread})</a></p>` : ""}
          <label class="check"><input type="checkbox" data-enable> Enable now</label>`,
          foot: act("hire-approve", "Approve", "primary") + act("hire-decline", "Decline") + link("#/tasks", "Edit on Tasks") };
      }
      if (i.kind === "deploy") {
        const { request } = await api("/api/pm/deploy-request");
        if (!request) throw new Error("This deploy request is gone.");
        return { body: `<ul class="tm-tasks">${window.sidus.taskBits.deployCard(request)}</ul>`, foot: "", deploy: request.id };
      }
      return { body: `<p>${esc(i.title)}</p>`, foot: link(i.kind === "phone" ? "#/phone" : i.link, "Open") };
    }

    async function show(i, focus = true) {
      const key = keyOf(i);
      chat?.dispose(); chat = null;
      const mine = open = { key, item: i, sig: JSON.stringify(i) };
      for (const [k, r] of rows) r.li.classList.toggle("sel", k === key);
      const title = i.title || KINDS[i.kind]?.[1];
      panel.open({ title, body: `<p class="muted">Loading…</p>` });
      if (focus) $p(".ui-panel-close").focus();
      let c;
      try { c = await content(i, key); }
      catch (e) { c = { body: `<p class="error" role="alert">${esc(e.message)}</p>`, foot: "" }; }
      if (disposed || open !== mine) return;
      mine.deploy = c.deploy;
      panel.open({ title, body: `<div class="ib-panel">${ui.statusBadge(KINDS[i.kind][0] === "ok" ? "needs" : i.kind === "working" ? "working" : /failed|failing/.test(i.kind) ? "failed" : "needs",
        i.kind === "working" ? "Working" : KINDS[i.kind][1])}${i.since ? `<span class="muted">${esc(fmt.ago(i.since))}</span>` : ""}${c.body}</div>`, footer: c.foot });
      if (c.chatFor) {
        const s = state.sessions.find((x) => (c.chatFor.sid && x.id === c.chatFor.sid) || (c.chatFor.name && x.tmux?.name === c.chatFor.name));
        const agent = s?.agent || s?.tmux?.agent || "claude";
        chat = window.sidus.sessionChat($p(".ib-chat"), { sid: s?.id || c.chatFor.sid, name: s?.tmux?.name || c.chatFor.name, agent,
          nick: agent === "codex" ? "Codex" : "Claude", openTerminal: () => { location.hash = s?.id ? `#/s/${s.id}` : `#/t/${encodeURIComponent(c.chatFor.name)}`; } });
      }
    }

    const post = (path, body) => api(path, { method: "POST", ...(body ? { body } : {}) });
    const task = (i, verb, body) => post(`/api/pm/tasks/${i.id}/${verb}`, body);

    /* One request: the button is off while it runs, then the Inbox is read again.
       Turning the button off drops its focus, so put focus back: on the same button after a failure, on the next row after success. */
    async function run(i, button, fn, done) {
      const key = keyOf(i), order = rowKeys();
      if (busy.has(key)) return toast("Still working on this one");   // the other button, or a redrawn panel
      const inPanel = panel.el.contains(button);
      const same = !inPanel ? "[data-row-act]" : button.dataset.do ? `[data-do="${button.dataset.do}"]` : `[data-act="${button.dataset.act}"]`;
      const lost = () => { const a = document.activeElement; return !a || a === document.body || a.disabled || !a.isConnected || !!a.closest("[hidden]"); };
      const back = () => {
        if (!lost()) return;
        const b = inPanel ? open?.key === key && panel.el.querySelector(same) : rows.get(key)?.li.querySelector(same);
        if (b && !b.disabled && !b.closest("[hidden]")) b.focus();
        else if (inPanel && open) $p(".ui-panel-close").focus();
        else focusNear(order, key);
      };
      // A refresh during the request can redraw the row disabled, so enable the button now in the DOM too.
      // A retry may have claimed the key since this run's request ended: then its buttons stay off.
      const enable = () => {
        if (busy.has(key)) return;
        const row = rows.get(key)?.li.querySelector("[data-row-act]");
        button.disabled = false;
        if (row) row.disabled = false;
      };
      let failed = false;
      busy.add(key);
      button.disabled = true;
      try {
        const r = await fn();
        drafts.delete(key);
        toast(typeof done === "function" ? done(r) : done);
        if (open?.key === key) { const t = $p("textarea"); if (t) t.value = ""; panel.close(); }
      } catch (e) { failed = true; toast(e.message, 8000); }
      busy.delete(key);   // only here, once: after this the key may belong to a newer run
      if (failed) { enable(); back(); }
      await window.sidus.loadAttention();   // may remove the row or the panel's buttons
      enable();   // an unchanged row is not redrawn
      if (disposed || busy.has(key)) return;   // focus is the newer run's job
      if (failed) back();
      else if (lost() || rows.get(key)?.li.contains(document.activeElement)) focusNear(order, key);
    }
    const retried = (r) => `Started again as #${r.id}`;

    function rowAction(i, button) {
      const action = actionOf(i);
      if (i.kind === "working") location.hash = i.link;
      else if (i.kind === "phone") location.hash = "#/phone";
      else if (i.kind === "task_approval") run(i, button, () => task(i, "approve", {}), "Approved");
      else if (action === "Retry" && i.kind === "job_failing") run(i, button, () => post(`/api/agents/a/${encodeURIComponent(i.job)}/run`), "Started again");
      else if (action === "Retry") run(i, button, () => task(i, "retry"), retried);
      else if (action === "Dismiss") run(i, button, () => post(`/api/agents/events/${i.id}/dismiss`), "Dismissed");
      else show(i);
    }

    async function panelAction(b) {
      if (!open) return;
      const i = open.item, name = b.dataset.do || b.dataset.act;
      const text = $p("textarea[data-reply]")?.value.trim();
      if (["answer", "job-reply"].includes(name) && !text) return toast("Write a reply first");
      if (name === "reassign") { $p("[data-reassign]").hidden = false; $p("[data-reassign] select").focus(); return; }
      if (name === "approve") return run(i, b, () => task(i, "approve", {}), "Approved");
      if (name === "give") return run(i, b, () => task(i, "approve", { agent: $p("[data-reassign] select").value }), "Reassigned and approved");
      if (name === "cancel") {
        if (!(await ui.confirm(`Cancel task #${i.id}? Changes so far stay on its branch.`, { title: "Cancel task", confirmLabel: "Cancel task", cancelLabel: "Keep it", danger: true }))) return;
        return run(i, b, () => task(i, "cancel"), "Cancelled");
      }
      if (name === "retry") return run(i, b, () => task(i, "retry"), retried);
      if (name === "dismiss") return run(i, b, () => post(`/api/integrations/attention/failed/${i.id}/dismiss`), "Dismissed");
      if (name === "merge") return run(i, b, () => task(i, "merge"), "Merged");
      if (name === "test-again") return run(i, b, () => task(i, "test-again"), "Testing again");
      if (name === "answer") return run(i, b, () => post(`/api/pm/threads/${i.id}/reply`, { text }), "Sent");
      if (name === "job-reply") return run(i, b, () => post(`/api/agents/events/${i.id}/reply`, { text }), "Sent");
      if (name === "job-dismiss") return run(i, b, () => post(`/api/agents/events/${i.id}/dismiss`), "Dismissed");
      if (name === "run") return run(i, b, () => post(`/api/agents/a/${encodeURIComponent(i.job)}/run`), "Started again");
      if (name === "hire-approve") return run(i, b, () => post(`/api/pm/hires/${i.id}/approve`, { enable_now: $p("[data-enable]").checked }), "Hired");
      if (name === "hire-decline") {
        const reason = prompt(`Decline the hire request for ${i.title}? Reason (optional):`);
        if (reason !== null) run(i, b, () => post(`/api/pm/hires/${i.id}/decline`, { reason }), "Declined");
        return;
      }
      if (name?.startsWith("deploy-")) {
        const id = open.deploy, verb = name.slice(7);
        return run(i, b, () => post(`/api/pm/deploy-request/${id}/${verb}`), verb === "approve" ? "Deploying. Sidus restarts in a moment." : "Dismissed");
      }
    }

    root.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      if (panel.el.contains(b)) { if (b.dataset.do || (b.dataset.act && b.dataset.act !== "menu")) panelAction(b); return; }
      const key = b.closest(".ib-row")?.dataset.key, i = items().find((x) => keyOf(x) === key);
      if (!i) return;
      if (b.dataset.rowAct !== undefined) rowAction(i, b);
      else show(i);
    });
    root.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !e.defaultPrevented && !panel.el.contains(e.target)) return panel.close();   // inside, the panel closes itself
      if (!["ArrowUp", "ArrowDown"].includes(e.key) || !e.target.closest(".ib-row")) return;
      const mains = [...root.querySelectorAll(".ib-main")], at = mains.indexOf(e.target.closest(".ib-row").querySelector(".ib-main"));
      const next = mains[at + (e.key === "ArrowDown" ? 1 : -1)];
      e.preventDefault();
      if (!next) return;
      for (const m of mains) m.tabIndex = m === next ? 0 : -1;
      next.focus();
    });
    root.addEventListener("input", (e) => { if (open && e.target.matches("[data-reply]")) drafts.set(open.key, e.target.value); });
    root.addEventListener("toggle", async (e) => {
      const el = e.target, what = el.dataset?.load;
      if (!what || !el.open || el.dataset.done || !open) return;
      el.dataset.done = "1";
      const out = el.querySelector(what === "diff" ? "pre" : ".tm-calls");
      try {
        const r = await api(`/api/pm/tasks/${open.item.id}/${what}`), bits = window.sidus.taskBits;
        out.innerHTML = what === "diff" ? bits.diffHtml(r.diff || "No changes.") : bits.callsHtml(r);
      } catch (ex) { out.textContent = ex.message; delete el.dataset.done; }
    }, true);

    render();
    window.sidus.loadAttention();
    return { onAttention: render, dispose() { disposed = true; chat?.dispose(); } };
  }

  window.sidus.inboxView = inboxView;
})();
