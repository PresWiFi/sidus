/* Context files: the #/context page (editor for general.md and the projects' files) and the card on Projects. */
(() => {
  const { api, esc, toast, setMain, topbar } = window.sidus;
  const $ = (s) => document.querySelector(s);
  const href = (file) => `#/context/file/${encodeURIComponent(file)}`;
  const link = (id, file) => api(`/api/context/project/${id}`, { method: "POST", body: { file: file || null } }).then((r) => r.file);
  let dirty = false;

  window.addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

  /* The Context part of a project's card. `data` is GET /api/context. */
  function card(id, data) {
    const p = data?.projects.find((x) => x.id === id);
    if (!p) return "";
    const others = data.files.filter((f) => !["general.md", "_template.md", "INDEX.md", p.file].includes(f));
    return `<div class="ctx-card"><span class="muted">Context: ${esc(p.file)}</span>
      ${p.exists ? `<a class="btn small" href="${esc(href(p.file))}">Edit context</a>`
        : `<button type="button" class="btn small" data-ctx-create="${id}">Create</button>`}
      ${others.length ? `<select data-ctx-link="${id}" aria-label="Link an existing context file"><option value="">Link a file…</option>
        ${others.map((f) => `<option>${esc(f)}</option>`).join("")}</select>` : ""}</div>`;
  }

  function view(name) {
    let disposed = false, hash = "", saved = "";
    const global = name === "general.md";
    setMain(`${topbar("Context")}<div class="scroll"><div class="page"><div class="page-head"><h1>Context</h1></div>
      <div class="ctx-tabs"><a class="btn small${global ? " primary" : ""}" href="#/context">Global</a>
        <a class="btn small${global ? "" : " primary"}" href="#/context/projects">Projects</a></div>
      <div id="ctx-body"><p class="muted">Loading…</p></div></div></div>`);
    const body = $("#ctx-body");
    const fail = (e) => { if (!disposed) body.innerHTML = `<p class="error">${esc(e.message)}</p>`; };

    async function list() {
      const data = await api("/api/context");
      if (disposed) return;
      const used = new Set(["general.md", ...data.projects.map((p) => p.file)]);
      const rest = data.files.filter((f) => !used.has(f));
      body.innerHTML = `<p class="muted">${esc(data.dir)}</p>
        ${data.projects.map((p) => `<div class="card"><h2>${esc(p.name)}</h2>${card(p.id, data)}</div>`).join("")
          || `<p class="muted">No projects. <a href="#/projects">Projects</a></p>`}
        ${rest.length ? `<div class="card"><h2>Other files</h2>${rest.map((f) => `<p><a href="${esc(href(f))}">${esc(f)}</a></p>`).join("")}</div>` : ""}`;
    }
    body.addEventListener("click", (e) => {
      const c = e.target.closest("[data-ctx-create]");
      if (c) link(+c.dataset.ctxCreate).then((f) => { location.hash = href(f); }, (err) => toast(err.message));
    });
    body.addEventListener("change", (e) => {
      const id = e.target.dataset.ctxLink;
      if (id && e.target.value) link(+id, e.target.value).then(list).catch((err) => toast(err.message));
    });

    async function edit() {
      const url = `/api/context/file?name=${encodeURIComponent(name)}`;
      body.innerHTML = `<div class="ctx-bar"><strong>${esc(name)}</strong><button type="button" class="btn small" id="ctx-toggle">Preview</button>
          <button type="button" class="btn small" id="ctx-reload">Reload</button>
          <button type="button" class="btn small primary" id="ctx-save" disabled>Save</button></div>
        <p class="error" id="ctx-err" role="alert"></p>
        <textarea class="ctx-text" id="ctx-text" spellcheck="false" aria-label="${esc(name)}" disabled></textarea>
        <div class="ctx-preview" id="ctx-preview" hidden></div>`;
      const text = $("#ctx-text"), preview = $("#ctx-preview"), save = $("#ctx-save"), err = $("#ctx-err");
      const mark = () => { dirty = !disposed && text.value !== saved; save.disabled = text.disabled || (!dirty && !!hash); };
      async function load() {
        const f = await api(url);
        if (disposed) return;
        hash = f.hash;
        text.disabled = false;
        text.value = f.text;
        saved = text.value;   // the textarea turns CRLF into LF
        err.textContent = "";
        mark();
      }
      async function write() {
        if (save.disabled) return;
        const value = text.value;
        save.disabled = true;
        try {
          const r = await api(url, { method: "PUT", body: { text: value, base_hash: hash } });
          hash = r.hash;
          saved = value;
          err.textContent = "";
          toast("Saved");
        } catch (e) {
          err.textContent = e.message + ". Your text is still here; copy what you need, then Reload.";
        }
        if (!disposed) mark();
      }
      text.addEventListener("input", mark);
      text.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); write(); } });
      save.addEventListener("click", write);
      $("#ctx-reload").addEventListener("click", () => {
        if (!dirty || confirm("Discard unsaved changes?")) load().then(() => { preview.hidden || render(); }, (e) => toast(e.message));
      });
      const render = () => { preview.innerHTML = DOMPurify.sanitize(marked.parse(text.value, { gfm: true }), { FORBID_TAGS: ["style", "form", "iframe", "object", "embed"] }); };
      $("#ctx-toggle").addEventListener("click", (e) => {
        const show = preview.hidden;
        if (show) render();
        preview.hidden = !show;
        text.hidden = show;
        e.target.textContent = show ? "Edit" : "Preview";
      });
      await load();
    }

    (name ? edit() : list()).catch(fail);
    return {
      canLeave: () => !dirty || confirm("Discard unsaved changes?"),
      dispose() { disposed = true; dirty = false; },
    };
  }

  window.sidus.context = { card, link, href };
  window.sidus.registerRoute(/^#\/context\/?$/, () => view("general.md"));
  window.sidus.registerRoute(/^#\/context\/projects\/?$/, () => view(""));
  window.sidus.registerRoute(/^#\/context\/file\/([^/]+)$/, (m) => view(decodeURIComponent(m[1])));
})();
