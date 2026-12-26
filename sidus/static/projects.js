/* Projects: the #/projects page, the create/edit dialog and the sidebar folders. */
(() => {
  const { api, esc, toast, setMain, topbar, toggleSide, state, loadSessions, moveChat } = window.sidus;
  const $ = (s, root = document) => root.querySelector(s);
  const COLORS = ["#c2613f", "#0f8a6d", "#4b6bd6", "#8a5bd6", "#b0851f", "#c2466f"];
  const KEY = "sidus.projects.collapsed";
  const folded = () => { try { return new Set(JSON.parse(localStorage.getItem(KEY)) || []); } catch { return new Set(); } };
  const swatch = (p) => `<span class="pj-swatch" style="background:${esc(p.color || "var(--text-3)")}"></span>`;

  function dialog(project, done) {
    const p = project || { name: "", instructions: "", folder: "", color: COLORS[state.projects.length % COLORS.length] };
    const dlg = $("#dialog");
    const folders = [...new Set([...(state.me?.workspaces || []), ...state.sessions.map((s) => s.cwd)].filter(Boolean))].slice(0, 30);
    dlg.innerHTML = `<form method="dialog" id="pj-form">
      <h2>${project ? "Edit project" : "New project"}</h2>
      <label class="field"><span>Name</span><input type="text" id="pj-name" maxlength="60" required value="${esc(p.name)}"></label>
      <label class="field"><span>Instructions <small>(optional, added to new Claude Code chats)</small></span>
        <textarea id="pj-instructions" rows="7" maxlength="8000">${esc(p.instructions)}</textarea></label>
      <label class="field"><span>Folder <small>(optional, default for new chats)</small></span>
        <input type="text" id="pj-folder" list="pj-folders" spellcheck="false" value="${esc(p.folder)}">
        <datalist id="pj-folders">${folders.map((f) => `<option value="${esc(f)}">`).join("")}</datalist></label>
      <label class="field"><span>Color</span><input type="color" id="pj-color" value="${esc(p.color || COLORS[0])}"></label>
      <p class="error" id="pj-err"></p>
      <div class="dialog-actions">${project ? `<button type="button" class="btn danger" id="pj-delete">Delete</button>` : ""}
        <button type="button" class="btn" id="pj-cancel">Cancel</button><button class="btn primary" type="submit">Save</button></div></form>`;
    dlg.showModal();
    const finish = async () => { dlg.close(); await loadSessions(); done?.(); };
    $("#pj-cancel").addEventListener("click", () => dlg.close());
    $("#pj-delete")?.addEventListener("click", async () => {
      if (!(await window.sidus.ui.confirm(`Delete the project "${project.name}"? Its chats are kept, ungrouped.`, { title: "Delete project", confirmLabel: "Delete", danger: true }))) return;
      try { await api(`/api/projects/${project.id}`, { method: "DELETE" }); await finish(); }
      catch (e) { $("#pj-err").textContent = e.message; }
    });
    $("#pj-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = Object.fromEntries(["name", "instructions", "folder", "color"].map((k) => [k, $(`#pj-${k}`).value]));
      try {
        await api(project ? `/api/projects/${project.id}` : "/api/projects", { method: project ? "PATCH" : "POST", body });
        await finish();
      } catch (err) { $("#pj-err").textContent = err.message; }
    });
  }

  /* The sidebar's folders. Returns their HTML and the chats that are in none. */
  function sidebar(items, row) {
    if (!state.projects.length) return { html: "", loose: items };
    const ids = new Set(state.projects.map((p) => p.id)), closed = folded();
    let html = `<div class="group-label">Projects <button type="button" class="pj-btn" data-pj-new title="New project" aria-label="New project">${window.sidus.ui.icon("plus", 16)}</button></div>`;
    for (const p of state.projects) {
      const chats = items.filter((s) => s.project_id === p.id).sort((a, b) => !!b.tmux - !!a.tmux);
      if (state.q && !chats.length) continue;
      const open = !!state.q || !closed.has(p.id);
      const st = ["waiting", "busy"].find((x) => chats.some((s) => window.sidus.liveStatus(s) === x)) || "";
      html += `<div class="pj-head"><button type="button" class="pj-fold" data-pj-fold="${p.id}" aria-expanded="${open}">
          <span aria-hidden="true">${open ? "▾" : "▸"}</span>${swatch(p)}<span class="pj-name">${esc(p.name)}</span>
          <span class="muted">${chats.length}</span>${open || !st ? "" : `<span class="dot ${st}"></span>`}</button>
        <button type="button" class="pj-btn" data-pj-edit="${p.id}" title="Rename, edit or delete" aria-label="Edit ${esc(p.name)}">${window.sidus.ui.icon("more", 16)}</button></div>`;
      if (open) html += `<div class="pj-chats">${chats.map(row).join("") || window.sidus.ui.emptyState({ title: "No chats" })}</div>`;
    }
    return { html, loose: items.filter((s) => !ids.has(s.project_id)) };
  }

  $("#session-list").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const d = b.dataset;
    if (d.pjFold) {
      const closed = folded(), id = +d.pjFold;
      if (!closed.delete(id)) closed.add(id);
      try { localStorage.setItem(KEY, JSON.stringify([...closed])); } catch {}
      window.sidus.renderSidebar();
    } else if (d.pjEdit) { toggleSide(false); dialog(state.projects.find((p) => p.id === +d.pjEdit)); }
    else if (d.pjNew !== undefined) { toggleSide(false); dialog(); }
    else if (d.suggest) moveChat(d.suggest, +d.project);
  });

  const { ui, sessionHref } = window.sidus;
  const byId = (id) => state.projects.find((p) => p.id === id);
  const chatsOf = (id) => state.sessions.filter((s) => (id ? s.project_id === id : !byId(s.project_id)));

  function view() {
    setMain(`${topbar("Projects")}<div class="scroll"><div class="page"><div class="page-head"><h1>Projects</h1>
      <button type="button" class="btn primary" id="pj-add">New project</button></div><div id="pj-list" class="pj-list"></div></div></div>`);
    const list = $("#pj-list");
    let html = "";
    const count = (id) => { const n = chatsOf(id).length; return `${n} chat${n === 1 ? "" : "s"}`; };
    function render() {
      const cards = state.projects.map((p) => `<div class="card"><h2><a href="#/projects/${p.id}">${swatch(p)} ${esc(p.name)}</a><button type="button" class="btn small" data-id="${p.id}">Edit</button></h2>
          <p class="muted">${count(p.id)}${p.folder ? ` · ${esc(p.folder)}` : ""}</p>
          <p><a href="#/projects/${p.id}/board">Board</a> · <a href="#/projects/${p.id}/tasks">Tasks</a></p></div>`).join("")
        || ui.emptyState({ title: "No projects yet", body: "A project groups chats and tasks by folder, with its own board, instructions and context. Create one with New project." });
      const next = `${cards}<div class="card"><h2><a href="#/projects/none">No project</a></h2><p class="muted">${count(null)} · work that belongs to no project</p></div>`;
      if (next !== html) list.innerHTML = html = next;
    }
    $("#pj-add").addEventListener("click", () => dialog(null, render));
    list.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-id]");
      if (b) dialog(byId(+b.dataset.id), render);
    });
    render();
    loadSessions().catch((e) => toast(e.message));
    return { onSessions: render, dispose() {} };
  }

  const TABS = [["", "Overview"], ["board", "Board"], ["tasks", "Tasks"], ["chats", "Chats"], ["context", "Context"]];

  function projectView(key, tab = "") {
    const id = key === "none" ? null : Number(key);
    setMain(`${topbar("Project")}<div class="inbox work"><div class="scroll"><div class="page${tab === "board" ? " bd-page" : ""}">
      <div class="ag-back"><a href="#/projects">← Projects</a></div>
      <div class="page-head"><h1 id="pj-title"></h1>${id ? `<button type="button" class="btn small" id="pj-edit">Edit</button>` : ""}</div>
      <nav class="pj-tabs" aria-label="Project pages">${TABS.map(([t, label]) => `<a href="#/projects/${key}${t ? `/${t}` : ""}"${t === tab ? ' aria-current="page"' : ""}>${label}</a>`).join("")}</nav>
      <div ${tab === "board" ? 'id="bd" class="tm-page"' : tab === "tasks" ? 'id="tm" class="tm-page"' : 'id="pj-body" class="pj-list"'}><p class="muted">Loading…</p></div></div></div></div>`);
    let disposed = false, loaded = false, html = "", tasks = null, context = null;
    const body = () => $("#pj-body");
    const newChat = `<a class="btn small" href="#/new">New chat</a>`;
    const askPm = `<a class="btn small primary" href="#/pm">Message the project manager</a>`;

    function overview(p) {
      const chats = chatsOf(id), open = (tasks || []).filter((t) => ["needs_ok", "needs_you", "waiting", "queued", "running"].includes(t.status));
      return `${p ? `<div class="card"><h2>Folder</h2><p class="muted">${esc(p.folder || "None yet. Set one with Edit, so chats and tasks in it belong here.")}</p>
          <h2>Instructions</h2><p class="pj-text">${esc(p.instructions || "None yet. Instructions are added to this project's new Claude Code chats: add them with Edit.")}</p></div>`
        : `<div class="card"><p class="muted">Chats, tasks and backlog items that belong to no project. A task belongs to one through its milestone's goal, else its folder.</p></div>`}
        <div class="card"><h2>Work</h2>${tasks && !tasks.length && !chats.length
          ? ui.emptyState({ title: "Nothing here yet", body: "Chats and tasks of this project are counted here.", action: `${askPm} ${newChat}` })
          : `<p><a href="#/projects/${key}/tasks">${tasks ? `${tasks.length} task${tasks.length === 1 ? "" : "s"}, ${open.length} open` : "Tasks"}</a></p>
             <p><a href="#/projects/${key}/chats">${chats.length} chat${chats.length === 1 ? "" : "s"}</a></p>`}</div>`;
    }
    const chats = () => chatsOf(id).map((s) => ui.listRow({ title: esc(s.title || s.project || "Chat"), subtitle: esc(s.cwd || ""), href: sessionHref(s) })).join("")
      || ui.emptyState({ title: "No chats here yet", body: "Chats moved into this project, and new chats you start in it, are listed here.", action: newChat });
    const contextTab = () => {
      if (!id) return ui.emptyState({ title: "No context file", body: "Context files belong to a project. The global one applies everywhere.", action: `<a class="btn small" href="#/context">Open global context</a>` });
      if (!context) return `<p class="muted">Loading…</p>`;
      return `<div class="card"><p class="muted">Notes agents read about this project: what it is, how to build it, decisions.</p>${window.sidus.context.card(id, context)}</div>`;
    };

    function render() {
      if (disposed) return;
      const p = byId(id);
      $("#pj-title").textContent = id ? p?.name || (loaded ? "Project not found" : "Project") : "No project";
      if (tab === "board" || tab === "tasks") return;
      const el = body();
      if (el.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
      const next = id && !p ? (loaded ? ui.emptyState({ title: "This project doesn't exist", action: `<a class="btn small" href="#/projects">All projects</a>` }) : `<p class="muted">Loading…</p>`)
        : tab === "chats" ? chats() : tab === "context" ? contextTab() : overview(p);
      if (next !== html) el.innerHTML = html = next;
    }
    const loadContext = () => api("/api/context").then((c) => { context = c; render(); }).catch((e) => toast(e.message));

    $("#pj-edit")?.addEventListener("click", () => byId(id) && dialog(byId(id), () => { if (!byId(id)) location.hash = "#/projects"; else render(); }));
    const sub = tab === "board" ? window.sidus.boardView(key) : tab === "tasks" ? window.sidus.tasksView(undefined, { project: id }) : null;
    if (tab === "context") {
      body().addEventListener("click", (e) => {
        const c = e.target.closest("[data-ctx-create]");
        if (c) window.sidus.context.link(+c.dataset.ctxCreate).then((file) => { location.hash = window.sidus.context.href(file); }, (err) => toast(err.message));
      });
      body().addEventListener("change", (e) => {
        const d = e.target.dataset;
        if (!d.ctxLink || !e.target.value) return;
        const file = e.target.value;
        e.target.blur();
        window.sidus.context.link(+d.ctxLink, file).then(loadContext, (err) => toast(err.message));
      });
      if (id) loadContext();
    }
    if (!tab) api("/api/pm/tasks?limit=1000").then((r) => { tasks = r.tasks.filter((t) => (t.project ?? null) === id); render(); }).catch((e) => toast(e.message));
    render();
    loadSessions().then(() => { loaded = true; render(); }).catch((e) => toast(e.message));
    return { onSessions: () => { loaded = true; render(); sub?.onSessions?.(); }, dispose() { disposed = true; sub?.dispose(); } };
  }

  window.sidus.projects = { sidebar, dialog };
  window.sidus.registerRoute(/^#\/projects\/?$/, () => view());
  window.sidus.registerRoute(/^#\/projects\/(\d+|none)(?:\/(board|tasks|chats|context))?$/, (m) => projectView(m[1], m[2]));
})();
