/* #/board: backlog items and tasks in columns the server works out from their state, filtered by sprint
   (milestone), with forms for goals and milestones, and the Inbox of incoming webhooks. Only there while planning is on. */
(() => {
  const { api, esc, fmt, toast, topbar, setMain, state } = window.sidus;

  const PRIORITY = { 1: "High", 2: "Normal", 3: "Low" };
  const PLAN = { open: "Open", done: "Done", dropped: "Dropped" };
  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const SHOWN = 30;   // Done cards shown until asked for more
  const KEY = "sidus.board.sprint";

  const options = (list, cur) => list.map(([v, label]) => `<option value="${esc(v)}"${String(v) === String(cur ?? "") ? " selected" : ""}>${esc(label)}</option>`).join("");
  const dates = (m) => (m.starts || m.due ? ` (${m.starts || "…"} to ${m.due || "…"})` : "");
  // Cancelled work doesn't count; failed work isn't done.
  const progress = (cards) => {
    const counted = cards.filter((c) => c.status !== "cancelled");
    const done = counted.filter((c) => c.column === "done" && c.status === "done").length;
    return `<span class="bd-progress"><progress max="${counted.length || 1}" value="${done}" aria-label="Progress"></progress> ${done} of ${counted.length} done</span>`;
  };

  /* Draws into #bd, which the project page provides. project: a project id, "none", or nothing for all work. */
  function boardView(project) {
    if (!project) setMain(`${topbar("Board")}<div class="scroll"><div class="page tm-page bd-page" id="bd"><p class="muted">Loading…</p></div></div>`);
    const url = `/api/pm/board${project ? `?project=${project}` : ""}`;
    const title = project ? "" : `<div class="page-head"><h1>Board</h1></div>`;
    const projects = () => state.projects || [];
    const inProject = (g) => !project || (project === "none" ? !projects().some((p) => p.id === g.project_id) : g.project_id === Number(project));
    const scoped = () => data.goals.filter(inProject);
    let disposed = false, data = null, drawn = "", allDone = false, sprint = "";
    try { sprint = localStorage.getItem(KEY) || ""; } catch {}
    const root = () => document.getElementById("bd");
    const milestones = () => data.goals.flatMap((g) => g.milestones.map((m) => ({ ...m, goalTitle: g.title })));
    const inSprint = (c, id) => (!id ? true : id === "none" ? c.milestone == null : String(c.milestone) === id);

    // A card's menu chosen from but not saved yet: the keyboard saves on Enter or on leaving it.
    const unsaved = (el) => !!el?.matches?.(".bd-card select") && !el.selectedOptions[0]?.defaultSelected;
    const isOpen = (el) => { try { return !!el?.matches("#bd select:open"); } catch { return false; } };
    let keyed = false, drawing = false;

    async function load() {
      // don't redraw under someone's hands
      if (data && document.querySelector("#dialog[open]")) return;
      let next;
      try { next = await api(url); }
      catch (e) {
        if (!disposed) { drawn = ""; root().innerHTML = title + (e.message === "Not found"
          ? `<div class="ui-empty"><p class="ui-empty-title">Planning is off</p><p class="ui-empty-body">The board shows this project's work in columns. Turn planning on in <a href="#/settings">Settings</a> under Automation.</p></div>`
          : `<p>${esc(e.message)}</p>`); }
        return;
      }
      if (disposed) return;
      data = next;
      draw();
    }

    function card(c, picks) {
      const href = c.type === "task" ? `#/tasks/${c.id}` : "#/tasks";
      const name = c.type === "task" ? `task ${c.id}` : `backlog item ${c.id}`;
      const meta = [c.type === "task" ? `${STATUS[c.status] || c.status} · ${c.agent}` : "Backlog", c.due && `due ${c.due}`].filter(Boolean);
      const reviews = (c.reviews || []).map((r) => `<li><a href="#/tasks/${r.id}">#${r.id} ${esc(r.title)}</a> <span class="muted">${esc(r.verdict === "approve" ? "approves" : r.verdict === "changes" ? "wants changes" : STATUS[r.status] || r.status)}</span></li>`).join("");
      return `<li class="bd-card${c.status === "failed" ? " failed" : ""}" data-type="${c.type}" data-id="${c.id}">
        <a class="bd-title" href="${href}">${c.type === "task" ? `#${c.id} ` : ""}${esc(c.title)}</a>
        <span class="muted">${esc(meta.join(" · "))}</span>
        ${reviews ? `<ul class="bd-reviews">${reviews}</ul>` : ""}
        <div class="bd-picks">
          ${c.type === "backlog" ? `<select data-field="project_id" aria-label="Project of ${name}">${options([["", "No project"], ...projects().map((p) => [p.id, p.name])], c.project)}</select>` : ""}
          <select data-field="milestone" aria-label="Milestone of ${name}">${options(picks, c.milestone)}</select>
          <select data-field="priority" aria-label="Priority of ${name}">${options(Object.entries(PRIORITY), c.priority)}</select>
        </div></li>`;
    }

    function inbox({ deliveries, count }) {
      if (!count) return "";
      return `<section class="ag-card bd-inbox" aria-labelledby="bd-h-inbox"><h2 id="bd-h-inbox">Inbox <span class="muted">${Number(count)}</span></h2>
        <ul>${deliveries.map((x) => `<li class="bd-note"><b>${esc(x.hook)}, delivery ${Number(x.id)}</b> <span class="muted">${esc(fmt.ago(x.received))}</span>
          ${window.sidus.hookPayload(x.payload)}
          <div class="bd-row"><button class="btn small" type="button" id="bd-keep-${Number(x.id)}" data-keep="${Number(x.id)}" aria-label="Add delivery ${Number(x.id)} to the backlog">Add to backlog</button>
          <button class="btn small ghost" type="button" id="bd-drop-${Number(x.id)}" data-drop="${Number(x.id)}" aria-label="Dismiss delivery ${Number(x.id)}">Dismiss</button></div></li>`).join("")}</ul>
        ${deliveries.length < count ? `<p class="muted">The newest ${deliveries.length} are shown.</p>` : ""}</section>`;
    }

    async function closeDelivery(id, body = {}) {
      await api(`/api/pm/inbox/${id}`, { method: "POST", body });
      toast(body.backlog ? "Added to the backlog" : "Dismissed");
      load();
    }

    function keep(id) {
      const x = data.inbox.deliveries.find((d) => d.id === id);
      const dlg = document.querySelector("#dialog");
      dlg.innerHTML = `<form class="tm-form" method="dialog"><h2>Add to backlog</h2>
        ${window.sidus.hookPayload(x.payload)}
        <label>Backlog item<textarea name="text" rows="5" maxlength="2000" required>${esc(x.suggested)}</textarea></label>
        <p class="muted">Agents read the backlog, so free text from the sender is left out. Add what matters in your own words.</p>
        <p class="error" role="alert"></p>
        <div class="dialog-actions"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Add</button></div></form>`;
      const f = dlg.querySelector("form");
      dlg.querySelector("[data-close]").onclick = () => dlg.close();
      f.onsubmit = async (e) => {
        e.preventDefault();
        const backlog = f.elements.text.value;
        dlg.close();   // load() waits for an open dialog
        try { await closeDelivery(id, { backlog }); } catch (ex) { toast(ex.message, 6000); }
      };
      dlg.showModal();
    }

    function draw(force = false) {
      const all = milestones(), goals = scoped(), mine = all.filter((m) => goals.some((g) => g.id === m.goal));
      if (sprint && sprint !== "none" && !mine.some((m) => String(m.id) === sprint)) sprint = "";
      const json = JSON.stringify([data, sprint, allDone, projects()]);
      if (!force && (json === drawn || isOpen(document.activeElement))) return;   // an open menu would close
      drawn = json;
      const held = document.activeElement?.closest?.("#bd");
      const at = held && document.activeElement;
      const focus = at && (at.id ? `#${at.id}` : at.closest(".bd-card")
        ? `.bd-card[data-type="${at.closest(".bd-card").dataset.type}"][data-id="${at.closest(".bd-card").dataset.id}"] ${at.dataset.field ? `[data-field="${at.dataset.field}"]` : "a"}`
        : at.dataset.edit ? `[data-edit="${at.dataset.edit}"][data-item="${at.dataset.item || ""}"]` : null);
      const pending = unsaved(at) ? at.value : null;
      const goalsOpen = root().querySelector(".bd-goals")?.open;
      const picks = [["", "No milestone"], ...all.map((m) => [m.id, `${m.goalTitle} / ${m.title}${m.status === "open" ? "" : ` (${PLAN[m.status]})`}`])];
      const shown = data.cards.filter((c) => inSprint(c, sprint));
      const edit = (kind, id, label) => `<button class="btn small ghost" type="button" data-edit="${kind}" data-item="${id}" aria-label="Edit ${esc(label)}">Edit</button>`;
      const goalList = goals.map((g) => `<li><div class="bd-row"><b>${esc(g.title)}</b><span class="muted">${esc(PLAN[g.status])}${g.due ? ` · due ${esc(g.due)}` : ""}</span>${edit("goal", g.id, `goal ${g.title}`)}</div>
        <ul>${g.milestones.map((m) => `<li class="bd-row"><span>${esc(m.title)}</span><span class="muted">${esc(PLAN[m.status] + dates(m))}</span>${progress(data.cards.filter((c) => inSprint(c, String(m.id))))}${edit("milestone", m.id, `milestone ${m.title}`)}</li>`).join("")}</ul></li>`).join("");
      drawing = true;   // replacing a focused menu isn't leaving it
      root().innerHTML = `${title}
        <div class="bd-bar">
          <label>Sprint <select id="bd-sprint">${options([["", "All work"], ["none", "No milestone"], ...mine.map((m) => [m.id, `${m.goalTitle} / ${m.title}${dates(m)}`])], sprint)}</select></label>
          ${progress(shown)}
          <button class="btn small" type="button" id="bd-new-goal" data-edit="goal">New goal</button>
          <button class="btn small" type="button" id="bd-new-milestone" data-edit="milestone"${goals.length ? "" : " disabled"}>New milestone</button>
        </div>
        <details class="ag-card bd-goals"${goalsOpen ? " open" : ""}><summary>Goals and milestones <span class="muted">${goals.length}</span></summary>
          <ul class="bd-goal-list">${goalList || `<li class="muted">No goals yet. A goal with milestones groups tasks into sprints: add one with New goal.</li>`}</ul></details>
        ${inbox(data.inbox)}
        ${data.cards.length ? "" : `<div class="ui-empty"><p class="ui-empty-title">Nothing on this board</p><p class="ui-empty-body">Backlog items and tasks of this project appear here.</p><div class="ui-empty-act"><a class="btn small" href="#/${project ? `projects/${project}/` : ""}tasks">Add to the backlog</a></div></div>`}
        <div class="bd-cols">${data.columns.map(([id, label]) => {
          const list = shown.filter((c) => c.column === id);
          const cut = id === "done" && !allDone ? list.slice(0, SHOWN) : list;
          return `<section class="bd-col${list.length ? "" : " bd-none"}" aria-labelledby="bd-h-${id}"><h2 id="bd-h-${id}">${esc(label)} <span class="muted">${list.length}</span></h2>
            <ul>${cut.map((c) => card(c, picks)).join("")}</ul>
            ${cut.length < list.length ? `<button class="btn small ghost" type="button" id="bd-more">Show ${list.length - cut.length} more</button>` : ""}</section>`;
        }).join("")}</div>`;
      drawing = false;
      if (!focus) return;
      const next = root().querySelector(focus);
      (next || root().querySelector("#bd-sprint")).focus();
      if (next && pending !== null && [...next.options].some((o) => o.value === pending)) next.value = pending;
    }

    function form(kind, id) {
      const goal = kind === "goal";
      const item = (goal ? data.goals : milestones()).find((x) => x.id === id) || { status: "open", priority: 2 };
      const dlg = document.querySelector("#dialog");
      const date = (name, label) => `<label>${label}<input type="date" name="${name}" value="${esc(item[name] || "")}"></label>`;
      const open = scoped().find((g) => g.status === "open") || scoped()[0];
      dlg.innerHTML = `<form class="tm-form" method="dialog"><h2>${id ? "Edit" : "New"} ${kind}</h2>
        ${goal ? "" : `<label>Goal<select name="goal">${options((id ? data.goals : scoped()).map((g) => [g.id, g.title]), item.goal ?? open?.id)}</select></label>`}
        <label>Title<input name="title" maxlength="200" required value="${esc(item.title || "")}"></label>
        ${goal ? `<label>Project<select name="project_id">${options([["", "No project"], ...projects().map((p) => [p.id, p.name])], id ? item.project_id : project === "none" ? "" : project)}</select></label>` : ""}
        <label>Note<textarea name="note" rows="3" maxlength="10000">${esc(item.note || "")}</textarea></label>
        ${goal ? "" : date("starts", "Starts")}${date("due", "Due")}
        <label>Priority<select name="priority">${options(Object.entries(PRIORITY), item.priority)}</select></label>
        <label>Status<select name="status">${options(Object.entries(PLAN), item.status)}</select></label>
        <p class="error" role="alert"></p>
        <div class="dialog-actions"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Save</button></div></form>`;
      const f = dlg.querySelector("form");
      dlg.querySelector("[data-close]").onclick = () => dlg.close();
      f.onsubmit = async (e) => {
        e.preventDefault();
        const body = Object.fromEntries(new FormData(f));
        body.priority = Number(body.priority);
        for (const k of ["starts", "due"]) if (k in body) body[k] = body[k] || null;
        if (goal) body.project_id = Number(body.project_id) || null; else body.goal = Number(body.goal);
        try {
          await api(`/api/pm/${kind}s${id ? `/${id}` : ""}`, { method: id ? "PATCH" : "POST", body });
          dlg.close(); toast("Saved"); load();
        } catch (ex) { f.querySelector(".error").textContent = ex.message; }
      };
      dlg.showModal();
    }

    function onChange(e) {
      const el = e.target;
      if (el.id === "bd-sprint") {
        sprint = el.value;
        try { localStorage.setItem(KEY, sprint); } catch {}
        draw();
        return;
      }
      if (!keyed) save(el);
    }

    async function save(el) {
      if (!unsaved(el)) return;
      el.selectedOptions[0].defaultSelected = true;   // so Enter and then leaving saves once
      const c = el.closest(".bd-card");
      const path = c.dataset.type === "task" ? `tasks/${c.dataset.id}/plan` : `backlog/${c.dataset.id}`;
      try {
        await api(`/api/pm/${path}`, { method: "PATCH", body: { [el.dataset.field]: el.value ? Number(el.value) : null } });
        toast("Saved");
      } catch (ex) { toast(ex.message, 6000); }
      try { data = await api(url); } catch { return; }
      if (!disposed) draw(true);
    }
    function onKey(e) {
      const el = e.target;
      if (!el.matches(".bd-card select")) return;
      if (e.key === "Escape") el.value = [...el.options].find((o) => o.defaultSelected)?.value ?? el.value;
      else keyed = true;
    }
    function onLeave(e) {
      // still the active element: only the window lost focus
      if (!drawing && document.activeElement !== e.target) save(e.target);
    }
    function onClick(e) {
      if (e.target.closest("#bd-more")) { allDone = true; draw(); return; }
      const note = e.target.closest("button[data-keep], button[data-drop]");
      if (note?.dataset.keep) { keep(Number(note.dataset.keep)); return; }
      if (note) { closeDelivery(Number(note.dataset.drop)).catch((ex) => toast(ex.message, 6000)); return; }
      const b = e.target.closest("button[data-edit]");
      if (b) form(b.dataset.edit, Number(b.dataset.item) || 0);
    }

    root().addEventListener("change", onChange);
    root().addEventListener("click", onClick);
    root().addEventListener("keydown", onKey);
    // a list opened by keyboard takes the Enter keydown itself
    root().addEventListener("keyup", (e) => { if (e.key === "Enter") save(e.target); });
    root().addEventListener("pointerdown", () => { keyed = false; });
    root().addEventListener("focusout", onLeave);
    const timer = setInterval(() => { if (!document.hidden) load(); }, 10000);
    load();
    return { onSessions() { if (data && !disposed) draw(); }, dispose() { disposed = true; clearInterval(timer); } };
  }

  window.sidus.boardView = boardView;   // #/board itself redirects to the projects
})();
