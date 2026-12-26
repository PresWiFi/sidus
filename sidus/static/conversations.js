/* #/conversations: every thread between team members, the owner's replies, closing and muting. Reads /api/pm. */
(() => {
  const { api, esc, fmt, toast, topbar, setMain } = window.sidus;
  const { avatar, when } = window.sidus.team;

  function view(wanted) {
    setMain(`${topbar("Conversations")}<div class="scroll"><div class="page tm-page" id="cn"><p class="muted">Loading…</p></div></div>`);
    let disposed = false;
    const who = (data, id) => (id === "owner" ? { nick: "You", color: "#1e293b" } : data.agents[id] || { nick: id, color: "#6b6a65" });
    const state = (t) => (t.needs_you ? "Needs your answer" : t.status === "open" ? "Open" : "Closed");

    async function load() {
      const root = document.getElementById("cn");
      if (root?.querySelector("textarea")?.value || root?.contains(document.activeElement) && document.activeElement.tagName === "TEXTAREA") return;
      let data;
      try { data = await api(wanted ? `/api/pm/threads/${wanted}` : "/api/pm/threads"); }
      catch (ex) { if (!disposed) document.getElementById("cn").innerHTML = `<p>${esc(ex.message)}</p>`; return; }
      if (disposed) return;
      document.getElementById("cn").innerHTML = wanted ? thread(data) : list(data);
    }
    const list = (data) => `<div class="page-head"><h1>Conversations</h1><p class="muted ag-sub">Questions between team members. Limits are in <a href="#/settings">Settings</a> under Automation.</p></div>
      <section class="ag-card">${data.threads.length ? `<ul class="tm-tasks">${data.threads.map((t) => `<li class="tm-task"><div class="tm-task-head">${avatar(who(data, t.opener), 28)}<div class="tm-task-main">
        <a href="#/conversations/${t.id}"><b>#${t.id} ${esc(t.subject)}</b></a><span class="muted">${esc(who(data, t.opener).nick)} · ${esc(when(t.updated))} · ${t.messages} message${t.messages === 1 ? "" : "s"} · ${fmt.tokens(t.tokens)} tokens</span></div>
        ${window.sidus.ui.statusBadge(t.status === "open" ? (t.pending ? "needs" : "working") : "idle", state(t))}</div></li>`).join("")}</ul>` : window.sidus.ui.emptyState({ title: "No conversations yet." })}</section>
      <section class="ag-card"><h2>Members</h2><p class="muted">A muted member can't ask questions.</p>${Object.entries(data.agents).map(([id, a]) => `<label class="check"><input type="checkbox" data-mute="${esc(id)}"${data.muted.includes(id) ? " checked" : ""}> Mute ${esc(a.nick)}</label>`).join("")}</section>`;
    function thread(data) {
      const t = data.thread, asked = data.messages.some((m) => m.recipient === "owner" && m.state === "pending");
      return `<div class="ag-back"><a href="#/conversations">← Conversations</a></div>
        <div class="page-head"><h1>#${t.id} ${esc(t.subject)}</h1><p class="muted ag-sub">${t.status === "open" ? "Open" : "Closed"}${t.task ? ` · <a href="#/tasks/${t.task}">task #${t.task}</a>` : ""}</p></div>
        <section class="ag-card"><ul class="tm-tasks">${data.messages.map((m) => {
          const a = who(data, m.sender), task = m.answer_task || null;
          return `<li class="tm-task"><div class="tm-task-head">${avatar(a, 28)}<div class="tm-task-main"><b>${esc(a.nick)} → ${esc(who(data, m.recipient).nick)}</b>
            <span class="muted">${esc(m.kind === "failed" ? "no answer" : m.kind)} · ${esc(when(m.ts))}${task ? ` · <a href="#/tasks/${task}">task #${task}</a>` : ""}</span></div></div>
            <p class="tm-note" style="white-space:pre-wrap">${esc(m.text)}</p>${m.context ? `<details class="tm-brief"><summary>Context</summary><pre>${esc(m.context)}</pre></details>` : ""}</li>`;
        }).join("")}</ul></section>
        ${asked ? `<form class="ag-card tm-form" id="cn-reply"><label>Your answer<textarea name="text" rows="4" maxlength="4000" required></textarea></label><div class="tm-actions"><button class="btn" type="submit">Send</button></div></form>` : ""}
        ${t.status === "open" ? `<button class="btn small ghost" data-close="${t.id}">Close thread</button>` : ""}`;
    }
    const root = document.getElementById("cn");
    root.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-close]");
      if (!b) return;
      try { await api(`/api/pm/threads/${b.dataset.close}/close`, { method: "POST" }); await load(); } catch (ex) { toast(ex.message, 6000); }
    });
    root.addEventListener("change", async (e) => {
      const id = e.target.dataset.mute;
      if (!id) return;
      try { await api(`/api/pm/mute/${encodeURIComponent(id)}`, { method: "PUT", body: { muted: e.target.checked } }); toast("Saved"); }
      catch (ex) { toast(ex.message, 6000); }
    });
    root.addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = e.target.elements.text;
      try { await api(`/api/pm/threads/${wanted}/reply`, { method: "POST", body: { text: text.value } }); text.value = ""; text.blur(); toast("Sent"); await load(); }
      catch (ex) { toast(ex.message, 6000); }
    });
    load();
    const timer = setInterval(() => !document.hidden && load(), 10000);
    return { dispose() { disposed = true; clearInterval(timer); } };
  }
  window.sidus.registerRoute(/^#\/conversations\/?$/, () => view());
  window.sidus.registerRoute(/^#\/conversations\/(\d+)$/, (m) => view(Number(m[1])));
})();
