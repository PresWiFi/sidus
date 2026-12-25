/* The Automation card in Settings, and #/rollback (the "Roll back" link in messages). Owner only: /api/pm/policy
   takes the web sign-in and nothing else. */
(() => {
  const { api, esc, toast, topbar, setMain } = window.sidus;

  const last = (p) => (p.last_deploy?.state ? `Last ${p.last_deploy.action || "deploy"}: ${p.last_deploy.state.replace("_", " ")}${
    p.last_deploy.version ? ` (${p.last_deploy.version})` : ""}${p.last_deploy.detail ? `. ${p.last_deploy.detail}` : ""}` : "");
  const check = (name, on, title, text) => `<label class="settings-row"><div><b>${title}</b><p class="muted">${text}</p></div>
    <input type="checkbox" name="${name}"${on ? " checked" : ""}></label>`;

  const LIMITS = { ask_depth: "Longest chain of questions", ask_open: "Open threads per member", ask_daily: "Questions per member per day",
    ask_tokens: "Token cap for an answer", ask_minutes: "Minutes to write an answer", ask_wait: "Minutes an asker waits" };

  async function talkCard(root) {
    const s = await api("/api/pm/automation");
    const el = document.createElement("section");
    el.className = "card settings-card";
    el.innerHTML = `<form class="form-stack" id="talk-limits"><h3>Team conversations</h3>
      ${Object.entries(LIMITS).map(([k, label]) => `<label class="field"><span>${label}</span><input type="number" name="${k}" required value="${Number(s[k])}"></label>`).join("")}
      <div class="form-actions"><button class="btn primary" type="submit">Save limits</button></div><p class="error" role="alert"></p></form>`;
    const plan = document.createElement("section");
    plan.className = "card settings-card";
    plan.innerHTML = check("planning", s.planning, "Planning", "Goals, milestones, priority and due dates, the Board page, and due and overdue notices.");
    plan.innerHTML += check("templates", s.templates, "Business templates", "The Team > Templates page: add ready-made goals, milestones and turned-off workers, and undo it. Applying one needs Planning.");
    plan.addEventListener("change", async (e) => {
      const box = e.target;
      try {
        await api("/api/pm/automation", { method: "PUT", body: { [box.name]: box.checked } });
        if (box.name === "planning" && window.sidus.state.pm) window.sidus.state.pm.planning = box.checked;
        window.sidus.renderSideNav();
        toast("Saved");
      } catch (ex) { box.checked = !box.checked; toast(ex.message, 6000); }
    });
    root.append(plan, el);
    const form = el.querySelector("form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = Object.fromEntries(Object.keys(LIMITS).map((k) => [k, Number(form.elements[k].value)]));
      try { await api("/api/pm/automation", { method: "PUT", body }); form.querySelector(".error").textContent = ""; toast("Saved"); }
      catch (ex) { form.querySelector(".error").textContent = ex.message; }
    });
  }

  async function card(root) {
    let p;
    try { p = await api("/api/pm/policy"); } catch (ex) { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; return; }
    root.innerHTML = `<h2 class="section-title">Automation</h2>
      <section class="card settings-card"><form class="form-stack">
        ${check("auto_merge", p.auto_merge, "Auto-merge", "Merge a proposed task when another worker's review approves it and the repository's test command passes on the merged result. Changes to Sidus itself need your merge, unless the next setting is on.")}
        ${check("merge_sidus", p.merge_sidus, "Auto-merge Sidus's own code", "Works with Auto-merge, and only while the project manager's running chat is sandboxed. Replaces the fixed list of protected files: a reviewer on a plan or paid model must approve the exact commit, that reviewer and the project manager must both say it can't do damage, and the guard tests must pass. Your own protected files still wait for you.")}
        ${check("auto_deploy", p.auto_deploy, "Auto-deploy", "After a merge into Sidus's live branch: back up, copy, restart, check, and restore the backup if the check fails.")}
        <label class="field"><span>Test commands <small>(one repository per line, as /path/to/repo = command. Sidus runs it in the worker sandbox on each finished code task, and on the merge result before auto-merging)</small></span>
          <textarea name="test_cmds" rows="3" spellcheck="false">${esc(Object.entries(p.test_cmds).map(([repo, cmd]) => `${repo} = ${cmd}`).join("\n"))}</textarea></label>
        <label class="field"><span>Test command for other repositories <small>(empty: not checked, and not auto-merged)</small></span><input type="text" name="test_cmd" value="${esc(p.test_cmd)}" spellcheck="false"></label>
        <label class="field"><span>Deploy after</span><select name="deploy_after">
          <option value="clicked"${p.deploy_after === "clicked" ? " selected" : ""}>a merge you clicked</option>
          <option value="any"${p.deploy_after === "any" ? " selected" : ""}>any merge</option></select></label>
        <p class="error" data-any${p.deploy_after === "any" ? "" : " hidden"}>Warning: Sidus code from automatic merges is deployed without you seeing it.</p>
        ${check("deploy_direct", p.deploy_direct, "Deploy without a click", "The project manager's request_deploy starts the deploy itself, from the checkout and live branch below, with the usual backup, health check and rollback. Turns itself off after a rollback. Without its sandbox, the project manager can also change that checkout.")}
        ${check("release_agent", p.release_agent, "Release agent", "Adds a worker to the team that plans releases: merge order, changelog, deploy notes. It can test and propose merges and ask for a deploy. It can't merge, approve or deploy, and its deploy requests always wait for your click. Needs the worker sandbox.")}
        ${check("pm_approves", p.pm_approves, "Project manager may approve for you", "Briefs say the project manager may approve a homelab proposal, marked as its own. It still asks you when a change can't be undone, could lose data or lock you out, spends money, publishes in your name or changes who can get in. Changes wording only. Applies to tasks and project manager chats that start from now on.")}
        ${check("pm_hires", p.pm_hires, "Project manager decides hires", "It approves or declines hire requests without you, and can turn off a worker it hired or an idle one. Operators, managers, homelab access and folders with Sidus's data or secrets still need you. Its briefs change in chats that start from now on.")}
        ${check("pm_team", p.pm_team, "Project manager changes its team", "It can add workers within the two limits below, turn workers off and on again, change their role and role note, and move tasks that haven't started, at most 10 changes a day. It can undo its own changes, and each one is logged with its reason; see Team > Changes. Workers it adds start tasks without asking you. Reviewers, testers, operators, the full homelab worker, the release agent, access, models, limits and approvals stay yours. Needs the worker sandbox. Its briefs change in chats that start from now on.")}
        <div class="form-stack"><label class="field"><span>Monthly tokens for workers it adds <small>(together, hires it approves included)</small></span><input type="number" name="team_month_tokens" min="1000" max="100000000" step="1" required value="${Number(p.team_month_tokens)}"></label>
          <label class="field"><span>Most workers it may add <small>(hires it approves included; one that is off counts until you remove it)</small></span><input type="number" name="team_max_added" min="0" max="20" step="1" required value="${Number(p.team_max_added)}"></label></div>
        ${check("manager_sandbox", p.manager_sandbox, "Sandbox the project manager", "Its chat can read your projects but only write its context, memory and handoff notes. It restarts when idle. If the sandbox can't start, the chat doesn't either.")}
        ${check("task_limits", p.task_limits, "Limit worker resources", "Put each worker task and Automation test run in a cgroup v2 scope. If systemd cannot apply the limits, tasks start without them and Sidus logs the reason once.")}
        ${check("network_limits", p.network_limits, "Limit the network", "Workers, test runs and the sandboxed project manager reach public internet addresses only, through a proxy that logs host names. Your local network and this machine are blocked, except Sidus, a worker's own model server, and the command center in homelab tasks. Applies to tasks that start from now on. If it can't be set up, tasks don't start.")}
        <div class="form-stack"><label class="field"><span>Memory per task (MiB)</span><input type="number" name="task_memory_mb" min="256" max="131072" step="1" value="${Number(p.task_memory_mb)}"></label>
          <label class="field"><span>CPU per task (%)</span><input type="number" name="task_cpu_percent" min="10" max="6400" step="1" value="${Number(p.task_cpu_percent)}"></label></div>
        ${p.manager_sandbox_off ? `<p class="error">SIDUS_MANAGER_SANDBOX=off in sidus.env overrides this: its chat runs without the sandbox.</p>` : ""}
        ${check("deploy_busy", p.deploy_busy, "Deploy even if busy", "Otherwise a deploy waits until no worker is running a task.")}
        <label class="field"><span>Sidus checkout to deploy from</span><input type="text" name="deploy_repo" value="${esc(p.deploy_repo)}" spellcheck="false"></label>
        <label class="field"><span>Live branch</span><input type="text" name="deploy_branch" value="${esc(p.deploy_branch)}" spellcheck="false"></label>
        <label class="field"><span>More protected files in Sidus <small>(one pattern per line, added to: ${esc(p.default_protected.join(" "))})</small></span>
          <textarea name="protected" rows="4" spellcheck="false">${esc(p.protected.join("\n"))}</textarea></label>
        <div class="form-actions"><button class="btn primary" type="submit">Save</button>
          ${p.backup ? `<a class="btn" href="#/rollback">Roll back…</a>` : ""}</div>
        <p class="hint">${esc(last(p))}</p>
        <p class="error" role="alert"></p>
      </form></section>`;
    const form = root.querySelector("form");
    form.elements.deploy_after.addEventListener("change", (e) => {
      form.querySelector("[data-any]").hidden = e.target.value !== "any";
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = form.elements, err = form.querySelector(".error");
      err.textContent = "";
      const test_cmds = {};
      for (const line of f.test_cmds.value.split("\n").filter((l) => l.trim())) {
        const at = line.indexOf("=");
        if (at < 1 || !line.slice(at + 1).trim()) { err.textContent = `Write it as /path/to/repo = command: ${line}`; return; }
        test_cmds[line.slice(0, at).trim()] = line.slice(at + 1).trim();
      }
      try {
        await api("/api/pm/policy", { method: "PUT", body: {
          auto_merge: f.auto_merge.checked, merge_sidus: f.merge_sidus.checked, auto_deploy: f.auto_deploy.checked, deploy_busy: f.deploy_busy.checked,
          deploy_after: f.deploy_after.value, deploy_direct: f.deploy_direct.checked, pm_approves: f.pm_approves.checked, pm_hires: f.pm_hires.checked,
          pm_team: f.pm_team.checked, team_month_tokens: Number(f.team_month_tokens.value), team_max_added: Number(f.team_max_added.value), release_agent: f.release_agent.checked, manager_sandbox: f.manager_sandbox.checked,
          task_limits: f.task_limits.checked, task_memory_mb: Number(f.task_memory_mb.value), task_cpu_percent: Number(f.task_cpu_percent.value), network_limits: f.network_limits.checked, test_cmd: f.test_cmd.value, test_cmds,
          deploy_repo: f.deploy_repo.value, deploy_branch: f.deploy_branch.value, protected: f.protected.value.split("\n") } });
        toast("Saved.");
        card(root);
      } catch (ex) { err.textContent = ex.message; }
    });
    talkCard(root).catch((ex) => toast(ex.message, 6000));
  }
  window.sidus.policyCard = card;

  function rollbackView() {
    setMain(`${topbar("Roll back")}<div class="scroll"><div class="page settings" id="rb"><p class="muted">Loading…</p></div></div>`);
    const root = document.getElementById("rb");
    api("/api/pm/policy").then((p) => {
      root.innerHTML = `<section class="card settings-card"><h2>Roll back Sidus</h2>
        ${p.backup ? `<p>Restore version <b>${esc(p.backup.version)}</b>, the backup made before the last deploy${p.backup.task ? ` (after task #${esc(p.backup.task)})` : ""}, and restart. Merges stay in git.</p>
          <div class="form-actions"><button class="btn primary" type="button">Roll back</button></div>` : `<p>There is no backup to roll back to.</p>`}
        <p class="hint">${esc(last(p))}</p><p class="error" role="alert"></p></section>`;
      const b = root.querySelector("button");
      b?.addEventListener("click", async () => {
        b.disabled = true;
        try {
          await api("/api/pm/rollback", { method: "POST" });
          toast("Rolling back. Sidus restarts in a moment.", 6000);
        } catch (ex) { root.querySelector(".error").textContent = ex.message; b.disabled = false; }
      });
    }).catch((ex) => { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; });
    return { dispose() {} };
  }
  window.sidus.registerRoute(/^#\/rollback\/?$/, rollbackView);
})();
