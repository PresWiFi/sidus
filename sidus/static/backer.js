/* What backs the project manager: a card for the setup wizard and for its Team page. */
(() => {
  const { api, esc, toast, ui } = window.sidus;

  const RISK = "Small and unknown models follow wrong instructions more easily. With the same authority it starts workers, cancels tasks and, where your settings allow it, changes the team, merges and deploys without asking you.";

  /* Whether a platform that only proposes may decide like Claude. A changed platform, model or server starts at no. */
  function authority(d, o) {
    const on = d.same_authority && d.current.adapter === o.id;
    return !o.pm_proposes ? "" : `<label class="check"><input type="checkbox" name="same"${on ? " checked" : ""}> Same authority as on Claude</label>
      <p class="muted">Off, it only proposes: you start every task and merge. ${esc(RISK)} Leave it off until you have seen the model work. Another platform, model or server turns it off again.</p>`;
  }

  function options(d, picked) {
    return d.options.map((o) => `<label class="backer${o.id === picked ? " on" : ""}">
      <input type="radio" name="adapter" value="${esc(o.id)}"${o.id === picked ? " checked" : ""}>
      <span><b>${esc(o.label)}</b>${o.pm_tested ? "" : ` <span class="tm-chip">Not tested with the real service</span>`}<br>
        <span class="muted">${esc(o.note)}</span></span></label>`).join("");
  }

  /* The fields that belong to the picked platform. */
  function details(d, id, servers) {
    const o = d.options.find((x) => x.id === id), cur = d.current.adapter === id ? d.current : { model: "", server: "" };
    if (!o) return "";
    const server = !o.needs_server ? "" : servers.length
      ? `<label class="field"><span>Model server</span><select name="server" required>${servers.map((s) => `<option value="${esc(s.id)}"${s.id === cur.server ? " selected" : ""}>${esc(s.name)} (${esc(s.url)})</option>`).join("")}</select></label>`
      : `<p class="error">Add a model server first, under Connect AI or in Settings.</p>`;
    return `${server}<label class="field"><span>Model${o.needs_model ? "" : " <small>(optional)</small>"}</span>
        <input type="text" name="model" value="${esc(cur.model)}" placeholder="${esc(o.model_hint)}" spellcheck="false" autocapitalize="none"${o.needs_model ? " required" : ""}></label>
      ${o.pm_note ? `<p class="muted">${esc(o.pm_note)}</p>` : ""}
      ${o.needs_box ? `<p>Saving turns on Settings > Automation > Sandbox the project manager.</p>` : ""}
      ${authority(d, o)}`;
  }

  /* opts: team (setup: the starter workers follow), saved(view), button (its label). Resolves to {save}. */
  async function mount(root, opts = {}) {
    let d, servers;
    try {
      [d, servers] = await Promise.all([api("/api/pm/backer"), api("/api/providers/ollama").then((x) => x.servers || []).catch(() => [])]);
    } catch (e) { root.innerHTML = `<p class="error">${esc(e.message)}</p>`; return null; }
    const picked = () => root.querySelector('input[name="adapter"]:checked')?.value || d.current.adapter;

    function draw() {
      root.innerHTML = `<form class="form-stack backer-form"><div class="backers" role="radiogroup" aria-label="Platform">${options(d, d.current.adapter)}</div>
        <div data-details>${details(d, d.current.adapter, servers)}</div>
        ${d.problem && !opts.team ? `<p class="error">Its chat can't start: ${esc(d.problem)}</p>` : ""}
        ${d.warning && !d.problem && !opts.team ? `<p class="error">${esc(d.warning)}</p>` : ""}
        <p class="error" role="alert" data-error></p>
        ${opts.button ? `<div class="form-actions"><button class="btn primary" type="submit">${esc(opts.button)}</button></div>` : ""}</form>`;
      const form = root.querySelector("form");
      form.addEventListener("submit", (e) => { e.preventDefault(); save(); });
      form.addEventListener("change", async (e) => {
        if (e.target.name === "adapter") {
          for (const el of form.querySelectorAll(".backer")) el.classList.toggle("on", el.contains(e.target));
          form.querySelector("[data-details]").innerHTML = details(d, picked(), servers);
        }
        const same = form.querySelector('[name="same"]');
        if (e.target.name === "same" && same.checked
          && !(await ui.confirm(`${RISK} Allow it?`, { title: "Same authority", confirmLabel: "Allow", danger: true }))) same.checked = false;
        if (["model", "server"].includes(e.target.name) && same?.checked) {
          same.checked = false;
          toast("Same authority is off again: it was for the other model");
        }
      });
    }

    async function save() {
      const form = root.querySelector("form"), err = form.querySelector("[data-error]");
      if (!form.reportValidity()) return false;
      err.textContent = "";
      const body = { adapter: picked(), model: form.querySelector('[name="model"]')?.value || "", server: form.querySelector('[name="server"]')?.value || "", team: !!opts.team,
        same_authority: form.querySelector('[name="same"]')?.checked ?? null };
      try { d = await api("/api/pm/backer", { method: "POST", body, timeout: 60000 }); }
      catch (ex) { err.textContent = ex.message; return false; }
      if (d.problem) toast(`Saved, but its chat can't start yet: ${d.problem}`, 10000);
      else if (d.warning) toast(d.warning, 10000);
      else toast("Saved");
      draw();
      opts.saved?.(d);
      return true;
    }
    draw();
    return { save };
  }

  window.sidus.backer = { mount, options, details };
})();
