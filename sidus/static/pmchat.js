/* #/pm: the project manager's chat as a conversation, like Claude in the browser. Reads /api/pm/chat (the
   transcript of the PM's tab, with handoffs and task reports marked) and types into the tab with /api/pm/send.
   The terminal is still at #/t/pm. */
(() => {
  const { api, esc, toast, setMain, fileLinks, uploadFile, viewHref, state } = window.sidus;

  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const md = (t) => fileLinks(DOMPurify.sanitize(marked.parse(t || "", { breaks: false, gfm: true })));
  const avatar = (a, size = 28) => `<span class="tm-av" style="--c:${esc(a?.color || "#888")};--s:${size}px">${esc(((a?.nick) || "?").trim().charAt(0).toUpperCase())}</span>`;
  const time = (ts) => (ts ? new Date(ts).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : "");
  const chip = (s) => `<span class="tm-chip tm-${esc(s)}">${esc(STATUS[s] || s)}</span>`;
  // Claude Code's numbered choices ("❯ 1. Yes", "  2. No") on the waiting screen.
  const IMG = /\.(png|jpe?g|gif|webp|bmp|svg)$/i;
  const fileUrl = (path) => `/api/files/view?${new URLSearchParams({ path })}`;
  // @-mentions of files attached from this page (they live in .sidus/uploads). Returns [text without them, files].
  const MENTION = /(?:^|\s)@(?:"([^"]*\.sidus\/uploads\/[^"]+)"|(\S*\.sidus\/uploads\/\S+))/g;
  function splitAttachments(text, cwd) {
    const files = [];
    const rest = (text || "").replace(MENTION, (_, q, p) => {
      const rel = q || p;
      files.push(rel.startsWith("/") ? rel : `${(cwd || "").replace(/\/$/, "")}/${rel}`);
      return "";
    }).trim();
    return [rest, files];
  }
  const attachHtml = (files) => files.length ? `<div class="pc-files">${files.map((f) => IMG.test(f)
    ? `<a href="${esc(viewHref(f))}" class="pc-thumb"><img src="${esc(fileUrl(f))}" alt="${esc(f.split("/").pop())}" loading="lazy"></a>`
    : `<a href="${esc(viewHref(f))}" class="pc-file">📄 ${esc(f.split("/").pop())}</a>`).join("")}</div>` : "";
  const choices = (screen) => [...(screen || "").matchAll(/^\s*(?:❯\s*)?([1-9])\.\s+(.+?)\s*$/gm)].map((m) => ({ key: m[1], label: m[2] }));

  const day = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

  /* pastId: show that earlier chat read-only, from /api/pm/chats/<id>. Otherwise the live chat. */
  function chatView(pastId = null) {
    setMain(`<div class="topbar pc-top"><button class="icon-btn only-mobile" data-act="menu" aria-label="Open menu">☰</button>
        <span class="pc-who" id="pc-who"></span>
        ${pastId ? `<a class="btn small ghost" href="#/pm/history">History</a><a class="btn small" href="#/pm">Current chat</a>`
          : `<button type="button" class="btn small ghost" id="pc-new" title="Polaris writes a handoff note, then starts fresh">New chat</button>
        <a class="btn small ghost" href="#/pm/history">History</a>
        <a class="btn small ghost" href="#/t/pm" title="The same chat as a terminal">Terminal</a>`}</div>
      <div class="scroll" id="pc-scroll"><div class="pc-thread" id="pc-thread"><p class="muted pc-empty">Loading…</p></div></div>
      <form class="pc-composer" id="pc-form"${pastId ? " hidden" : ""}>
        <div class="pc-box">
          <div class="pc-att" id="pc-att" hidden></div>
          <textarea id="pc-input" rows="1" placeholder="Message the project manager" autocomplete="off"></textarea>
          <div class="pc-actions">
            <button type="button" class="icon-btn pc-clip" id="pc-clip" title="Attach files (or paste, or drop them here)" aria-label="Attach files">📎</button>
            <input type="file" id="pc-file" multiple hidden>
            <span class="pc-hint muted">Enter to send · Shift+Enter for a new line</span>
            <button type="button" class="btn small" id="pc-stop" hidden title="Interrupt (Esc)">Stop</button>
            <button type="submit" class="btn small primary" id="pc-send" aria-label="Send">Send</button>
          </div>
        </div>
      </form>`);

    let disposed = false, timer = null, data = null, lastKey = "", pending = [];
    let atts = [];                   // {id, name, file, url, path, state: "up"|"ok"|"err", pct}
    let upDir = null, cwd = "";
    const open = new Set();          // tool groups and cards the user expanded, kept across refreshes
    const $ = (s) => document.querySelector(s);
    const input = $("#pc-input"), sc = $("#pc-scroll"), thread = $("#pc-thread");

    const pm = () => data?.pm || state.pm?.agent || { nick: "Project manager", role: "", color: "#5b4fd6" };
    const agentOf = (id) => data?.agents?.[id] || { nick: id || "?", role: "", color: "#888" };

    function render() {
      const items = data?.items || [];
      const who = pm();
      const busy = data?.status === "busy";
      const waiting = data?.status === "waiting";
      const st = pastId ? `Chat from ${day(data.chat.started)}${data.chat.ended ? ", read only" : ""}`
        : data?.rotation ? "Starting a new chat…" : waiting ? "Needs an answer" : busy ? "Working…" : data?.session ? "Ready" : "Starting…";
      $("#pc-who").innerHTML = `${avatar(who, 26)}<span class="pc-who-t"><b>${esc(who.nick || "Project manager")}</b>
        <span class="muted">${esc(who.role || "")} · <span class="pc-st${busy ? " busy" : waiting ? " wait" : ""}">${esc(st)}</span></span></span>`;
      // Drop optimistic messages once the transcript has them.
      const seen = new Set(items.filter((i) => i.role === "user").map((i) => i.text.trim()));
      pending = pending.filter((p) => !seen.has(p.trim()));

      let html = "", run = [], gi = 0;
      const prev = !pastId && data?.previous;
      if (prev) html += `<div class="pc-cont muted">Continues from the chat of ${esc(day(prev.started))}${prev.note
        ? ` · <a href="#/pm/chat/${esc(prev.claude_id)}">its handoff note</a>` : ` · <a href="#/pm/chat/${esc(prev.claude_id)}">open it</a>`}</div>`;
      const flush = () => {
        if (!run.length) return;
        const id = "g" + gi++;
        const names = [...new Set(run.map((t) => (t.name || "").replace(/^mcp__sidus__/, "sidus ").replace(/^mcp__/, "")))];
        html += `<details class="pc-tools" data-k="${id}"${open.has(id) ? " open" : ""}><summary>
            <span class="pc-tools-n">${run.length === 1 ? "Used a tool" : `Used ${run.length} tools`}</span>
            <span class="muted pc-tools-names">${esc(names.slice(0, 4).join(", "))}${names.length > 4 ? "…" : ""}</span></summary>
          <div class="pc-tools-list">${run.map((t) => `<div class="pc-tool${t.error ? " err" : ""}"><span class="tname">${esc(t.name)}</span>
            <span class="tsum">${esc(t.summary)}</span>${t.result != null ? `<pre>${esc(t.result.slice(0, 1500))}</pre>` : ""}</div>`).join("")}</div></details>`;
        run = [];
      };
      for (const it of items) {
        if (it.role === "tool") { run.push(it); continue; }
        flush();
        if (it.role === "user" && /^\[Sidus\] /.test(it.text || "")) {
          const sys = /handoff note/i.test(it.text) ? `Sidus asked ${who.nick} for a handoff note before starting a new chat` : it.text.replace(/^\[Sidus\] /, "").slice(0, 200);
          html += `<div class="pc-cont muted">${esc(sys)}</div>`;
        } else if (it.role === "user") {
          const [text, files] = splitAttachments(it.text, cwd);
          html += `<div class="pc-msg pc-user">${attachHtml(files)}${text ? `<div class="pc-bubble">${esc(text)}</div>` : ""}<div class="pc-meta">${esc(time(it.ts))}</div></div>`;
        } else if (it.role === "assistant") {
          html += `<div class="pc-msg pc-ai">${avatar(who)}<div class="pc-ai-body"><div class="pc-name">${esc(who.nick)}
            <span class="muted">${esc(time(it.ts))}</span></div><div class="pc-md">${md(it.text)}</div></div></div>`;
        } else if (it.role === "handoff" || it.role === "report") {
          html += card(it);
        }
      }
      flush();
      for (const p of pending) {
        const [text, files] = splitAttachments(p, cwd);
        html += `<div class="pc-msg pc-user pending">${attachHtml(files)}${text ? `<div class="pc-bubble">${esc(text)}</div>` : ""}<div class="pc-meta">Sending…</div></div>`;
      }
      if (pastId && data.note) html += `<details class="pc-note" open><summary>Handoff note ${esc(who.nick)} wrote when this chat ended
          <span class="muted">${esc(day(data.chat.ended))}, ${esc(clock(data.chat.ended))}</span></summary><div class="pc-md">${md(data.note)}</div></details>`;
      if (!pastId && data?.rotation) html += `<div class="pc-cont muted">${esc(who.nick)} is writing a handoff note; a new chat starts in a moment.</div>`;
      if (waiting) html += question(who);
      else if (busy || pending.length) html += `<div class="pc-msg pc-ai">${avatar(who)}<div class="pc-ai-body"><div class="pc-typing"><i></i><i></i><i></i></div></div></div>`;
      if (!html && pastId) html = `<div class="pc-empty"><p class="muted">Nothing was said in this chat.</p></div>`;
      if (!html) html = data?.session
        ? `<div class="pc-empty">${avatar(who, 48)}<h2>${esc(who.nick)}</h2><p class="muted">${esc(who.role || "Project manager")}. Ask a question or describe some work; ${esc(who.nick)} hands it to the right worker and reports back here.</p></div>`
        : `<div class="pc-empty"><p class="muted">Starting the chat…</p></div>`;

      const atBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 120 || !thread.dataset.done;
      thread.innerHTML = html;
      thread.dataset.done = "1";
      if (atBottom) sc.scrollTop = sc.scrollHeight;
      $("#pc-stop").hidden = !busy || !!pastId;
    }

    function card(it) {
      const t = data.tasks?.[it.task] || { id: it.task, title: "", status: "" };
      const a = agentOf(t.agent);
      const k = "c" + it.role + it.task;
      const live = t.session && ["running", "needs_you"].includes(t.status);
      const head = it.role === "handoff"
        ? `Handed to <b>${esc(a.nick)}</b> <span class="muted">· ${esc(a.role)}</span>`
        : `<b>${esc(a.nick)}</b> reported back <span class="muted">· ${esc(a.role)}</span>`;
      const body = it.role === "report" ? (t.result || it.text.replace(/^\[Sidus\][^:]*:\s*/, "")) : "";
      return `<div class="pc-card${it.role === "report" ? " report" : ""}" style="--c:${esc(a.color)}">
        ${avatar(a, 30)}
        <div class="pc-card-main">
          <div class="pc-card-head">${head}</div>
          <div class="pc-card-title">#${esc(t.id)} ${esc(t.title || "")} ${t.status ? chip(t.status) : ""}</div>
          ${body ? `<details data-k="${k}"${open.has(k) ? " open" : ""}><summary class="muted">Summary</summary><div class="pc-md">${md(body)}</div></details>` : ""}
          <div class="pc-card-links">
            ${live || t.session ? `<a href="#/t/${encodeURIComponent(t.session)}">Open tab</a>` : ""}
            <a href="#/tasks">Tasks</a></div>
        </div></div>`;
    }

    function question(who) {
      // Just the question: the lines between the last two horizontal rules on the screen, without the key hints.
      const rule = (l) => /^[─━]{8,}/.test(l.trim());
      let lines = (data.question || "").split("\n").map((l) => l.replace(/\s+$/, ""));
      while (lines.length && (!lines.at(-1).trim() || rule(lines.at(-1)))) lines.pop();
      const top = lines.findLastIndex(rule);
      if (top >= 0) lines = lines.slice(top + 1);
      const screen = lines.filter((l) => l.trim() && !/to navigate|to select|esc to cancel/i.test(l)).slice(-16).join("\n");
      const opts = choices(screen);
      return `<div class="pc-question">
        <div class="pc-name">${avatar(who, 22)} ${esc(who.nick)} needs an answer</div>
        <pre>${esc(screen)}</pre>
        <div class="pc-q-btns">${opts.map((o) => `<button class="btn small" data-key="${esc(o.key)}">${esc(o.key)}. ${esc(o.label.slice(0, 60))}</button>`).join("")}
          <button class="btn small ghost" data-key="Escape">Esc</button>
          <a class="btn small ghost" href="#/t/pm">Answer in the terminal</a></div></div>`;
    }

    async function load() {
      if (disposed) return;
      clearTimeout(timer);
      try {
        if (pastId) {
          data = await api(`/api/pm/chats/${encodeURIComponent(pastId)}`);
          cwd = data.cwd || cwd;
          render();
          return;   // an ended chat doesn't change; no polling
        }
        data = await api("/api/pm/chat");
        cwd = data.cwd || cwd;
        if (!data.session && !data.rotation) await api("/api/pm/session", { method: "POST" });
        const last = data.items.at(-1);
        const key = [data.items.length, last?.text?.length || last?.result?.length || 0, data.status, pending.length,
          JSON.stringify(data.tasks), (data.question || "").length, data.claude_id, data.rotation].join(":");
        if (key !== lastKey) { lastKey = key; render(); }
      } catch (e) {
        thread.innerHTML = `<p class="muted pc-empty">${esc(e.message)}</p>`;
      }
      const fast = data?.status === "busy" || data?.status === "waiting" || pending.length || data?.rotation;
      if (!disposed) timer = setTimeout(load, document.hidden ? 10000 : fast ? 1500 : 4000);
    }

    async function send(e) {
      e?.preventDefault();
      if (atts.some((a) => a.state === "up")) return toast("Wait for the attachments to finish uploading");
      const ready = atts.filter((a) => a.state === "ok");
      const refs = ready.map((a) => {
        const rel = a.path.startsWith(cwd.replace(/\/$/, "") + "/") ? a.path.slice(cwd.replace(/\/$/, "").length + 1) : a.path;
        return /\s/.test(rel) ? `@"${rel}"` : `@${rel}`;
      });
      const typed = input.value.trim();
      if (!typed && !refs.length) return;
      if (data?.rotation) return toast("A new chat is starting. Send this in a moment.");
      const text = [refs.join(" "), typed || "(see attached)"].filter(Boolean).join("\n");
      if (data?.status === "busy" && !confirm(`${pm().nick} is still working. Send anyway? It reads the message when it's done.`)) return;
      input.value = ""; grow();
      const sent = atts; atts = []; renderAtts();
      pending.push(text); lastKey = ""; render();
      try {
        await api("/api/pm/send", { method: "POST", body: { text } });
      } catch (err) {
        pending = pending.filter((p) => p !== text);
        input.value = typed; grow(); atts = sent; renderAtts(); render();
        toast(err.message);
      }
      setTimeout(load, 600);
    }

    async function key(k) {
      try { await api("/api/pm/send", { method: "POST", body: { key: k } }); } catch (err) { toast(err.message); }
      setTimeout(load, 500);
    }

    /* ---- attachments: the paperclip, paste and drop all come here ---- */
    async function addFiles(list) {
      const files = [...list].filter((f) => f && f.size !== undefined);
      if (!files.length) return;
      try {
        if (!upDir) ({ dir: upDir, cwd } = await api("/api/pm/uploads", { method: "POST" }));
      } catch (e) { return toast(e.message); }
      for (let f of files) {
        if (!f.name || /^image\.(png|jpe?g|gif|webp)$/i.test(f.name)) {   // a pasted screenshot has no real name
          const ext = (f.type.split("/")[1] || "png").replace("jpeg", "jpg");
          const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, "");
          f = new File([f], `pasted-${stamp}.${ext}`, { type: f.type });
        }
        const a = { id: Math.random().toString(36).slice(2), name: f.name, state: "up", pct: 0,
          url: f.type.startsWith("image/") ? URL.createObjectURL(f) : null };
        atts.push(a); renderAtts();
        uploadFile(f, upDir, (p) => { a.pct = p; renderAtts(); })
          .then((r) => { a.path = r.path; a.state = "ok"; renderAtts(); })
          .catch((e) => { a.state = "err"; renderAtts(); toast(`${f.name}: ${e.message}`); });
      }
      input.focus();
    }

    function renderAtts() {
      const el = $("#pc-att");
      if (!el) return;
      el.hidden = !atts.length;
      el.innerHTML = atts.map((a) => `<div class="pc-att-item ${a.state}" title="${esc(a.name)}">
          ${a.url ? `<img src="${esc(a.url)}" alt="">` : `<span class="pc-att-ic">📄</span>`}
          <span class="pc-att-name">${esc(a.name)}</span>
          ${a.state === "up" ? `<span class="pc-att-pct">${Math.round(a.pct * 100)}%</span>` : a.state === "err" ? `<span class="pc-att-pct">failed</span>` : ""}
          <button type="button" class="pc-att-x" data-rm="${esc(a.id)}" aria-label="Remove ${esc(a.name)}">×</button></div>`).join("");
    }

    function grow() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 240) + "px"; }

    $("#pc-form").addEventListener("submit", send);
    input.addEventListener("input", grow);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !matchMedia("(pointer: coarse)").matches) send(e);
    });
    $("#pc-stop").addEventListener("click", () => key("Escape"));
    $("#pc-new")?.addEventListener("click", async () => {
      const nick = pm().nick;
      if (!confirm(`Start a new chat with ${nick}? ${nick} writes a handoff note first, and the new chat reads it. This chat stays in History.`)) return;
      try { await api("/api/pm/new-chat", { method: "POST" }); toast(`${nick} is writing a handoff note`); } catch (err) { toast(err.message); }
      lastKey = ""; setTimeout(load, 500);
    });
    $("#pc-clip").addEventListener("click", () => $("#pc-file").click());
    $("#pc-file").addEventListener("change", (e) => { addFiles(e.target.files); e.target.value = ""; });
    $("#pc-att").addEventListener("click", (e) => {
      const id = e.target.closest("[data-rm]")?.dataset.rm;
      if (!id) return;
      const a = atts.find((x) => x.id === id);
      if (a?.url) URL.revokeObjectURL(a.url);
      atts = atts.filter((x) => x.id !== id); renderAtts();
    });
    input.addEventListener("paste", (e) => {
      const files = [...(e.clipboardData?.items || [])].filter((i) => i.kind === "file").map((i) => i.getAsFile()).filter(Boolean);
      if (!files.length) return;            // plain text pastes as usual
      e.preventDefault();
      addFiles(files);
    });
    const main = $("#pc-scroll").parentElement;   // shared with other pages: listeners come off in dispose()
    const onDragOver = (e) => { if (e.dataTransfer?.types?.includes("Files")) { e.preventDefault(); main.classList.add("pc-drop"); } };
    const onDragLeave = (e) => { if (!main.contains(e.relatedTarget)) main.classList.remove("pc-drop"); };
    const onDrop = (e) => {
      if (!e.dataTransfer?.files?.length) return;
      e.preventDefault(); main.classList.remove("pc-drop");
      addFiles(e.dataTransfer.files);
    };
    main.addEventListener("dragover", onDragOver);
    main.addEventListener("dragleave", onDragLeave);
    main.addEventListener("drop", onDrop);
    thread.addEventListener("click", (e) => { const b = e.target.closest("[data-key]"); if (b) key(b.dataset.key); });
    thread.addEventListener("toggle", (e) => {
      const k = e.target.dataset?.k;
      if (k) e.target.open ? open.add(k) : open.delete(k);
    }, true);
    document.addEventListener("visibilitychange", onVis);
    function onVis() { if (!document.hidden) load(); }

    load();
    if (!pastId) setTimeout(() => input.focus(), 50);
    return { dispose() {
      disposed = true; clearTimeout(timer); document.removeEventListener("visibilitychange", onVis);
      main.removeEventListener("dragover", onDragOver); main.removeEventListener("dragleave", onDragLeave);
      main.removeEventListener("drop", onDrop); main.classList.remove("pc-drop");
      atts.forEach((a) => a.url && URL.revokeObjectURL(a.url));
    } };
  }

  /* ---------------- #/pm/history ---------------- */
  function historyView() {
    setMain(`<div class="topbar pc-top"><button class="icon-btn only-mobile" data-act="menu" aria-label="Open menu">☰</button>
        <span class="t" style="flex:1;font-weight:600">Chat history</span><a class="btn small" href="#/pm">Current chat</a></div>
      <div class="scroll"><div class="pc-thread" id="pc-hist"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    api("/api/pm/chats").then(({ chats }) => {
      if (disposed) return;
      const el = document.querySelector("#pc-hist");
      if (!chats.length) { el.innerHTML = `<p class="muted pc-empty">No chats yet.</p>`; return; }
      let lastDay = "";
      el.innerHTML = chats.map((c) => {
        const d = day(c.started);
        const head = d !== lastDay ? `<h3 class="pc-day">${esc(d)}</h3>` : "";
        lastDay = d;
        const href = c.ended ? `#/pm/chat/${encodeURIComponent(c.claude_id)}` : "#/pm";
        return `${head}<a class="pc-hist" href="${esc(href)}">
          <span class="pc-hist-t">${esc(c.title || "(nothing said)")}</span>
          <span class="muted">${esc(clock(c.started))}${c.ended ? `–${esc(clock(c.ended))}` : " · current chat"}${c.note ? " · handoff note" : ""}</span></a>`;
      }).join("");
    }).catch((e) => { if (!disposed) document.querySelector("#pc-hist").innerHTML = `<p class="muted">${esc(e.message)}</p>`; });
    return { dispose() { disposed = true; } };
  }

  window.sidus.registerRoute(/^#\/pm\/?$/, () => chatView());
  window.sidus.registerRoute(/^#\/pm\/history\/?$/, () => historyView());
  window.sidus.registerRoute(/^#\/pm\/chat\/([0-9a-f-]{8,64})$/, (m) => chatView(m[1]));
})();
