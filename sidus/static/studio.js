/* The studio on #/dashboard: a 3D office of the team, a side panel for whoever is
   clicked, and a plain status list where there's no room or no WebGL. Reads /api/studio/state; the scene (studio3d.js, with three.js) is
   loaded only when the office is shown. #/dashboard?demo makes everything up here and asks the server for nothing. */
(() => {
  const SCENE_URL = `/static/studio3d.js${new URL(document.currentScript.src).search}`;   // same ?v= as this file
  const QUALITY_KEY = "sidus.studio.quality";
  const POLL = 4000, CHEER = 8000, SEEN_KEY = "sidus.studio.seen";
  const LABEL = { running: "Working", needs_you: "Needs you", needs_ok: "Needs your OK", merge: "Merge proposed",
    done: "Just finished", failed: "Failed", waiting: "Waiting", idle: "Idle" };

  const webgl = () => {
    try {
      const gl = document.createElement("canvas").getContext("webgl2");
      gl?.getExtension("WEBGL_lose_context")?.loseContext();
      return !!gl;
    } catch { return false; }
  };
  const narrow = matchMedia("(max-width: 800px)");

  /* ---------------- who is doing what ---------------- */
  const rank = (t) => (t.status === "needs_you" || t.waiting ? 0 : t.status === "needs_ok" || t.merge === "proposed" ? 1
    : t.status === "running" ? 2 : 3);
  const taskState = (t) => ["needs_you", t.merge === "proposed" ? "merge" : "needs_ok", "running", "waiting"][rank(t)];

  function people(data, seen, cheers) {
    const out = [];
    for (const a of data.agents) {
      const top = [...a.tasks].sort((x, y) => rank(x) - rank(y))[0], last = a.last;
      let state = top && rank(top) < 3 ? taskState(top) : null, task = top || last;
      if (a.is_pm) {
        if (a.tab?.status === "waiting" || data.needs.some((n) => n.kind === "hire" || n.kind === "question")) state = "needs_you";
        else if (!state && a.tab?.status === "busy") state = "running";
      }
      if (!state && last?.status === "done" && data.now - last.finished < 45) {
        if (!cheers.has(last.id)) cheers.set(last.id, Date.now());
        if (Date.now() - cheers.get(last.id) < CHEER) { state = "done"; task = last; }
      }
      if (!state && last?.status === "failed" && !seen.has(last.id)) { state = "failed"; task = last; }
      out.push({ key: `a:${a.id}`, kind: a.is_pm ? "pm" : "agent", nick: a.nick, sub: a.role, color: a.color,
        state: state || (top ? "waiting" : "idle"), task, last,
        session: task?.session || a.tab?.name || null, since: task ? null : a.tab?.created });
    }
    return out;
  }

  /* ---------------- demo ---------------- */
  const CYCLE = ["running", "needs_you", "needs_ok", "merge", "done", "failed", "waiting", "idle"];
  function demoState(step) {
    const now = Date.now() / 1000;
    const names = [["Nova", "Project manager", "#5b4fd6"], ["Atlas", "Engineer", "#1d5fb8"], ["Juniper", "Reviewer", "#0f766e"],
      ["Comet", "Tester", "#be185d"], ["Sol", "Writer", "#8a5a00"], ["Onyx", "Refactorer", "#475569"], ["Ember", "Local coder", "#c2410c"]];
    const needs = [];
    const agents = names.map(([nick, role, color], i) => {
      const a = { id: nick.toLowerCase(), nick, role, color, is_pm: !i, tasks: [], last: null };
      const s = CYCLE[(step + i - 1 + CYCLE.length) % CYCLE.length];
      if (!i) { a.tab = { name: "demo-pm", status: ["busy", "idle", "waiting"][step % 3], created: now - 900 }; return a; }
      const over = s === "done" || s === "failed" || s === "idle";
      const t = { id: step * 100 + i, title: `Demo: ${["tidy the parser", "fix the login page", "write release notes", "check backups"][(step + i) % 4]}`,
        status: s === "merge" ? "done" : s === "idle" ? "done" : s, merge: s === "merge" ? "proposed" : null, created: now - 600,
        started: now - 300, finished: over ? (s === "idle" ? now - 3600 : now - 2) : null, session: over ? null : `demo-${i}`,
        result: s === "failed" ? "The tests did not pass." : over || s === "merge" ? "Done, tests pass." : "" };
      if (over) a.last = t; else a.tasks.push(t);
      return a;
    });
    return { now, agents, needs };
  }

  /* ---------------- mount ---------------- */
  function mount(root, { demo, stage }) {
    const { api, esc, fmt } = window.sidus;
    const flat = narrow.matches || !webgl();
    let disposed = false, timer = null, scene = null, list = [], open = null, step = 0, data = null, shown = "", previewFor = null, held = null;
    const cheers = new Map();
    let seen;
    try { seen = new Set(demo ? [] : JSON.parse(localStorage.getItem(SEEN_KEY) || "[]")); } catch { seen = new Set(); }

    root.classList.toggle("flat", flat);
    stage.innerHTML = `${demo ? `<div class="st-demo">Demo: made-up agents <a href="#/dashboard">Exit demo</a></div>` : ""}
      <div class="st-view">${flat ? `<div class="st-list"><p class="muted">Loading…</p></div>` : `<p class="muted st-wait">Loading the office…</p>`}</div>
      ${flat ? "" : `<div class="st-rooms">${[["all", "Overview"], ["pm", "PM office"], ["desks", "Desks"], ["lounge", "Lounge"], ["kitchen", "Kitchen"]]
        .map(([k, l]) => `<button class="btn small" data-room="${k}">${l}</button>`).join("")}<button class="btn small" data-quality title="No shadows or effects, for a slower computer">Low quality</button></div>`}`;
    const panel = document.createElement("aside");
    panel.className = "st-panel";
    panel.hidden = true;
    panel.innerHTML = `${window.sidus.ui.iconButton({ icon: "close", ariaLabel: "Close", title: "Close", className: "st-close" })}<div class="st-info"></div><pre class="st-term" hidden></pre>`;
    root.append(panel);
    const info = panel.querySelector(".st-info"), term = panel.querySelector(".st-term");

    const elapsed = (from, to) => window.sidus.team.span(Math.max(0, to - from));
    function drawPanel() {
      const live = list.find((x) => x.key === open);
      if (!live) return close();
      const p = held || live;
      const t = p.task, start = t ? t.started || t.created : p.since;
      const result = (t?.result && t) || (p.last?.result && p.last);
      const html = `<h2><span class="st-swatch" style="background:${esc(p.color)}"></span>${esc(p.nick)}</h2>
        <p class="muted">${esc(p.sub)}</p><p><span class="badge">${esc(LABEL[p.state])}</span></p>
        ${t ? `<p>${demo ? `#${t.id} ${esc(t.title)}` : `<a href="#/tasks/${t.id}">#${t.id} ${esc(t.title)}</a>`}<br><span class="muted">${esc(t.status.replace("_", " "))}${t.merge === "proposed" ? ", merge proposed" : ""}</span></p>`
          : `<p class="muted">No task.</p>`}
        ${start ? `<p class="muted">${t?.finished ? `Took ${elapsed(start, t.finished)}` : `${elapsed(start, data.now)} so far`}</p>` : ""}
        ${result ? `<h3>Last result</h3><p>${esc(result.result)}</p>` : ""}
        ${p.session && !demo ? `<p><a class="btn small" href="#/t/${esc(p.session)}">Open tab</a></p>` : ""}`;
      if (html !== shown) info.innerHTML = shown = html;
      loadPreview(p);
    }
    async function loadPreview(p) {
      const name = p.session;
      if (name !== previewFor) { previewFor = name; term.textContent = ""; }
      term.hidden = !name;
      if (!name) return;
      let text = `$ demo session\n${p.nick}: ${LABEL[p.state]}`;
      if (!demo) {
        try { text = (await api(`/api/tmux/${name}/preview?lines=30`)).text.replace(/\s+$/, ""); } catch { return; }
      }
      if (!disposed && previewFor === name) { term.textContent = text; term.scrollTop = term.scrollHeight; }
    }
    function show(key) {
      if (key !== open) held = null;
      open = key;
      shown = "";
      const p = list.find((x) => x.key === key);
      if (!p) return;
      panel.hidden = false;
      drawPanel();
      if (p.state === "failed") {   // opened: the red marker has done its job, the panel says Failed until closed
        held = p;
        seen.add(p.task.id);
        if (!demo) try { localStorage.setItem(SEEN_KEY, JSON.stringify([...seen].slice(-500))); } catch {}
        update();
      }
    }
    function close() { open = previewFor = held = null; panel.hidden = true; }

    function drawList() {
      const row = (p) => `<button class="st-row" data-key="${esc(p.key)}"><span class="st-swatch" style="background:${esc(p.color)}"></span>
        <span class="st-who"><b>${esc(p.nick)}</b><span class="muted">${esc(p.task && p.state !== "idle" ? `#${p.task.id} ${p.task.title}` : p.sub)}</span></span>
        <span class="badge st-s-${p.state}">${esc(LABEL[p.state])}</span></button>`;
      stage.querySelector(".st-list").innerHTML = `<h2>Team</h2>${list.map(row).join("") || `<p class="muted">None.</p>`}`;
    }

    function update() {
      if (!data || disposed) return;
      list = people(data, seen, cheers);
      if (flat) drawList(); else scene?.update(list);
      if (open) drawPanel();
    }

    async function poll() {
      clearTimeout(timer);
      if (disposed || document.hidden) return;   // visibilitychange starts it again
      if (!document.getElementById("app").hidden) {
        try {
          data = demo ? demoState(step++) : await api("/api/studio/state");
          update();
        } catch (e) {
          const el = stage.querySelector(".st-list p, .st-wait");
          if (el) el.textContent = e.message;
        }
      }
      clearTimeout(timer);
      if (!disposed && !document.hidden) timer = setTimeout(poll, POLL);
    }
    const onVisible = () => { if (document.hidden) clearTimeout(timer); else poll(); };
    const onKey = (e) => { if (e.key === "Escape" && open && !document.getElementById("dialog").open) close(); };
    const onNarrow = () => window.dispatchEvent(new HashChangeEvent("hashchange"));   // lay the page out again
    document.addEventListener("visibilitychange", onVisible);
    document.addEventListener("keydown", onKey);
    narrow.addEventListener("change", onNarrow);
    panel.querySelector(".st-close").addEventListener("click", close);
    stage.addEventListener("click", (e) => {
      const row = e.target.closest("[data-key]"), room = e.target.closest("[data-room]");
      if (row) show(row.dataset.key);
      if (room) scene?.go(room.dataset.room);
      if (e.target.closest("[data-quality]")) {
        low = !low;
        try { localStorage.setItem(QUALITY_KEY, low ? "low" : "high"); } catch {}
        startScene();
      }
    });

    let low = false, building = 0;
    try { low = localStorage.getItem(QUALITY_KEY) === "low"; } catch {}
    async function startScene() {
      const mine = ++building;    // a second switch while this one loads wins
      stage.querySelector("[data-quality]").setAttribute("aria-pressed", low);
      scene?.dispose();
      scene = null;
      const view = stage.querySelector(".st-view");
      if (!view.querySelector(".st-wait")) view.insertAdjacentHTML("beforeend", `<p class="muted st-wait">Loading the office…</p>`);
      try {
        const { createOffice } = await import(SCENE_URL);
        const made = await createOffice(view, show, { low });
        if (disposed || mine !== building) return made.dispose();
        scene = made;
        view.querySelector(".st-wait")?.remove();
        update();
      } catch (e) {
        console.error(e);
        const el = view.querySelector(".st-wait");
        if (el) el.textContent = "The 3D office couldn't start. Reload to try again.";
      }
    }
    if (!flat) startScene();
    poll();

    return {
      theme() { scene?.theme(); },
      dispose() {
        disposed = true;
        clearTimeout(timer);
        document.removeEventListener("visibilitychange", onVisible);
        document.removeEventListener("keydown", onKey);
        narrow.removeEventListener("change", onNarrow);
        scene?.dispose();
        panel.remove();
      },
    };
  }

  window.sidusStudio = { mount };
})();
