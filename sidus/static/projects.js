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
      if (!confirm(`Delete the project "${project.name}"? Its chats are kept, ungrouped.`)) return;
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
    let html = `<div class="group-label">Projects <button type="button" class="pj-btn" data-pj-new title="New project" aria-label="New project">+</button></div>`;
    for (const p of state.projects) {
      const chats = items.filter((s) => s.project_id === p.id).sort((a, b) => !!b.tmux - !!a.tmux);
      if (state.q && !chats.length) continue;
      const open = !!state.q || !closed.has(p.id);
      const st = ["waiting", "busy"].find((x) => chats.some((s) => window.sidus.liveStatus(s) === x)) || "";
      html += `<div class="pj-head"><button type="button" class="pj-fold" data-pj-fold="${p.id}" aria-expanded="${open}">
          <span aria-hidden="true">${open ? "▾" : "▸"}</span>${swatch(p)}<span class="pj-name">${esc(p.name)}</span>
          <span class="muted">${chats.length}</span>${open || !st ? "" : `<span class="dot ${st}"></span>`}</button>
        <button type="button" class="pj-btn" data-pj-edit="${p.id}" title="Rename, edit or delete" aria-label="Edit ${esc(p.name)}">⋯</button></div>`;
      if (open) html += `<div class="pj-chats">${chats.map(row).join("") || `<div class="empty">No chats</div>`}</div>`;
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

  function view() {
    setMain(`${topbar("Projects")}<div class="scroll"><div class="page"><div class="page-head"><h1>Projects</h1>
      <button type="button" class="btn primary" id="pj-add">New project</button></div><div id="pj-list" class="pj-list"></div></div></div>`);
    const list = $("#pj-list");
    let html = "", context = null;
    const loadContext = () => api("/api/context").then((c) => { context = c; render(); }).catch((e) => toast(e.message));
    function render() {
      if (list.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
      const next = state.projects.map((p) => {
        const n = state.sessions.filter((s) => s.project_id === p.id).length;
        return `<div class="card"><h2><span>${swatch(p)} ${esc(p.name)}</span><button type="button" class="btn small" data-id="${p.id}">Edit</button></h2>
          <p class="muted">${n} chat${n === 1 ? "" : "s"}${p.folder ? ` · ${esc(p.folder)}` : ""}</p>
          ${p.instructions ? `<p class="pj-text">${esc(p.instructions.slice(0, 300))}${p.instructions.length > 300 ? "…" : ""}</p>` : ""}
          ${window.sidus.context.card(p.id, context)}</div>`;
      }).join("") || `<p class="muted">No projects.</p>`;
      if (next !== html) list.innerHTML = html = next;
    }
    const changed = () => { render(); loadContext(); };
    $("#pj-add").addEventListener("click", () => dialog(null, changed));
    list.addEventListener("click", (e) => {
      const b = e.target.closest("[data-id]");
      if (b) dialog(state.projects.find((p) => p.id === +b.dataset.id), changed);
      const c = e.target.closest("[data-ctx-create]");
      if (c) window.sidus.context.link(+c.dataset.ctxCreate).then((file) => { location.hash = window.sidus.context.href(file); }, (err) => toast(err.message));
    });
    list.addEventListener("change", (e) => {
      const d = e.target.dataset;
      if (!d.ctxLink || !e.target.value) return;
      const file = e.target.value;
      e.target.blur();
      window.sidus.context.link(+d.ctxLink, file).then(loadContext, (err) => toast(err.message));
    });
    render();
    loadContext();
    loadSessions().catch((e) => toast(e.message));
    return { onSessions: render, dispose() {} };
  }

  window.sidus.projects = { sidebar, dialog };
  window.sidus.registerRoute(/^#\/projects\/?$/, () => view());
})();
