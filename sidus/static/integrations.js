/* The Integrations card in Settings: read-only tokens, incoming and outgoing webhooks (docs/integrations.md). */
(() => {
  const { api, esc, fmt, toast, copyWithToast } = window.sidus;

  /* A delivery's payload. Every value is a stranger's text, so all of it is escaped. Also used by board.js. */
  const payload = (values) => (!values ? `<p class="muted">Its data was deleted after 30 days.</p>`
    : `<dl class="hook-data">${Object.entries(values).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("") || "<dd>No data</dd>"}</dl>`);

  async function card(root, created = null) {
    let tokens;
    try { ({ tokens } = await api("/api/integrations")); }
    catch (ex) { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; return; }
    root.innerHTML = `<h2 class="section-title">Integrations</h2>
      <section class="card settings-card">
        <p class="muted">A token lets another app, such as a dashboard, read a summary of sessions, tasks and what is waiting for you.
          It can't open terminals or change anything.</p>
        ${created ? `<div class="note" role="status"><b>Token for ${esc(created.name)}.</b> Copy it now. It won't be shown again.
          <p><code style="overflow-wrap:anywhere">${esc(created.token)}</code></p>
          <button class="btn" type="button" id="int-copy">Copy</button></div>` : ""}
        ${tokens.map((t) => `<div class="settings-row"><div><b>${esc(t.name)}</b>
          <p class="muted">Read-only · created ${esc(fmt.ago(t.created))} · ${t.last_used ? `used ${esc(fmt.ago(t.last_used))}` : "never used"}</p></div>
          <button class="btn danger" type="button" data-revoke="${Number(t.id)}" aria-label="Revoke ${esc(t.name)}">Revoke</button></div>`).join("")}
        <form class="form-stack">
          <label class="field"><span>Name</span><input type="text" name="label" maxlength="60" placeholder="Dashboard" required></label>
          <div class="form-actions"><button class="btn primary" type="submit">Create token</button></div>
          <p class="error" role="alert"></p>
        </form>
      </section>
      <div id="int-hooks-in"></div>
      <div id="int-hooks"></div>`;
    incoming(root.querySelector("#int-hooks-in"));
    hooks(root.querySelector("#int-hooks"));
    const form = root.querySelector("form");
    root.querySelector("#int-copy")?.addEventListener("click", () => copyWithToast(created.token, "Token copied"));
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try { card(root, await api("/api/integrations", { method: "POST", body: { name: form.elements.label.value } })); }
      catch (ex) { form.querySelector(".error").textContent = ex.message; }
    });
    for (const b of root.querySelectorAll("[data-revoke]")) b.addEventListener("click", async () => {
      if (!(await window.sidus.ui.confirm("Revoke this token? The app using it loses access right away.", { title: "Revoke token", confirmLabel: "Revoke", danger: true }))) return;
      try { await api(`/api/integrations/${b.dataset.revoke}`, { method: "DELETE" }); toast("Token revoked"); }
      catch (ex) { toast(ex.message); }
      card(root);
    });
  }

  const STATUS = { inbox: "in the Inbox", backlog: "on the backlog", dismissed: "dismissed", waiting: "waiting to run",
    started: "started", skipped: "skipped" };

  /* One field a line: "count number" or "result choice: ok, failed". */
  const readFields = (text) => text.split("\n").map((l) => l.trim()).filter(Boolean).map((line) => {
    const [head, ...rest] = line.split(":");
    const [name, type = "", ...extra] = head.trim().split(/\s+/);
    if (extra.length) throw new Error(`Write "${line}" as: name type`);
    const options = rest.join(":").split(",").map((o) => o.trim()).filter(Boolean);
    return options.length ? { name, type, options } : { name, type };
  });

  function hookRow(h) {
    const does = h.action === "run" ? `starts ${h.template}, up to ${h.per_day} times a day` : "goes to the Inbox";
    return `<div class="settings-row"><div><b>${esc(h.name)}</b>
      <p class="muted">${h.on ? "On" : "Off"} · ${esc(does)} · fields: ${esc(h.fields.map((f) => `${f.name} (${f.type})`).join(", ") || "none")}</p>
      ${h.off_why ? `<p class="error">Switched off. ${esc(h.off_why)}</p>` : ""}
      <details><summary>${h.deliveries.length ? "Latest deliveries" : "No deliveries yet"}</summary>
        ${h.deliveries.map((x) => `<div><b>Delivery ${Number(x.id)}</b> <span class="muted">${esc(fmt.ago(x.received))} · ${esc(STATUS[x.status] || x.status)}</span>
          ${x.task ? `<a href="#/tasks/${Number(x.task)}">Task #${Number(x.task)}</a>` : ""} ${x.why ? `<span class="muted">${esc(x.why)}</span>` : ""}
          ${payload(x.payload)}</div>`).join("")}</details></div>
      <div class="form-actions">
        ${h.action === "run" ? `<label>Runs a day <input type="number" min="1" max="24" value="${Number(h.per_day)}" data-perday="${Number(h.id)}"></label>` : ""}
        <button class="btn" type="button" data-hook="${Number(h.id)}" data-on="${h.on ? "" : "1"}" aria-label="Turn ${h.on ? "off" : "on"} ${esc(h.name)}">Turn ${h.on ? "off" : "on"}</button>
        <button class="btn danger" type="button" data-hook-revoke="${Number(h.token)}" aria-label="Revoke ${esc(h.name)}">Revoke</button></div></div>`;
  }

  async function incoming(root, created = null) {
    let v;
    try { v = await api("/api/integrations/hooks"); }
    catch (ex) { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; return; }
    root.innerHTML = `<h2 class="section-title">Incoming webhooks</h2>
      <section class="card settings-card">
        <p class="muted">Lets another system leave you a note, or start one read-only scheduled task you picked. It can't approve, merge,
          deploy or change anything. Free text is shown to you only, never to an agent.</p>
        <label class="check"><input type="checkbox" id="hooks-in-on"${v.on ? " checked" : ""}> Accept incoming webhooks</label>
        ${v.planning ? "" : `<p class="muted">The Inbox is on the Board, which needs Planning (Settings &gt; Automation).</p>`}
        ${created ? `<div class="note" role="status"><b>Token for ${esc(created.name)}.</b> Copy it now. It won't be shown again.
          <p><code style="overflow-wrap:anywhere">${esc(created.token)}</code></p>
          <button class="btn" type="button" id="hook-in-copy">Copy</button></div>` : ""}
        ${v.hooks.map(hookRow).join("")}
        <form class="form-stack">
          <label class="field"><span>Name</span><input type="text" name="label" maxlength="60" placeholder="Backup server" required></label>
          <label class="field"><span>When it is called</span><select name="action"><option value="record">Put it in the Inbox</option>
            <option value="run"${v.templates.length ? "" : " disabled"}>Start a scheduled task</option></select></label>
          <div data-run hidden>
            <label class="field"><span>Scheduled task <small>(read-only agent tasks)</small></span><select name="template">${v.templates.map((t) => `<option value="${esc(t.name)}">${esc(t.title)}</option>`).join("")}</select></label>
            <label class="field"><span>Runs a day</span><input type="number" name="per_day" min="1" max="24" value="6"></label>
          </div>
          <label class="field"><span>Fields <small>(up to 10, one a line: ${esc(v.types.join(", "))})</small></span>
            <textarea name="fields" rows="4" placeholder="result choice: ok, failed&#10;size_gb number&#10;message text"></textarea></label>
          <div class="form-actions"><button class="btn primary" type="submit">Create webhook</button></div>
          <p class="error" role="alert"></p>
        </form>
      </section>`;
    const form = root.querySelector("form"), f = form.elements;
    const change = async (path, options, said) => {
      try { await api(path, options); toast(said); } catch (ex) { toast(ex.message, 6000); }
      incoming(root);
    };
    root.querySelector("#hook-in-copy")?.addEventListener("click", () => copyWithToast(created.token, "Token copied"));
    root.querySelector("#hooks-in-on").addEventListener("change", (e) =>
      change("/api/pm/automation", { method: "PUT", body: { hooks_in: e.target.checked } }, "Saved"));
    f.action.addEventListener("change", () => { form.querySelector("[data-run]").hidden = f.action.value !== "run"; });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const run = f.action.value === "run";
      try {
        incoming(root, await api("/api/integrations/hooks", { method: "POST", body: { name: f.label.value, action: f.action.value,
          fields: readFields(f.fields.value), ...(run ? { template: f.template.value, per_day: Number(f.per_day.value) } : {}) } }));
      } catch (ex) { form.querySelector(".error").textContent = ex.message; }
    });
    for (const b of root.querySelectorAll("[data-hook]")) b.addEventListener("click", () =>
      change(`/api/integrations/hooks/${b.dataset.hook}`, { method: "PATCH", body: { on: !!b.dataset.on } }, "Saved"));
    for (const i of root.querySelectorAll("[data-perday]")) i.addEventListener("change", () =>
      change(`/api/integrations/hooks/${i.dataset.perday}`, { method: "PATCH", body: { per_day: Number(i.value) } }, "Saved"));
    for (const b of root.querySelectorAll("[data-hook-revoke]")) b.addEventListener("click", async () => {
      if (await window.sidus.ui.confirm("Revoke this webhook? Its token stops working right away, and runs that haven't started are skipped.", { title: "Revoke webhook", confirmLabel: "Revoke", danger: true }))
        change(`/api/integrations/${b.dataset.hookRevoke}`, { method: "DELETE" }, "Webhook revoked");
    });
  }

  async function hooks(root, h = null) {
    try { h ||= await api("/api/pm/hooks-out"); }
    catch (ex) { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; return; }
    const last = h.last && (h.last.ok ? `Last delivery ${esc(fmt.ago(h.last.at))}.`
      : `The last try, ${esc(fmt.ago(h.last.at))}, failed: ${esc(h.last.why)}.`);
    root.innerHTML = `<h2 class="section-title">Outgoing webhooks</h2>
      <section class="card settings-card">
        <p class="muted">Sends a signed POST to one URL when something happens: ids, statuses and titles only.
          LAN addresses work; this machine doesn't.</p>
        ${h.secret ? `<div class="note" role="status"><b>Signing secret.</b> Copy it now. It won't be shown again.
          <p><code style="overflow-wrap:anywhere">${esc(h.secret)}</code></p>
          <button class="btn" type="button" id="hook-copy">Copy</button></div>` : ""}
        ${h.off_why ? `<p class="error">Switched off. ${esc(h.off_why)}</p>` : ""}
        ${h.on ? `<p class="muted">${last || "Nothing sent yet."} ${Number(h.queued)} waiting.</p>` : ""}
        <form class="form-stack">
          <label class="check"><input type="checkbox" name="on"${h.on ? " checked" : ""}> Send webhooks</label>
          <label class="field"><span>URL</span><input type="url" name="url" maxlength="2000" value="${esc(h.url)}" placeholder="https://n8n.lan/webhook/sidus"></label>
          ${h.all_events.map((e) => `<label class="check"><input type="checkbox" name="events" value="${esc(e)}"${h.events.includes(e) ? " checked" : ""}> ${esc(e)}</label>`).join("")}
          ${h.has_secret ? `<label class="check"><input type="checkbox" name="new_secret"> Make a new signing secret. The old one stops working.</label>` : ""}
          <div class="form-actions"><button class="btn primary" type="submit">Save</button></div>
          <p class="error" role="alert"></p>
        </form>
      </section>`;
    root.querySelector("#hook-copy")?.addEventListener("click", () => copyWithToast(h.secret, "Secret copied"));
    const form = root.querySelector("form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = form.elements;
      const body = { on: f.on.checked, url: f.url.value, new_secret: !!f.new_secret?.checked,
        events: [...form.querySelectorAll("[name=events]:checked")].map((x) => x.value) };
      try { hooks(root, await api("/api/pm/hooks-out", { method: "PUT", body })); toast("Saved"); }
      catch (ex) { form.querySelector(".error").textContent = ex.message; }
    });
  }
  window.sidus.integrationsCard = card;
  window.sidus.hookPayload = payload;
})();
