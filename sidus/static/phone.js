/* Phone page: pair the Sidus phone app or a Telegram bot, see what Sidus sent it, answer from here too. Reads /api/notify. */
(() => {
  const { api, esc, toast, topbar, setMain } = window.sidus;
  const $ = (sel, root = document) => root.querySelector(sel);

  const LEVEL_TEXT = { info: "Info", update: "Update", warn: "Warning", needs: "Needs you", error: "Error" };
  const STATE_TEXT = { open: "Waiting for you", answered: "Answered", closed: "Closed", info: "" };
  const stamp = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never");
  const ago = (ts) => {
    if (!ts) return "never";
    const s = Date.now() / 1000 - ts;
    if (s < 90) return "just now";
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    return stamp(ts);
  };

  function qrSvg(text) {
    const qr = qrcode(0, "M");
    qr.addData(text);
    qr.make();
    return qr.createSvgTag({ cellSize: 5, margin: 4, scalable: true });
  }

  function view() {
    setMain(`${topbar("Phone")}<div class="scroll"><div class="page ag-page ph-page" id="ph">
      <div class="page-head"><div><h1>Phone</h1><p class="muted">Notifications and replies on your phone, through the Sidus app or Telegram.</p></div></div>
      <div id="ph-body"><p class="muted">Loading…</p></div></div></div>`);
    let disposed = false, data = null, pairing = null, timer = null, token = "";
    const drafts = {};

    function pairCard() {
      if (!data.relay) {
        return `<section class="ag-card"><h2>Set up a relay</h2>
          <p>The phone app talks to Sidus through a small relay: a public mailbox that only ever holds encrypted messages,
            so Sidus itself stays off the internet. Set <code>SIDUS_NOTIFY_RELAY</code> to its address (for example
            <code>https://relay.example.com</code>) and restart Sidus. See <a href="https://github.com/PresWiFi/sidus/blob/main/docs/phone.md" target="_blank" rel="noopener">docs/phone.md</a>.</p></section>`;
      }
      if (!data.paired && !pairing) {
        return `<section class="ag-card"><h2>Pair your phone</h2>
          <p>Install the Sidus app on your phone, then pair it here. Sidus encrypts every notification with a key only
            Sidus and the phone hold; the relay (<code>${esc(data.relay)}</code>) only passes sealed messages along.</p>
          <div class="form-actions"><button class="btn primary" data-ph="pair">Pair a phone</button></div></section>`;
      }
      const st = data.status || {};
      const qr = pairing ? `<div class="ph-pair">
          <div class="ph-qr" role="img" aria-label="Pairing QR code">${qrSvg(pairing.qr)}</div>
          <div><p>In the Sidus app, tap <b>Pair</b> and scan this code, or type it in:</p>
            <p class="ph-code">${esc(pairing.code)}</p>
            <p class="muted">Anyone with this code can read your notifications and reply. Hide it when you're done.</p>
            <button class="btn small" data-ph="hide">Hide code</button></div></div>` : "";
      return `<section class="ag-card"><h2>Paired phone</h2>
        ${qr}
        <dl class="ph-status">
          <dt>Paired</dt><dd>${stamp(data.paired_at)}</dd>
          <dt>Phone last heard</dt><dd>${ago(st.phone)}</dd>
          <dt>Last sent</dt><dd>${ago(st.sent)}</dd>
          <dt>Relay</dt><dd>${st.error ? `<span class="ag-bad">${esc(st.error)}</span>` : st.polled ? `<span class="ag-ok">Connected</span>` : "Connecting…"}</dd>
          ${data.feeds.map((f) => { const s = st.feeds?.[f] || {}; return `<dt>Feed: ${esc(f)}</dt><dd>${s.ok === false ? `<span class="ag-bad">${esc(s.error)}</span>` : s.ok ? `Checked ${ago(s.at)}` : "Not checked yet"}</dd>`; }).join("")}
        </dl>
        <label class="ph-toggle"><input type="checkbox" data-ph="sessions"${data.settings.sessions ? " checked" : ""}>
          Tell me when a session has finished working and is waiting for me (only when it isn't open anywhere)</label>
        <div class="form-actions">
          <button class="btn" data-ph="test">Send a test</button>
          ${pairing ? "" : `<button class="btn" data-ph="show">Show pairing code</button>`}
          <button class="btn ghost" data-ph="repair">Pair a different phone</button>
          <button class="btn ghost" data-ph="unpair">Unpair</button>
        </div></section>`;
    }

    function telegramCard() {
      const t = data.telegram, st = t.status || {};
      const form = `<form class="ph-token"><input type="password" autocomplete="off" spellcheck="false" placeholder="Bot token"
          aria-label="Telegram bot token" value="${esc(token)}"><button class="btn primary" type="submit">Save token</button></form>`;
      if (!t.configured) {
        return `<section class="ag-card"><h2>Telegram</h2>
          <p>Get notifications from a Telegram bot and reply to them. Create a bot with <b>@BotFather</b> and paste its token.
            Messages pass through Telegram's servers and are not end-to-end encrypted.</p>${form}</section>`;
      }
      const bot = t.bot ? `@${esc(t.bot)}` : "your bot";
      const error = st.error ? `<p class="ag-bad">${esc(st.error)}</p>` : "";
      const pair = t.paired ? `<dl class="ph-status">
            <dt>Paired with</dt><dd>${esc(t.who)} · ${stamp(t.paired_at)}</dd>
            <dt>Last sent</dt><dd>${ago(st.sent)}</dd></dl>`
        : t.code ? `<p>Send this code to ${bot} in a private chat before ${stamp(t.code.expires)}:</p><p class="ph-code">${esc(t.code.code)}</p>`
          : `<p>Not paired. Get a one-time code and send it to ${bot}.</p>`;
      const b = t.buttons || {};
      const buttons = t.paired ? `<label class="ph-toggle"><input type="checkbox" data-ph="tg-buttons"${b.on ? " checked" : ""}${b.problem && !b.on ? " disabled" : ""}>
          Decide from Telegram: approve or deny tasks and hires, merge (with a second tap) and answer questions. Whoever holds your unlocked phone can do this too.</label>
          ${b.problem ? `<p class="${b.on ? "ag-bad" : "muted"}">${b.on ? "Buttons don't work now. " : ""}${esc(b.problem)}</p>` : ""}` : "";
      return `<section class="ag-card"><h2>Telegram</h2>${pair}${error}${buttons}
        <label class="ph-toggle"><input type="checkbox" data-ph="telegram-approvals-waiting"${data.settings.telegram_approvals_waiting ? " checked" : ""}>
          Telegram: approvals and waiting only</label>
        <div class="form-actions">
          ${t.paired ? `<button class="btn" data-ph="test">Send a test</button><button class="btn ghost" data-ph="tg-unpair">Unpair</button>`
            : `<button class="btn primary" data-ph="tg-code">${t.code ? "New code" : "Get pairing code"}</button>`}
          <button class="btn ghost" data-ph="tg-remove">Remove bot</button>
        </div></section>`;
    }

    function exposedCard() {
      const kinds = { operator: "Operator turned on", prompt: "Scheduled prompts", script: "Script jobs", tab: "Tabs" };
      const rows = Object.entries(kinds).map(([kind, title]) => {
        const names = data.exposed.filter((x) => x.kind === kind).map((x) => esc(x.name));
        return names.length ? `<dt>${title}</dt><dd>${names.join(", ")}</dd>` : "";
      }).join("");
      return rows ? `<section class="ag-card"><h2>Outside the sandbox</h2>
        <p>These run without a sandbox, so they could read the Telegram bot token. This is a warning only; nothing is blocked.</p>
        <dl class="ph-status">${rows}</dl></section>` : "";
    }

    function noteRow(n) {
      const state = STATE_TEXT[n.state];
      const reply = n.state === "open" && n.target ? `<form class="ag-replybox" data-note="${n.id}">
          <textarea rows="2" maxlength="4000" placeholder="Reply" aria-label="Reply to ${esc(n.title)}">${esc(drafts[n.id] || "")}</textarea>
          <div class="ag-replybox-foot"><span class="muted">${n.target.kind === "tmux" ? "Typed into the session, then Enter" : "Sent to the agent"}</span>
          <button class="btn small" type="submit">Send</button></div></form>` : "";
      return `<li class="ph-note ph-${esc(n.state)}" data-id="${n.id}">
        <div class="ph-note-head">${window.sidus.ui.statusBadge(n.level === "error" ? "failed" : n.level === "update" ? "working" : n.level === "info" ? "idle" : "needs", LEVEL_TEXT[n.level] || n.level)}
          <b>${esc(n.title)}</b><span class="ag-time">${stamp(n.ts)} · ${esc(n.source)}${n.quiet ? " · silent" : ""}</span></div>
        ${n.body ? `<details><summary>Details</summary><pre class="ph-body">${esc(n.body)}</pre></details>` : ""}
        ${state ? `<p class="muted ph-state">${esc(state)}${n.answer ? `: “${esc(n.answer)}”` : ""}</p>` : ""}
        ${n.answer_error ? `<p class="ag-bad ph-state">${esc(n.answer_error)}</p>` : ""}
        ${reply}
        ${n.state === "open" || n.state === "info" ? `<button class="btn small ghost ph-dismiss" data-ph="dismiss">Dismiss</button>` : ""}
      </li>`;
    }

    function render() {
      if (disposed || !data) return;
      const notes = data.notes.length ? `<ul class="ph-notes">${data.notes.map(noteRow).join("")}</ul>`
        : `<p class="muted">Nothing yet. Scripts on this machine can send one with <code>sidus-notify "Title" "Text"</code>.</p>`;
      $("#ph-body").innerHTML = `${pairCard()}${telegramCard()}${exposedCard()}<section class="ag-card"><h2>Sent</h2>${notes}</section>`;
    }

    async function load() {
      try {
        data = await api("/api/notify");
        if (!document.activeElement?.closest?.(".ag-replybox, .ph-token")) render();
      } catch (ex) { if (!disposed) $("#ph-body").innerHTML = `<p class="error">${esc(ex.message)}</p>`; }
      if (!disposed) timer = setTimeout(load, document.hidden ? 30000 : 8000);
    }

    $("#ph").addEventListener("input", (e) => {
      if (e.target.closest(".ph-token")) token = e.target.value;
      const f = e.target.closest(".ag-replybox");
      if (f) drafts[f.dataset.note] = e.target.value;
    });
    $("#ph").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.closest(".ag-replybox")) e.target.closest("form").requestSubmit();
    });
    $("#ph").addEventListener("submit", async (e) => {
      if (e.target.closest(".ph-token")) {
        e.preventDefault();
        if (!token.trim()) return;
        try {
          await api("/api/notify/telegram/token", { method: "PUT", body: { token } });
          token = "";
          document.activeElement?.blur();
          toast("Bot saved");
        } catch (ex) { toast(ex.message, 6000); return; }
        clearTimeout(timer); load();
        return;
      }
      const f = e.target.closest(".ag-replybox");
      if (!f) return;
      e.preventDefault();
      const id = f.dataset.note, text = f.querySelector("textarea").value.trim();
      if (!text) return;
      try {
        await api(`/api/notify/notes/${id}/reply`, { method: "POST", body: { text } });
        delete drafts[id];
        toast("Reply sent");
      } catch (ex) { toast(ex.message, 6000); }
      clearTimeout(timer); load();
    });
    $("#ph").addEventListener("change", async (e) => {
      if (e.target.dataset.ph === "tg-buttons") {
        try { await api("/api/notify/telegram/buttons", { method: "PUT", body: { on: e.target.checked } }); }
        catch (ex) { toast(ex.message, 8000); }
        clearTimeout(timer); load();
        return;
      }
      const setting = e.target.dataset.ph;
      if (setting !== "sessions" && setting !== "telegram-approvals-waiting") return;
      const body = setting === "sessions" ? { sessions: e.target.checked } : { telegram_approvals_waiting: e.target.checked };
      try { await api("/api/notify/settings", { method: "PUT", body }); }
      catch (ex) { toast(ex.message, 6000); }
    });
    $("#ph").addEventListener("click", async (e) => {
      const b = e.target.closest("button[data-ph]");
      if (!b) return;
      const act = b.dataset.ph;
      if ((act === "repair" && !(await window.sidus.ui.confirm("Pair a different phone? The phone paired now stops getting notifications.", { title: "Pair phone", confirmLabel: "Pair" }))) ||
          (act === "unpair" && !(await window.sidus.ui.confirm("Unpair? The phone stops getting notifications.", { title: "Unpair phone", confirmLabel: "Unpair", danger: true }))) ||
          (act === "tg-unpair" && !(await window.sidus.ui.confirm("Unpair Telegram? It stops getting notifications.", { title: "Unpair Telegram", confirmLabel: "Unpair", danger: true }))) ||
          (act === "tg-remove" && !(await window.sidus.ui.confirm("Remove the bot? Sidus deletes its token and stops using Telegram.", { title: "Remove Telegram bot", confirmLabel: "Remove", danger: true })))) return;
      b.disabled = true;
      try {
        if (act === "pair" || act === "repair") pairing = await api("/api/notify/pair", { method: "POST" });
        else if (act === "show") pairing = await api("/api/notify/pairing");
        else if (act === "hide") pairing = null;
        else if (act === "unpair") { await api("/api/notify/unpair", { method: "POST" }); pairing = null; }
        else if (act === "tg-code") await api("/api/notify/telegram/code", { method: "POST" });
        else if (act === "tg-unpair") await api("/api/notify/telegram/unpair", { method: "POST" });
        else if (act === "tg-remove") await api("/api/notify/telegram/token", { method: "DELETE" });
        else if (act === "test") { await api("/api/notify/test", { method: "POST" }); toast("Test sent"); }
        else if (act === "dismiss") await api(`/api/notify/notes/${b.closest("[data-id]").dataset.id}/dismiss`, { method: "POST" });
      } catch (ex) { toast(ex.message, 6000); }
      finally { b.disabled = false; }
      clearTimeout(timer); load();
    });

    load();
    return { dispose() { disposed = true; clearTimeout(timer); pairing = null; } };
  }

  window.sidus.registerRoute(/^#\/phone\/?$/, () => view());
})();
