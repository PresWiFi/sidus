/* Conversations as chat: the message thread, the message box, question and permission cards, and the new-chat page.
   Used by every session's Chat tab (app.js) and the project manager's page (pmchat.js). The agent itself runs in a
   tmux tab; this reads its transcript and types into it through /api/chat. */
(() => {
  const { api, esc, toast, setMain, topbar, fileLinks, uploadFile, viewHref, state, loadSessions, openNewSession } = window.sidus;

  const md = (t, cwd) => fileLinks(DOMPurify.sanitize(marked.parse(t || "", { breaks: false, gfm: true })), { base: cwd || "" });
  const time = (ts) => (ts ? new Date(ts).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : "");
  const avatar = (a, size = 28) => `<span class="tm-av" style="--c:${esc(a?.color || "#888")};--s:${size}px">${esc(((a?.nick) || "?").trim().charAt(0).toUpperCase())}</span>`;
  const touch = () => matchMedia("(pointer: coarse)").matches;
  const store = {
    get(k) { try { return localStorage.getItem(k) || ""; } catch { return ""; } },
    set(k, v) { try { v ? localStorage.setItem(k, v) : localStorage.removeItem(k); } catch {} },
  };

  /* ---------------- attachments in messages ---------------- */
  const IMG = /\.(png|jpe?g|gif|webp|bmp|svg)$/i;
  const fileUrl = (path) => `/api/files/view?${new URLSearchParams({ path })}`;
  // @-mentions of files attached here (they live in .sidus/uploads). Returns [text without them, files].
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

  /* ---------------- message box ---------------- */
  /* Renders into `root`. onSend(text) returns a promise; if it fails the message goes back into the box.
     `drop` is the element that accepts dropped files, `draft` the key an unsent message is kept under. */
  function composer(root, { onSend, onStop, placeholder = "Message", extra = "", drop, draft }) {
    root.innerHTML = `<form class="pc-composer"><div class="pc-box">
        <div class="pc-att" hidden></div>
        <textarea rows="1" placeholder="${esc(placeholder)}" aria-label="${esc(placeholder)}" autocomplete="off"></textarea>
        <div class="pc-actions">
          ${window.sidus.ui.iconButton({ icon: "paperclip", ariaLabel: "Attach files", title: "Attach files (or paste, or drop them here)", className: "pc-clip" })}
          <input type="file" multiple hidden>${extra}
          <span class="pc-hint muted">Enter to send · Shift+Enter for a new line</span>
          <button type="button" class="btn small pc-stop" hidden title="Interrupt (Esc)">Stop</button>
          <button type="submit" class="btn small primary pc-send">Send</button>
        </div></div></form>`;
    const q = (s) => root.querySelector(s);
    const input = q("textarea"), attEl = q(".pc-att"), picker = q("input[type=file]");
    let atts = [], upDir = null, sending = false;   // atts: {id, name, url, path, state: "up"|"ok"|"err", pct}
    const grow = () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 240) + "px"; };
    const key = draft && `sidus.draft.${draft}`;
    if (key) { input.value = store.get(key); grow(); }

    function renderAtts() {
      attEl.hidden = !atts.length;
      attEl.innerHTML = atts.map((a) => `<div class="pc-att-item ${a.state}" title="${esc(a.name)}">
          ${a.url ? `<img src="${esc(a.url)}" alt="">` : `<span class="pc-att-ic">📄</span>`}
          <span class="pc-att-name">${esc(a.name)}</span>
          ${a.state === "up" ? `<span class="pc-att-pct">${Math.round(a.pct * 100)}%</span>` : a.state === "err" ? `<span class="pc-att-pct">failed</span>` : ""}
          <button type="button" class="pc-att-x" data-rm="${esc(a.id)}" aria-label="Remove ${esc(a.name)}" title="Remove">${window.sidus.ui.icon("close", 14)}</button></div>`).join("");
    }
    async function addFiles(list) {
      const files = [...list].filter((f) => f && f.size !== undefined);
      if (!files.length) return;
      try {
        if (!upDir) ({ dir: upDir } = await api("/api/chat/uploads", { method: "POST" }));
      } catch (e) { return toast(e.message); }
      for (let f of files) {
        if (!f.name || /^image\.(png|jpe?g|gif|webp)$/i.test(f.name)) {   // a pasted screenshot has no real name
          const ext = (f.type.split("/")[1] || "png").replace("jpeg", "jpg");
          f = new File([f], `pasted-${new Date().toTimeString().slice(0, 8).replace(/:/g, "")}.${ext}`, { type: f.type });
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
    async function submit(e) {
      e?.preventDefault();
      if (sending) return;
      if (atts.some((a) => a.state === "up")) return toast("Wait for the attachments to finish uploading");
      const refs = atts.filter((a) => a.state === "ok").map((a) => (/\s/.test(a.path) ? `@"${a.path}"` : `@${a.path}`));
      const typed = input.value.trim();
      if (!typed && !refs.length) return;
      const sent = atts;
      sending = true;
      input.value = ""; grow(); atts = []; renderAtts();
      try {
        await onSend([refs.join(" "), typed || "(see attached)"].filter(Boolean).join("\n"));
        if (key) store.set(key, "");
      } catch (err) {
        input.value = input.value ? `${typed}\n${input.value}` : typed;
        atts = [...sent, ...atts]; grow(); renderAtts();
        toast(err.message, 5000);
      } finally { sending = false; }
    }
    q("form").addEventListener("submit", submit);
    input.addEventListener("input", () => { grow(); if (key) store.set(key, input.value); });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !touch()) submit(e);
    });
    input.addEventListener("paste", (e) => {
      const files = [...(e.clipboardData?.items || [])].filter((i) => i.kind === "file").map((i) => i.getAsFile()).filter(Boolean);
      if (!files.length) return;            // plain text pastes as usual
      e.preventDefault();
      addFiles(files);
    });
    q(".pc-stop").addEventListener("click", () => onStop?.());
    q(".pc-clip").addEventListener("click", () => picker.click());
    picker.addEventListener("change", () => { addFiles(picker.files); picker.value = ""; });
    attEl.addEventListener("click", (e) => {
      const id = e.target.closest("[data-rm]")?.dataset.rm;
      const a = atts.find((x) => x.id === id);
      if (!a) return;
      if (a.url) URL.revokeObjectURL(a.url);
      atts = atts.filter((x) => x !== a); renderAtts();
    });
    const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
    const over = (e) => { if (hasFiles(e)) { e.preventDefault(); e.stopPropagation(); drop.classList.add("pc-drop"); } };
    const leave = (e) => { if (!drop.contains(e.relatedTarget)) drop.classList.remove("pc-drop"); };
    const dropped = (e) => {
      if (!e.dataTransfer?.files?.length) return;
      e.preventDefault(); e.stopPropagation(); drop.classList.remove("pc-drop");
      addFiles(e.dataTransfer.files);
    };
    drop?.addEventListener("dragover", over);
    drop?.addEventListener("dragleave", leave);
    drop?.addEventListener("drop", dropped);
    return {
      focus() { if (!touch()) input.focus(); },
      busy(on) { q(".pc-stop").hidden = !on; },
      restore(t) {   // put an unsent message back, unless something else has been typed
        if (input.value.trim()) return false;
        input.value = t; grow(); input.focus();
        if (key) store.set(key, t);
        return true;
      },
      placeholder(t) { if (input.placeholder !== t) { input.placeholder = t; input.setAttribute("aria-label", t); } },
      dispose() {
        drop?.removeEventListener("dragover", over); drop?.removeEventListener("dragleave", leave);
        drop?.removeEventListener("drop", dropped); drop?.classList.remove("pc-drop");
        atts.forEach((a) => a.url && URL.revokeObjectURL(a.url));
      },
    };
  }

  /* ---------------- question and permission cards ---------------- */
  const TOOL_VERB = { Bash: "run a command", Write: "write a file", Edit: "edit a file", MultiEdit: "edit a file",
    NotebookEdit: "edit a notebook", WebFetch: "open a web page", WebSearch: "search the web", Read: "read a file" };
  const WHERE = { session: "in this chat", localSettings: "in this project", projectSettings: "in this project", userSettings: "everywhere" };
  const MODES = { acceptEdits: "accept edits", auto: "use auto mode", bypassPermissions: "stop asking", plan: "use plan mode", default: "ask each time" };

  function alwaysLabel(sg) {
    const where = WHERE[sg.destination] || "";
    if (sg.type === "setMode") return `Yes, and ${MODES[sg.mode] || sg.mode} from now on`;
    if (sg.type === "addDirectories") return `Yes, and always allow ${(sg.directories || []).join(", ")} ${where}`;
    if (sg.type === "addRules") {
      const rules = (sg.rules || []).map((r) => r.ruleContent || r.toolName).join(", ");
      return `Yes, and don't ask again for ${rules} ${where}`;
    }
    return null;
  }

  function permissionDetail(a, cwd) {
    const i = a.input || {};
    if (a.tool === "ExitPlanMode") return `<div class="pc-md pc-plan">${md(i.plan || "", cwd)}</div>`;
    if (i.command) return `${i.description ? `<p class="pc-ask-sub">${esc(i.description)}</p>` : ""}<pre>${esc(i.command)}</pre>`;
    const path = i.file_path || i.notebook_path;
    if (path && i.old_string != null) {
      return `<p class="pc-ask-sub">${esc(path)}</p><pre class="pc-diff">${[...String(i.old_string).split("\n").map((l) => `<del>- ${esc(l)}</del>`),
        ...String(i.new_string ?? "").split("\n").map((l) => `<ins>+ ${esc(l)}</ins>`)].join("")}</pre>`;
    }
    if (path) return `<p class="pc-ask-sub">${esc(path)}</p>${i.content != null ? `<pre>${esc(String(i.content).slice(0, 6000))}</pre>` : ""}`;
    return `<pre>${esc(JSON.stringify(i, null, 2).slice(0, 6000))}</pre>`;
  }

  function askCard(a, who, cwd) {
    if (a.kind === "permission") {
      const plan = a.tool === "ExitPlanMode";
      const always = (a.suggestions || []).map((sg, i) => [alwaysLabel(sg), i]).filter(([l]) => l);
      return `<form class="pc-question" data-ask="${esc(a.id)}" data-kind="permission">
        <div class="pc-name">${plan ? `${esc(who.nick)} has a plan` : `${esc(who.nick)} wants to ${esc(TOOL_VERB[a.tool] || `use ${String(a.tool).replace(/^mcp__/, "").replace(/__/g, ": ")}`)}`}</div>
        ${permissionDetail(a, cwd)}
        <div class="pc-q-btns"><button type="button" class="btn small primary" data-allow="">${plan ? "Approve plan" : "Allow once"}</button>
          ${always.map(([l, i]) => `<button type="button" class="btn small" data-allow="${i}">${esc(l)}</button>`).join("")}</div>
        <div class="pc-deny"><input type="text" name="why" placeholder="${plan ? "What to change (optional)" : "What to do instead (optional)"}" aria-label="What to do instead">
          <button type="submit" class="btn small danger">${plan ? "Keep planning" : "Deny"}</button></div></form>`;
    }
    const qs = a.input?.questions || [];
    return `<form class="pc-question" data-ask="${esc(a.id)}" data-kind="question">
      ${qs.map((x, qi) => `<fieldset class="pc-q"><legend>${esc(x.question)}${x.multiSelect ? ` <span class="muted">Pick any that apply</span>` : ""}</legend>
        ${(x.options || []).map((o, oi) => `<label class="pc-opt"><input type="${x.multiSelect ? "checkbox" : "radio"}" name="q${qi}" value="${oi}">
          <span><b>${esc(o.label)}</b>${o.description ? `<small>${esc(o.description)}</small>` : ""}${o.preview ? `<pre>${esc(o.preview)}</pre>` : ""}</span></label>`).join("")}
        <label class="pc-opt pc-other"><input type="${x.multiSelect ? "checkbox" : "radio"}" name="q${qi}" value="other">
          <span><input type="text" data-other="${qi}" placeholder="Something else" aria-label="Your own answer to: ${esc(x.question)}"></span></label></fieldset>`).join("")}
      <div class="pc-q-btns"><button type="submit" class="btn small primary">Send answer${qs.length > 1 ? "s" : ""}</button>
        <button type="button" class="btn small ghost" data-to-terminal>Answer in the terminal</button></div></form>`;
  }

  // Claude Code's numbered choices ("❯ 1. Yes", "  2. No") on a screen that came without structured data.
  const choices = (screen) => [...(screen || "").matchAll(/^\s*(?:❯\s*)?([1-9])\.\s+(.+?)\s*$/gm)].map((m) => ({ key: m[1], label: m[2] }));
  function screenCard(text, who, terminal) {
    const rule = (l) => /^[─━]{8,}/.test(l.trim());
    let lines = (text || "").split("\n").map((l) => l.replace(/\s+$/, ""));
    while (lines.length && (!lines.at(-1).trim() || rule(lines.at(-1)))) lines.pop();
    const top = lines.findLastIndex(rule);
    if (top >= 0) lines = lines.slice(top + 1);
    const screen = lines.filter((l) => l.trim()).slice(-24).join("\n");
    return `<div class="pc-question"><div class="pc-name">${esc(who.nick)} needs an answer</div><pre>${esc(screen)}</pre>
      <div class="pc-q-btns">${choices(screen).map((o) => `<button class="btn small" data-key="${esc(o.key)}">${esc(o.key)}. ${esc(o.label.slice(0, 60))}</button>`).join("")}</div>
      <div class="pc-q-btns"><button class="btn small ghost" data-key="Up" aria-label="Up">↑</button><button class="btn small ghost" data-key="Down" aria-label="Down">↓</button>
        <button class="btn small ghost" data-key="Enter">Enter</button><button class="btn small ghost" data-key="Escape">Esc</button>
        <a class="btn small ghost" href="${esc(terminal)}" data-open-terminal>Open the terminal</a></div></div>`;
  }
  const trustCard = (cwd) => `<div class="pc-question"><div class="pc-name">Trust this folder?</div>
      <p class="pc-ask-sub">${esc(cwd)}</p><p class="pc-ask-sub">Claude Code asks the first time it opens a folder. Files in it can run code without asking.</p>
      <div class="pc-q-btns"><button class="btn small primary" data-trust="1">Trust it</button><button class="btn small" data-trust="">No, close the chat</button></div></div>`;

  /* ---------------- the conversation ---------------- */
  /* opts: fetch(rev, limit) -> {items, status, asks, screen, cwd, name, rev, more} or {unchanged}; send(text);
     who() -> {nick, color}; terminal() -> href. Optional: special(item) -> html or null, head(data), tail(data),
     empty(data), note(status) -> placeholder, onData(data), first (message already sent), readOnly, draft, drop. */
  function mountChat(root, opts) {
    root.innerHTML = `<div class="scroll pc-scroll"><div class="pc-thread" aria-live="polite"><p class="muted pc-empty">Loading…</p></div></div><div class="pc-foot"></div>`;
    const sc = root.querySelector(".pc-scroll"), thread = root.querySelector(".pc-thread");
    let disposed = false, timer = null, data = null, rev = "", limit = 300, loading = false, again = false;
    let pending = opts.first ? [{ text: opts.first, seen: 0 }] : [];
    const open = new Set();          // tool groups and cards the person expanded, kept across refreshes
    const nodes = new Map();         // key -> {el, html}: only blocks that changed are redrawn
    const who = () => opts.who(data);
    const squash = (t) => t.replace(/\s+/g, " ").trim();
    const countOf = (text) => (data?.items || []).filter((i) => i.role === "user" && squash(i.text) === squash(text)).length;

    const box = opts.readOnly ? null : composer(root.querySelector(".pc-foot"), {
      drop: opts.drop || root, draft: opts.draft,
      placeholder: opts.placeholder?.(null) || "Message",
      async onSend(text) {
        const p = { text, seen: countOf(text) };
        pending.push(p); draw(true);
        try {
          const r = await opts.send(text, data);
          if (r?.answered) pending = pending.filter((x) => x !== p);   // shown as the question's answer instead
        } catch (e) { pending = pending.filter((x) => x !== p); draw(); throw e; }
        rev = ""; load();
      },
      onStop: () => act(async () => {
        const r = await api("/api/chat/stop", { method: "POST", body: { name: data?.name } });
        if (r.unsent && box.restore(r.unsent)) toast(`Stopped before ${who().nick} started. Your message is back in the box.`, 4000);
      }),
    });

    function toolGroup(run) {
      const names = [...new Set(run.map((t) => (t.name || "").replace(/^mcp__/, "").replace(/__/g, ": ")))];
      const failed = run.filter((t) => t.error).length;
      return `<details class="pc-tools"><summary>
          <span class="pc-tools-n">${run.length === 1 ? "Used a tool" : `Used ${run.length} tools`}${failed ? ` · ${failed} failed` : ""}</span>
          <span class="muted pc-tools-names">${esc(names.slice(0, 4).join(", "))}${names.length > 4 ? "…" : ""}</span></summary>
        <div class="pc-tools-list">${run.map((t) => `<details class="pc-tool${t.error ? " err" : ""}"><summary><span class="tname">${esc(t.name)}</span>
          <span class="tsum">${esc(t.summary)}</span></summary><pre>${esc(t.input)}</pre>${t.result != null ? `<pre>${esc(t.result)}</pre>` : ""}</details>`).join("")}</div></details>`;
    }

    function blocks() {
      const out = [], cwd = data?.cwd || "", me = who(), items = data?.items || [];
      const used = new Map();
      const add = (k, html) => {     // keys come from timestamps, so they hold when older messages are loaded
        const n = used.get(k) || 0; used.set(k, n + 1);
        out.push([`${k}#${n}`, html]);
      };
      const head = opts.head?.(data);
      if (head) add("head", head);
      if (data?.more) add("more", `<button type="button" class="btn small ghost pc-more" data-more>Show earlier messages</button>`);
      let run = [];
      const flush = () => { if (run.length) { add(`tools|${run[0].ts}`, toolGroup(run)); run = []; } };
      for (const it of items) {
        if (it.role === "tool" && it.name === "AskUserQuestion") {
          if (it.answers?.length) {
            flush();
            add(`qa|${it.ts}`, `<div class="pc-msg pc-user"><div class="pc-bubble pc-qa">${it.answers.map((x) => `<span class="muted">${esc(x.q)}</span><span>${esc(x.a)}</span>`).join("")}</div></div>`);
          }
          continue;
        }
        const special = opts.special?.(it, data);
        if (it.role === "tool" && !special) { run.push(it); continue; }
        flush();
        if (special) add(`x|${it.ts}`, special);
        else if (it.role === "note") add(`n|${it.ts}`, `<div class="pc-cont muted">${esc(it.text)}</div>`);
        else if (it.role === "user") {
          const [text, files] = splitAttachments(it.text, cwd);
          add(`u|${it.ts}`, `<div class="pc-msg pc-user">${attachHtml(files)}${text ? `<div class="pc-bubble">${esc(text)}</div>` : ""}<div class="pc-meta">${esc(time(it.ts))}</div></div>`);
        } else if (it.role === "assistant") {
          add(`a|${it.ts}`, `<div class="pc-msg pc-ai">${avatar(me)}<div class="pc-ai-body"><div class="pc-name">${esc(me.nick)}
            <span class="muted">${esc(time(it.ts))}</span><button type="button" class="pc-copy" data-copy title="Copy this message">Copy</button></div><div class="pc-md">${md(it.text, cwd)}</div></div></div>`);
        }
      }
      flush();
      const st = data?.status, asks = data?.asks || [];
      for (const p of pending) {
        const [text, files] = splitAttachments(p.text, cwd);
        add("p", `<div class="pc-msg pc-user pending">${attachHtml(files)}${text ? `<div class="pc-bubble">${esc(text)}</div>` : ""}<div class="pc-meta">${st === "busy" && items.length ? `Queued, ${esc(me.nick)} reads it soon` : "Sending…"}</div></div>`);
      }
      const tail = opts.tail?.(data);
      if (tail) add("tail", tail);
      for (const a of asks) add(`ask|${a.id}`, askCard(a, me, cwd));
      if (!asks.length && st === "trust") add("trust", trustCard(cwd));
      else if (!asks.length && st === "waiting" && data.screen) add("screen", screenCard(data.screen, me, opts.terminal?.(data) || "#/"));
      else if (!asks.length && (st === "busy" || st === "starting" || pending.length)) {
        const last = items.at(-1);
        const doing = st === "busy" && last?.role === "tool" && last.result == null ? `${last.name}${last.summary ? `: ${last.summary}` : ""}` : st === "starting" ? "Starting…" : "";
        add("typing", `<div class="pc-msg pc-ai">${avatar(me)}<div class="pc-ai-body"><div class="pc-typing"><i></i><i></i><i></i>${doing ? `<span class="muted">${esc(doing.slice(0, 120))}</span>` : ""}</div></div></div>`);
      }
      if (!out.length) add("empty", opts.empty?.(data) || `<div class="pc-empty"><p class="muted">No messages yet.</p></div>`);
      return out;
    }

    function draw(toBottom = false) {
      if (disposed || (!data && !pending.length)) return;
      if (data) pending = pending.filter((p) => countOf(p.text) <= p.seen);
      const stick = toBottom || !thread.dataset.done || sc.scrollHeight - sc.scrollTop - sc.clientHeight < 120;
      const anchor = draw.keep ? sc.scrollHeight - sc.scrollTop : null;
      const want = blocks(), keys = new Set(want.map(([k]) => k));
      if (!thread.dataset.done) { thread.textContent = ""; thread.dataset.done = "1"; }
      for (const [k, n] of nodes) if (!keys.has(k)) { n.el.remove(); nodes.delete(k); }
      let at = thread.firstElementChild;
      for (const [k, html] of want) {
        let n = nodes.get(k);
        if (!n || n.html !== html) {
          const t = document.createElement("template");
          t.innerHTML = html.trim();
          const el = t.content.firstElementChild;
          [el, ...el.querySelectorAll("details")].filter((d) => d.tagName === "DETAILS").forEach((d, i) => {
            d.dataset.k = `${k}/${i}`;
            if (open.has(d.dataset.k)) d.open = true;
          });
          if (n) { if (at === n.el) at = el; n.el.replaceWith(el); }
          n = { el, html }; nodes.set(k, n);
        }
        if (n.el === at) at = at.nextElementSibling;
        else thread.insertBefore(n.el, at);
      }
      if (anchor != null) { sc.scrollTop = sc.scrollHeight - anchor; draw.keep = false; }
      else if (stick) sc.scrollTop = sc.scrollHeight;
      box?.busy(data?.status === "busy");
      if (data) box?.placeholder(opts.placeholder?.(data) || `Message ${who().nick}`);
    }

    async function load() {
      if (disposed) return;
      if (loading) { again = true; return; }
      loading = true;
      clearTimeout(timer);
      try {
        const d = await opts.fetch(rev, limit);
        if (disposed) return;
        if (!d.unchanged) { data = d; rev = d.rev || ""; opts.onData?.(d); }
        if (!d.unchanged) draw();   // nothing new: a phone needn't render it all again
      } catch (e) {
        if (!data && !disposed) thread.innerHTML = `<p class="muted pc-empty">${esc(e.message)}</p>`;
      } finally { loading = false; }
      if (disposed || (opts.readOnly && data)) return;
      if (again) { again = false; return load(); }
      const fast = ["busy", "waiting", "starting", "trust"].includes(data?.status) || pending.length || data?.rotation;
      timer = setTimeout(load, document.hidden ? 10000 : fast ? 1000 : 3000);
    }

    async function act(fn) {
      try { await fn(); } catch (e) { toast(e.message, 5000); }
      rev = ""; load();
    }
    const press = (k) => act(() => api(`/api/tmux/${encodeURIComponent(data?.name || data?.session)}/send`, { method: "POST", body: { key: k } }));
    const answer = (id, body) => act(() => api(`/api/chat/asks/${id}`, { method: "POST", body }));

    thread.addEventListener("click", (e) => {
      const t = e.target, ask = t.closest("[data-ask]")?.dataset.ask;
      const b = t.closest("button, a");
      if (!b) return;
      if (b.dataset.key) press(b.dataset.key);
      else if (b.dataset.allow !== undefined) answer(ask, { allow: true, suggestion: b.dataset.allow === "" ? null : +b.dataset.allow });
      else if (b.dataset.toTerminal !== undefined) answer(ask, { terminal: true }).then(() => opts.openTerminal?.());
      else if (b.dataset.openTerminal !== undefined && opts.openTerminal) { e.preventDefault(); opts.openTerminal(); }
      else if (b.dataset.trust !== undefined) { b.disabled = true; act(() => api("/api/chat/trust", { method: "POST", body: { name: data.name, trust: !!b.dataset.trust } })); }
      else if (b.dataset.more !== undefined) { limit = Math.min(5000, limit * 4); draw.keep = true; rev = ""; load(); }
      else if (b.dataset.copy !== undefined) {
        const i = data.items.filter((x) => x.role === "assistant");
        const n = [...thread.querySelectorAll("[data-copy]")].indexOf(b);
        if (i[n]) window.sidus.copyWithToast(i[n].text);
      }
    });
    thread.addEventListener("input", (e) => {   // typing your own answer picks it
      const i = e.target.dataset?.other;
      if (i !== undefined) e.target.closest("fieldset").querySelector("[value=other]").checked = !!e.target.value.trim();
    });
    thread.addEventListener("submit", (e) => {
      e.preventDefault();
      const f = e.target, id = f.dataset.ask;
      if (f.dataset.kind === "permission") return answer(id, { allow: false, message: f.elements.why.value });
      const qs = data.asks.find((a) => a.id === id)?.input.questions || [], answers = {};
      for (const [qi, x] of qs.entries()) {
        const picked = [...f.querySelectorAll(`[name=q${qi}]:checked`)].map((c) => (c.value === "other"
          ? f.querySelector(`[data-other="${qi}"]`).value.trim() : x.options[+c.value].label)).filter(Boolean);
        if (!picked.length) return toast(qs.length > 1 ? `Answer "${x.question}" first` : "Pick an answer first");
        answers[x.question] = picked.join(", ");
      }
      answer(id, { answers });
    });
    thread.addEventListener("toggle", (e) => {
      const k = e.target.dataset?.k;
      if (k) e.target.open ? open.add(k) : open.delete(k);
    }, true);
    const onVis = () => { if (!document.hidden) load(); };
    document.addEventListener("visibilitychange", onVis);
    if (pending.length) draw(true);
    load();
    setTimeout(() => !disposed && box?.focus(), 50);
    return {
      reload() { rev = ""; load(); },
      dispose() { disposed = true; clearTimeout(timer); document.removeEventListener("visibilitychange", onVis); box?.dispose(); },
    };
  }

  /* ---------------- a session's chat (the Chat tab) ---------------- */
  const COLOR = { claude: "#c2613f", codex: "#0f8a6d", opencode: "#4b6bd6", gemini: "#8a5bd1" };
  const firstMessages = {};         // conversation ID or tab name -> message sent from the new-chat page

  function sessionChat(root, { sid, name, agent, nick, openTerminal, onData }) {
    const ref = sid || name;
    const first = firstMessages[ref];
    delete firstMessages[ref];
    return mountChat(root, {
      first, draft: ref, openTerminal,
      fetch: (rev, limit) => api(`/api/chat?${new URLSearchParams({ sid: sid || "", name: sid ? "" : name || "", rev, limit })}`, { timeout: 20000 }),
      send: async (text) => {
        const r = await api("/api/chat/send", { method: "POST", body: { sid: sid || "", name: sid ? "" : name || "", text } });
        if (r.resumed) loadSessions();
        return r;
      },
      who: () => ({ nick, color: COLOR[agent] || "#888" }),
      terminal: (d) => `#/t/${encodeURIComponent(d?.name || name || "")}`,
      placeholder: (d) => (["stopped", "exited"].includes(d?.status) ? `Message ${nick} to continue this chat` : `Message ${nick}`),
      onData,
    });
  }

  /* ---------------- #/new: a direct chat, without the project manager ---------------- */
  function newChatView() {
    const spaces = state.me?.workspaces || [];
    const last = store.get("sidus.new.cwd");
    const folders = () => [...new Set([last, ...spaces, ...state.sessions.map((s) => s.cwd)].filter(Boolean))].slice(0, 14);
    const label = (p) => p.split("/").filter(Boolean).slice(-2).join("/") || p;
    const pick = (id, title, options) => `<select class="pc-pick" id="${id}" title="${title}" aria-label="${title}">${options.map(([v, l]) =>
      `<option value="${esc(v)}"${store.get(`sidus.new.${id.slice(3)}`) === v ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
    setMain(`${topbar("Direct chat")}<div class="pc-new" id="pc-new"><div class="pc-new-in"><h1>What are we working on?</h1>
      <div id="nc-box"></div>
      <div class="pc-new-links"><button type="button" class="btn small ghost" id="nc-more">More options: Codex, local models, shell, clone a repo</button></div>
      <div id="nc-live"></div></div></div>`);
    const root = document.querySelector("#pc-new");
    const box = composer(document.querySelector("#nc-box"), {
      drop: root, draft: "new", placeholder: "Message Claude",
      extra: `<select class="pc-pick" id="nc-project" title="Project" aria-label="Project" hidden></select>`
        + pick("nc-cwd", "Folder Claude works in", folders().map((p) => [p, label(p)]))
        + pick("nc-model", "Model", [["", "Default model"], ["opus", "Opus"], ["sonnet", "Sonnet"], ["haiku", "Haiku"]])
        + pick("nc-mode", "When Claude asks before acting", [["", "Default mode"], ["default", "Ask first"], ["acceptEdits", "Accept edits"], ["plan", "Plan first"], ["auto", "Auto"], ["bypassPermissions", "Never ask"]]),
      async onSend(text) {
        const r = await api("/api/tmux/new", { method: "POST", body: { prompt: text, project_id: +val("project") || null, cwd: val("cwd"), model: val("model"), permission_mode: val("mode") } });
        firstMessages[r.claude_id || r.name] = text;
        await loadSessions().catch(() => {});
        location.hash = r.claude_id ? `#/s/${r.claude_id}` : `#/t/${r.name}`;
      },
    });
    const val = (k) => document.querySelector(`#nc-${k}`)?.value || "";
    root.addEventListener("change", (e) => { if (e.target.id === "nc-project") return useFolder();   // not remembered: a project is chosen each time
      if (e.target.matches(".pc-pick")) store.set(`sidus.new.${e.target.id.slice(3)}`, e.target.value); });
    function useFolder() {
      const folder = state.projects.find((p) => p.id === +val("project"))?.folder;
      if (!folder) return;
      const sel = document.querySelector("#nc-cwd");
      if (![...sel.options].some((o) => o.value === folder)) sel.add(new Option(label(folder), folder));
      sel.value = folder;
    }
    document.querySelector("#nc-more").addEventListener("click", () => openNewSession());

    function live() {
      const el = document.querySelector("#nc-live");
      if (!el) return;
      const proj = document.querySelector("#nc-project");
      const opts = window.sidus.projectOptions(+proj.value);
      if (proj.dataset.opts !== opts.replace(" selected", "")) {
        proj.innerHTML = opts;
        proj.dataset.opts = opts.replace(" selected", "");
      }
      proj.hidden = !state.projects.length;
      const sel = document.querySelector("#nc-cwd");
      for (const p of folders()) if (![...sel.options].some((o) => o.value === p)) sel.add(new Option(label(p), p));
      const rows = state.sessions.filter((s) => s.tmux?.claude)
        .sort((a, b) => (b.tmux.claude.status === "waiting") - (a.tmux.claude.status === "waiting") || (b.updated || 0) - (a.updated || 0)).slice(0, 5);
      const html = rows.map((s) => { const st = window.sidus.liveStatus(s); return `<a class="pc-hist" href="${esc(window.sidus.sessionHref(s))}"><span class="pc-hist-t">${esc(s.title)}</span>
        <span class="muted"><span class="dot ${st}"></span> ${esc(window.sidus.STATUS_TEXT[st])} · ${esc(s.project || "")}</span></a>`; }).join("");
      const full = html && `<h2>Running now</h2>${html}`;
      if (live.html !== full) { live.html = full; el.innerHTML = full; }
    }
    live.html = null;
    live();
    setTimeout(() => box.focus(), 50);
    return { onSessions: live, dispose() { box.dispose(); } };
  }

  Object.assign(window.sidus, { mountChat, sessionChat, avatar });
  window.sidus.registerRoute(/^#\/new\/?$/, () => newChatView());
})();
