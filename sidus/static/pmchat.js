/* #/pm: the project manager's chat. The conversation itself is chat.js; this adds what only the PM has: handoff and
   report cards, the daily new chat with its handoff note, and the chat history. The terminal is at #/t/pm. */
(() => {
  const { api, esc, toast, setMain, fileLinks, state, mountChat, avatar, ui } = window.sidus;

  const STATUS = { waiting: "Waiting", needs_ok: "Needs your OK", queued: "Starting", running: "Running",
    needs_you: "Blocked", done: "Done", failed: "Failed", cancelled: "Cancelled" };
  const md = (t) => fileLinks(DOMPurify.sanitize(marked.parse(t || "", { breaks: false, gfm: true })));
  const chip = (s) => ui.statusBadge(s, STATUS[s] || s);
  const day = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

  const pastHref = (c) => `#/pm/chat/${encodeURIComponent(c.conversation_id || c.claude_id)}${c.platform && c.platform !== "claude" ? `?platform=${encodeURIComponent(c.platform)}` : ""}`;

  function card(it, data) {
    const t = data.tasks?.[it.task] || { id: it.task, title: "", status: "" };
    const a = data.agents?.[t.agent] || { nick: t.agent || "?", role: "", color: "#888" };
    const report = it.role === "report";
    const body = report ? (t.result || it.text.replace(/^\[Sidus\][^:]*:\s*/, "")) : "";
    return `<div class="pc-card${report ? " report" : ""}" style="--c:${esc(a.color)}">
      ${avatar(a, 30)}
      <div class="pc-card-main">
        <div class="pc-card-head">${report ? `<b>${esc(a.nick)}</b> reported back` : `Handed to <b>${esc(a.nick)}</b>`} <span class="muted">· ${esc(a.role)}</span></div>
        <div class="pc-card-title">#${esc(t.id)} ${esc(t.title || "")} ${t.status ? chip(t.status) : ""}</div>
        ${body ? `<details><summary class="muted">Summary</summary><div class="pc-md">${md(body)}</div></details>` : ""}
        <div class="pc-card-links">${t.session ? `<a href="#/t/${encodeURIComponent(t.session)}">Open chat</a>` : ""}<a href="#/tasks">Tasks</a></div>
      </div></div>`;
  }

  /* pastId: show that earlier chat read-only, from /api/pm/chats/<id>. Otherwise the live chat. */
  function chatView(pastId = null) {
    const pastPlatform = new URLSearchParams(location.hash.split("?")[1] || "").get("platform") || "claude";
    setMain(`<div class="topbar pc-top"><a class="icon-btn" href="#/" aria-label="Back to Inbox" title="Back to Inbox">←</a>${ui.iconButton({ icon: "menu", ariaLabel: "Open session list", title: "Open session list", className: "only-mobile", attrs: 'data-act="menu"' })}
        <h1 class="pc-who" id="pc-who">Project manager</h1>
        <select id="pc-project" aria-label="Project of this chat" title="Project of this chat" hidden></select>
        ${pastId ? `<a class="btn small ghost" href="#/pm/history">History</a><a class="btn small" href="#/pm">Current chat</a>`
          : `<button type="button" class="btn small ghost" id="pc-new-chat" title="Writes a handoff note, then starts fresh">New chat</button>
        <a class="btn small ghost" href="#/pm/history">History</a>
        <a class="btn small ghost" href="#/t/pm" title="The same chat as a terminal">Terminal</a>`}</div>
      <div id="pc-root" class="pc-root"></div>`);
    const pm = (d) => d?.pm || state.pm?.agent || { nick: "Project manager", role: "", color: "#5b4fd6" };

    async function fetchLive(rev) {
      const d = await api(`/api/pm/chat?${new URLSearchParams({ rev: rev || "" })}`, { timeout: 20000 });
      if (!d.session && !d.rotation) await api("/api/pm/session", { method: "POST" });
      const trust = /trust this folder/i.test(d.question || "");
      return { ...d, name: d.session, screen: d.question, status: d.status || (trust ? "trust" : "starting") };
    }

    let chatId = null;
    function syncProject() {
      const el = document.querySelector("#pc-project");
      if (!el || document.activeElement === el) return;
      const current = state.sessions.find((s) => s.id === chatId)?.project_id;
      const html = window.sidus.projectOptions(current);
      if (el.dataset.opts !== html) { el.innerHTML = html; el.dataset.opts = html; }
      el.hidden = !chatId || !state.projects.length;
    }
    document.querySelector("#pc-project").addEventListener("change", async (e) => {
      e.target.blur();
      await window.sidus.moveChat(chatId, +e.target.value);
      syncProject();
    });

    function title(d) {
      chatId = pastId || d.claude_id;
      syncProject();
      const who = pm(d), busy = d.status === "busy", waiting = d.status === "waiting" || d.status === "trust";
      const st = pastId ? `Chat from ${day(d.chat.started)}${d.chat.ended ? ", read only" : ""}`
        : d.rotation ? "Starting a new chat…" : waiting ? "Needs an answer" : busy ? "Working…" : d.status === "exited" ? "Stopped" : d.status === "starting" ? "Starting…" : "Ready";
      document.querySelector("#pc-who").innerHTML = `${avatar(who, 26)}<span class="pc-who-t"><b>${esc(who.nick || "Project manager")}</b>
        <span class="muted">${esc(who.role || "")} ${d.platform && d.platform.id !== "claude" ? `· ${esc(d.platform.label)} ` : ""}${d.platform?.limited ? "· Only proposes " : ""}${d.sandboxed ? "· Sandboxed " : ""}· <span class="pc-st${busy ? " busy" : waiting ? " wait" : ""}">${esc(st)}</span></span></span>`;
    }

    const view = mountChat(document.querySelector("#pc-root"), {
      readOnly: !!pastId, draft: "pm",
      fetch: (rev) => (pastId ? api(`/api/pm/chats/${encodeURIComponent(pastId)}?platform=${encodeURIComponent(pastPlatform)}`) : fetchLive(rev)),
      send(text, d) {
        if (d?.rotation) throw new Error("A new chat is starting. Send this in a moment.");
        return api("/api/pm/send", { method: "POST", body: { text } });
      },
      who: pm,
      terminal: () => "#/t/pm",
      openTerminal() { location.hash = "#/t/pm"; },
      onData: title,
      special(it, d) {
        if (it.role === "handoff" || it.role === "report") return card(it, d);
        if (it.role !== "user" || !/^\[Sidus\] /.test(it.text || "")) return null;
        const text = /handoff note/i.test(it.text) ? `Sidus asked ${pm(d).nick} for a handoff note before starting a new chat`
          : it.text.replace(/^\[Sidus\] /, "").slice(0, 200);
        return `<div class="pc-cont muted">${esc(text)}</div>`;
      },
      head(d) {
        const prev = !pastId && d?.previous;
        return prev ? `<div class="pc-cont muted">Continues from the chat of ${esc(day(prev.started))} · <a href="${esc(pastHref(prev))}">${prev.note ? "its handoff note" : "open it"}</a></div>` : "";
      },
      tail(d) {
        if (pastId && d?.note) {
          return `<details class="pc-note"><summary>Handoff note ${esc(pm(d).nick)} wrote when this chat ended
            <span class="muted">${esc(day(d.chat.ended))}, ${esc(clock(d.chat.ended))}</span></summary><div class="pc-md">${md(d.note)}</div></details>`;
        }
        if (!pastId && d?.status === "exited") {
          return `<div class="pc-question"><div class="pc-name">${esc(pm(d).nick)}'s ${d.sandboxed ? "sandbox" : "chat"} ended</div><pre>${esc((d.question || "").trim().split("\n").slice(-24).join("\n"))}</pre>
            <div class="pc-q-btns"><button type="button" class="btn small" id="pc-restart">Restart</button></div></div>`;
        }
        return !pastId && d?.rotation ? `<div class="pc-cont muted">${esc(pm(d).nick)} is writing a handoff note; a new chat starts in a moment.</div>` : "";
      },
      empty(d) {
        const who = pm(d);
        return pastId ? `<div class="pc-empty"><p class="muted">Nothing was said in this chat.</p></div>`
          : `<div class="pc-empty">${avatar(who, 48)}<h2>${esc(who.nick)}</h2><p class="muted">${esc(who.role || "Project manager")}. Ask a question or describe some work; ${esc(who.nick)} hands it to the right worker and reports back here.</p></div>`;
      },
    });
    document.querySelector("#pc-root").addEventListener("click", async (e) => {
      if (e.target.id !== "pc-restart") return;
      e.target.disabled = true;
      try { await api("/api/pm/session", { method: "POST" }); } catch (err) { toast(err.message, 6000); e.target.disabled = false; }
      view.reload();
    });
    document.querySelector("#pc-new-chat")?.addEventListener("click", async () => {
      const nick = pm().nick;
      const ask = `Start a new chat with ${nick}? ${nick} writes a handoff note first, and the new chat reads it. This chat stays in History.`;
      const start = async (project_id) => {
        try { await api("/api/pm/new-chat", { method: "POST", body: { project_id } }); toast(`${nick} is writing a handoff note`); } catch (err) { toast(err.message); }
        view.reload();
      };
      if (!state.projects.length) { if (await ui.confirm(ask, { title: "New chat", confirmLabel: "Start" })) start(null); return; }
      const dlg = document.querySelector("#dialog");
      dlg.innerHTML = `<form method="dialog"><h2>New chat</h2><p>${esc(ask)}</p>
        <label class="field"><span>Project</span><select id="pn-project">${window.sidus.projectOptions()}</select></label>
        <div class="dialog-actions"><button class="btn" value="">Cancel</button><button class="btn primary" value="go">Start</button></div></form>`;
      dlg.returnValue = "";
      dlg.addEventListener("close", () => { if (dlg.returnValue === "go") start(+dlg.querySelector("#pn-project").value || null); }, { once: true });
      dlg.showModal();
    });
    return { ...view, onSessions: syncProject };
  }

  /* ---------------- #/pm/history ---------------- */
  function historyView() {
    setMain(`<div class="topbar pc-top"><a class="icon-btn" href="#/" aria-label="Back to Inbox" title="Back to Inbox">←</a>${ui.iconButton({ icon: "menu", ariaLabel: "Open session list", title: "Open session list", className: "only-mobile", attrs: 'data-act="menu"' })}
        <h1 class="t pc-who">Chat history</h1><a class="btn small" href="#/pm">Current chat</a></div>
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
        const href = c.ended ? pastHref(c) : "#/pm";
        return `${head}<a class="pc-hist" href="${esc(href)}">
          <span class="pc-hist-t">${esc(c.title || "(nothing said)")}</span>
          <span class="muted">${esc(clock(c.started))}${c.ended ? `–${esc(clock(c.ended))}` : " · current chat"}${c.note ? " · handoff note" : ""}</span></a>`;
      }).join("");
    }).catch((e) => { if (!disposed) document.querySelector("#pc-hist").innerHTML = `<p class="muted">${esc(e.message)}</p>`; });
    return { dispose() { disposed = true; } };
  }

  window.sidus.registerRoute(/^#\/pm\/?$/, () => chatView());
  window.sidus.registerRoute(/^#\/pm\/history\/?$/, () => historyView());
  window.sidus.registerRoute(/^#\/pm\/chat\/([A-Za-z0-9_-]{1,200})(?:\?.*)?$/, (m) => chatView(m[1]));
})();
