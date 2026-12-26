/* Owner's searchable memory and decision history. Record text is always assigned with textContent. */
(() => {
  const { api, esc, topbar, setMain, toast } = window.sidus;

  function view() {
    setMain(`${topbar("Memory")}<div class="scroll"><section class="page tm-page" id="memory-page" aria-live="polite"><p class="muted">Loading memory…</p></section></div>`);
    const root = document.getElementById("memory-page");
    let data, rows = [], query = "", source = null, before = null, timelineBefore = null, latest = 0, disposed = false, searchTimer;
    const date = (ts) => ts ? new Date(ts * 1000).toLocaleString() : "";
    const safeText = (value) => { const el = document.createElement("div"); el.className = "memory-text"; el.style.whiteSpace = "pre-wrap"; el.style.overflowWrap = "anywhere"; el.textContent = value || "Text was redacted."; return el; };

    const $ = (id) => document.getElementById(id);
    function button(label, onClick, kind = "ghost") {
      const b = document.createElement("button"); b.className = `btn small ${kind}`; b.textContent = label; b.addEventListener("click", onClick); return b;
    }
    function pager(box, list, at, more, go) {
      const nav = document.createElement("div"); nav.className = "memory-actions";
      if (at !== null) nav.append(button("Newest", () => go(null)));
      if (more) nav.append(button("Older", () => go(list[list.length - 1].id)));
      if (nav.childElementCount) box.append(nav);
    }
    function lines(box, items, text, empty) {
      box.replaceChildren();
      for (const item of items) { const p = document.createElement("p"); p.className = "muted"; p.textContent = text(item); box.append(p); }
      if (!items.length) box.textContent = empty;
    }

    function setting(id, key, label) {
      $(id).checked = data[key];
      $(id).addEventListener("change", async (e) => {
        e.target.disabled = true;
        try { const x = await api("/api/pm/automation", { method: "PUT", body: { [key]: e.target.checked } }); data[key] = x[key]; toast(`${label} ${data[key] ? "on" : "off"}`); }
        catch (ex) { e.target.checked = !e.target.checked; toast(ex.message, 6000); }
        finally { e.target.disabled = false; }
      });
    }

    // Built once, so that refreshing never replaces the search box or moves its cursor.
    function build() {
      root.innerHTML = `<div class="page-head"><h1>Memory</h1><p class="muted">Search indexed sources, review decisions, and manage what Sidus remembers.</p></div>
        <section class="ag-card"><h2>Memory setting</h2><label class="check"><input id="memory-enabled" type="checkbox"> Index team memory</label><p class="muted">When on, Sidus indexes decision history and approved memory sources for search.</p>
          <label class="check"><input id="memory-read" type="checkbox"> Let agents read memory</label><p class="muted">Gives agents the tools memory_search and memory_get. A worker sees only records of its task's folder and the general notes, the project manager's chat sees all. Reads are in the access log below. You can deny it per agent on the Team page. Turning it off applies at once; agents that are already running may not notice that it was turned on.</p>
          <label class="check"><input id="memory-write" type="checkbox"> Let agents write memory</label><p class="muted">Gives agents the tool memory_add: at most 5 records per task (5 a day in the project manager's chat), 2,000 characters each, for the task's folder. They are unconfirmed claims, also when one says you decided something. Reviews and tasks that answer a teammate can't write. You can deny it per agent on the Team page.</p></section>
        <section class="ag-card"><h2>Search and sources</h2><label for="memory-query">Search records</label><input id="memory-query" type="search" placeholder="Words to find" autocomplete="off"><label for="memory-source">Source</label><select id="memory-source"></select><div class="memory-results" id="memory-results"></div></section>
        <section class="ag-card"><h2>Decision timeline</h2><div class="memory-results" id="memory-timeline"></div></section>
        <section class="ag-card"><h2>Status changes</h2><p class="muted">Record status changes, including who made them and when.</p><div id="memory-log"></div></section>
        <section class="ag-card"><h2>Access log</h2><p class="muted">Who searched memory, and for what.</p><div id="memory-reads"></div></section>`;
      $("memory-query").addEventListener("input", (e) => {
        query = e.target.value;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(load, 180);
      });
      // Option values are "=" plus the source id, so that "" can mean all sources and "=" the unspecified one.
      $("memory-source").addEventListener("change", (e) => { source = e.target.value ? e.target.value.slice(1) : null; before = null; load(); });
      setting("memory-enabled", "memory", "Memory indexing");
      setting("memory-read", "memory_read", "Memory for agents");
      setting("memory-write", "memory_write", "Memory writing for agents");
    }

    function draw() {
      $("memory-source").innerHTML = `<option value="">All sources</option>${data.sources.map((s) => `<option value="=${esc(s.source_id)}" ${source === s.source_id ? "selected" : ""}>${esc(s.source_id || "Unspecified")} · ${esc(s.channel)} (${s.records})</option>`).join("")}`;

      const resultBox = $("memory-results");
      resultBox.replaceChildren();
      if (!rows.length) resultBox.textContent = "No matching records.";
      for (const r of rows) resultBox.append(card(r));
      if (!query.trim()) pager(resultBox, rows, before, data.more, (id) => { before = id; load(); });
      else if (rows.length === 200) resultBox.append("Showing the best 200 matches. Add words to narrow the search.");

      const timelineBox = $("memory-timeline");
      timelineBox.replaceChildren();
      for (const r of data.timeline) timelineBox.append(card(r, true));
      if (!data.timeline.length) timelineBox.textContent = "No decisions recorded yet.";
      pager(timelineBox, data.timeline, timelineBefore, data.timeline_more, (id) => { timelineBefore = id; load(); });

      lines($("memory-log"), data.state_log, (x) => `${date(x.at)} · ${x.who} · ${x.state} · record ${x.record}${x.why ? ` · ${x.why}` : ""}`, "No status changes yet.");
      lines($("memory-reads"), data.access_log, (x) => `${date(x.at)} · ${x.who} · ${x.query}`, "No searches logged yet.");
    }

    function card(r, compact = false) {
      const box = document.createElement("article"); box.className = "ag-card memory-record";
      const title = document.createElement("h3"); title.textContent = `${r.author} · ${r.day} · ${r.state || "unconfirmed"}`; box.append(title);
      const meta = document.createElement("p"); meta.className = "muted"; meta.textContent = `${r.channel} · ${r.source_id || "Unspecified source"}`; box.append(meta);
      box.append(safeText(r.text));
      if (r.state_why) { const why = document.createElement("p"); why.className = "muted"; why.textContent = `Reason: ${r.state_why}`; box.append(why); }
      const actions = document.createElement("div"); actions.className = "memory-actions";
      if (r.item) actions.append(button("Linked items", () => showGraph(r.item)));
      if (!compact) {
        // A redacted record only offers redacting again, which finishes an erasure that failed part way.
        const offered = r.state === "redacted" ? [["redacted", "Retry erase"]]
          : [["confirmed", "Confirm"], ["withdrawn", "Withdraw"], ["redacted", "Redact"]].filter(([state]) => state !== r.state);
        for (const [state, label] of offered) {
          const b = button(label, async () => {
            const why = state === "redacted" ? window.prompt("Reason for redacting this record?", "") : "";
            if (state === "redacted" && why === null) return;
            if (state === "redacted" && !(await window.sidus.ui.confirm("Permanently erase this record's text and search copies?", { title: "Redact record", confirmLabel: "Erase", danger: true }))) return;
            b.disabled = true;
            let message = `Record ${state}`, failed = false;
            try { await api(`/api/pm/memory/${r.id}/state`, { method: "PATCH", body: { state, why } }); }
            catch (ex) { message = ex.message; failed = true; }
            toast(message, failed ? 6000 : undefined);
            if (disposed) return;
            // The record may have changed even on failure: drop what is shown before fetching it again.
            $("memory-results").replaceChildren(); $("memory-timeline").replaceChildren();
            await load();
          }, state === "redacted" ? "danger" : "ghost"); actions.append(b);
        }
      }
      box.append(actions); return box;
    }

    async function showGraph(item) {
      try {
        const graph = await api(`/api/pm/memory/graph/${item}`);
        if (disposed) return;
        const dialog = document.createElement("dialog"); dialog.className = "dialog memory-graph";
        const body = document.createElement("div"); body.className = "ag-card";
        const h = document.createElement("h2"); h.textContent = "Linked memory items"; body.append(h);
        if (!graph.nodes.length) body.append(document.createTextNode("No linked items."));
        for (const node of graph.nodes) { body.append(safeText(`${node.author} · ${node.source_id} · ${node.state}\n${node.text}`)); }
        const close = document.createElement("button"); close.className = "btn"; close.textContent = "Close"; close.addEventListener("click", () => dialog.close()); body.append(close);
        dialog.append(body); document.body.append(dialog); dialog.addEventListener("close", () => dialog.remove(), { once: true }); dialog.showModal();
      } catch (ex) { toast(ex.message, 6000); }
    }

    // Every fetch goes through here; only the newest one's answer is shown.
    async function load() {
      clearTimeout(searchTimer);
      const mine = ++latest;
      const filter = source === null ? {} : { source };
      const q = query.trim();
      try {
        const [page, found] = await Promise.all([
          api(`/api/pm/memory?${new URLSearchParams({ ...filter, ...(before && { before }), ...(timelineBefore && { timeline_before: timelineBefore }) })}`),
          q ? api(`/api/pm/memory/search?${new URLSearchParams({ ...filter, q, limit: 200 })}`) : null,
        ]);
        if (disposed || mine !== latest) return;
        const first = !data;
        data = page; rows = found ? found.records : page.records;
        if (first) build();
        draw();
      } catch (ex) {
        if (disposed || mine !== latest) return;
        if (data) toast(ex.message, 6000); else root.textContent = ex.message;
      }
    }
    load();
    return { dispose() { disposed = true; clearTimeout(searchTimer); document.querySelectorAll("dialog.memory-graph").forEach((d) => d.close()); } };
  }
  window.sidus.registerRoute(/^#\/memory\/?$/, () => view());
})();
