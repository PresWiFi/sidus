/* Sidus front end. Plain JS, no build step. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const state = {
  me: null,
  sessions: [],
  restorable: 0,
  projects: [],
  overview: null,
  phoneNotes: [],
  attention: null,      // what waits on the owner; null until loaded
  attentionError: "",
  q: "",
  project: "",
  showArchived: false,
  view: null,          // current main view controller (has .dispose())
  sessionTab: {},      // remembered tab per session
};

/* ---------------- api ---------------- */

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: { "X-Sidus": "1" }, credentials: "same-origin" };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  // A phone that slept or changed networks can leave a request hanging for good, and the chat waits on it.
  if (opts.timeout) init.signal = AbortSignal.timeout(opts.timeout);
  const res = await fetch(path, init);
  if (res.status === 401 && !["/api/login", "/api/setup", "/api/account/password", "/api/account/username"].includes(path)) {
    showLogin();
    throw new Error("Sign in required");
  }
  const data = res.headers.get("content-type")?.includes("json") ? await res.json() : null;
  if (!res.ok) throw new Error(data?.detail || `HTTP ${res.status}`);
  return data;
}

const ui = window.sidusUI;
function toast(msg, ms = 2600, action = null) { ui.toast(msg, ms, action); }

async function refreshUsage() {
  await api("/api/usage/refresh", { method: "POST" }).catch(() => {});
  toast("Checking usage…");
}

/* Copies text to the clipboard. The Clipboard API only exists on HTTPS and localhost, so on a plain
   http:// LAN address this falls back to the older copy command, which needs a recent click or key press.
   Returns true if it worked. */
async function copyText(text) {
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* try the fallback */ }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0";
  const active = document.activeElement;
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  active?.focus?.({ preventScroll: true });
  return ok;
}

/* Copy with feedback. If the browser refuses (no recent click), offer a button, which counts as one. */
async function copyWithToast(text, what = "Copied") {
  if (await copyText(text)) { toast(what); return true; }
  toast("Couldn't copy automatically.", 8000, { label: "Copy", run: () => copyWithToast(text, what) });
  return false;
}

/* Uploads one file as the raw request body (XHR for progress). Resolves to {path, name, size}. */
function uploadFile(file, dir, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/files/upload?dir=${encodeURIComponent(dir)}&name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("X-Sidus", "1");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress?.(e.loaded / e.total);
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status === 401) showLogin();
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error(data?.detail || `Upload failed (HTTP ${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error("Upload failed (network error)"));
    xhr.send(file);
  });
}

/* Uploads several files one after another, with progress in a toast. Returns the uploaded results. */
async function uploadAll(files, dir) {
  const list = [...files];
  const done = [];
  for (const [i, f] of list.entries()) {
    const label = list.length > 1 ? `(${i + 1}/${list.length}) ` : "";
    toast(`Uploading ${label}${f.name}…`, 600000);
    try {
      done.push(await uploadFile(f, dir, (p) => toast(`Uploading ${label}${f.name}… ${Math.round(p * 100)}%`, 600000)));
    } catch (e) {
      toast(`${f.name}: ${e.message}`, 6000);
      return done;
    }
  }
  toast(done.length === 1 ? `Uploaded ${done[0].name}` : `Uploaded ${done.length} files`);
  return done;
}

/* A path as Claude Code's @-mention, relative to the session folder when possible. */
function mention(path, base) {
  let rel = path;
  if (base && path.startsWith(base.replace(/\/$/, "") + "/")) rel = path.slice(base.replace(/\/$/, "").length + 1);
  return /\s/.test(rel) ? `@"${rel}"` : `@${rel}`;
}

/* ---------------- formatting ---------------- */

const fmt = {
  tokens(n) {
    n = n || 0;
    if (n >= 1e9) return (n / 1e9).toFixed(1) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "k";
    return String(Math.round(n));
  },
  pct(n) { return n == null ? "–" : Math.round(n) + "%"; },
  ago(ts) {
    if (!ts) return "";
    const s = Date.now() / 1000 - ts;
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    if (s < 86400 * 7) return Math.floor(s / 86400) + "d ago";
    return new Date(ts * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  },
  until(iso) {
    if (!iso) return "";
    let s = (new Date(iso) - Date.now()) / 1000;
    if (s <= 0) return "now";
    const d = Math.floor(s / 86400); s -= d * 86400;
    const h = Math.floor(s / 3600); s -= h * 3600;
    const m = Math.floor(s / 60);
    if (d) return `${d}d ${h}h`;
    if (h) return `${h}h ${m}m`;
    return `${m}m`;
  },
  when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    const sameDay = d.toDateString() === new Date().toDateString();
    return sameDay ? d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })
      : d.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" });
  },
  money(n) { return n == null ? "" : "$" + n.toFixed(n >= 100 ? 0 : 2); },
  size(n) {
    if (n == null) return "";
    if (n < 1024) return n + " B";
    const u = ["KB", "MB", "GB", "TB"]; let i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return n.toFixed(n >= 10 ? 0 : 1) + " " + u[i];
  },
};

function level(p) {
  if (p >= 90) return { cls: "critical", label: "Near limit", icon: "●" };
  if (p >= 75) return { cls: "warning", label: "High", icon: "▲" };
  return { cls: "", label: "", icon: "" };
}

/* ---------------- auth ---------------- */

async function showLogin() {
  $("#app").hidden = true;
  $("#login").hidden = false;
  stopPolling();
  let st = { setup: false, username_hint: null };
  try { st = await (await fetch("/api/auth/state", { credentials: "same-origin" })).json(); } catch {}
  $("#setup-form").hidden = !st.setup;
  $("#login-form").hidden = st.setup;
  if (st.setup) {
    setTimeout(() => $("#setup-code").focus(), 50);
    return;
  }
  const sso = $("#oidc-login");
  sso.hidden = !st.oidc;
  if (st.oidc) sso.textContent = `Sign in with ${st.oidc.label}`;
  const pw = st.password !== false;
  $("#pw-fields").hidden = !pw;
  $("#login-or").hidden = !(st.oidc && pw);
  $("#login-submit").classList.toggle("primary", !st.oidc);
  for (const el of $("#pw-fields").querySelectorAll("input")) el.required = pw;
  const flash = takeQuery("oidc_error");
  if (flash) $("#login-error").textContent = flash;
  if (!pw) { setTimeout(() => sso.focus(), 50); return; }
  const user = $("#login-username");
  if (!user.value && st.username_hint) user.value = st.username_hint;
  setTimeout(() => (user.value ? $("#login-password") : user).focus(), 50);
}

/* Reads ?name=value left by a redirect (OIDC sign-in) and removes it from the address bar. */
function takeQuery(name) {
  const q = new URLSearchParams(location.search);
  const v = q.get(name);
  if (v === null) return null;
  q.delete(name);
  history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
  return v;
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("/api/login", { method: "POST", body: { username: $("#login-username").value, password: $("#login-password").value } });
    $("#login-password").value = "";
    boot();
  } catch (err) {
    $("#login-error").textContent = err.message;
    if (/set up/.test(err.message)) showLogin();
  }
});

$("#setup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const err = $("#setup-error");
  err.textContent = "";
  if ($("#setup-password").value !== $("#setup-confirm").value) {
    err.textContent = "The passwords don't match.";
    return;
  }
  try {
    await api("/api/setup", { method: "POST", body: { code: $("#setup-code").value, username: $("#setup-username").value,
      password: $("#setup-password").value } });
    for (const id of ["#setup-code", "#setup-password", "#setup-confirm"]) $(id).value = "";
    boot();
  } catch (ex) {
    err.textContent = ex.message;
    if (/already set up/.test(ex.message)) showLogin();
  }
});

/* ---------------- polling ---------------- */

const timers = {};
function startPolling() {
  stopPolling();
  const loopFn = (name, fn, ms) => {
    const tick = async () => {
      if (!document.hidden) { try { await fn(); } catch (e) { /* shown elsewhere */ } }
      timers[name] = setTimeout(tick, ms);
    };
    tick();
  };
  loopFn("sessions", loadSessions, 4000);
  loopFn("overview", loadOverview, 15000);
}
function stopPolling() { for (const k in timers) clearTimeout(timers[k]); }
document.addEventListener("visibilitychange", () => { if (!document.hidden && state.me) { loadSessions(); loadOverview(); } });

async function loadSessions() {
  const data = await api("/api/sessions" + (state.q ? "?q=" + encodeURIComponent(state.q) : ""));
  state.sessions = data.sessions;
  state.restorable = data.restorable;
  state.projects = data.projects || [];
  renderSidebar();
  state.view?.onSessions?.();
}

async function loadOverview() {
  state.overview = await api("/api/overview");
  api("/api/notify?limit=200").then((d) => {
    state.phoneNotes = d.notes || [];
    renderSideNav();
    state.view?.onAttention?.();
  }).catch(() => {});
  loadAttention();
  renderSideFoot();
  renderSideNav();
  state.view?.onOverview?.();
}

const phoneNeeds = () => window.sidusNavigation.phoneOnly(state.phoneNotes, state.attention).length;

function loadAttention() {
  return api("/api/integrations/attention").then((d) => { state.attention = d.items; state.attentionError = ""; })
    .catch((e) => { state.attentionError = e.message; })
    .finally(() => { renderSideNav(); state.view?.onAttention?.(); });
}

/* ---------------- sidebar ---------------- */

function liveStatus(s) {
  const t = s.tmux;
  if (!t) return null;
  if (t.claude) return ["busy", "waiting"].includes(t.claude.status) ? t.claude.status : "idle";
  return "shell";
}
const STATUS_TEXT = { busy: "Working", waiting: "Needs you", idle: "Ready", shell: "Shell" };
/* Codex limit windows come in minutes: 300 = 5 hours, 10080 = a week, 43200 = 30 days. */
const windowShort = (m) => ({ 300: "5h", 10080: "7d", 43200: "30d" }[m] || (m ? (m % 1440 ? `${Math.round(m / 60)}h` : `${m / 1440}d`) : ""));
const windowLong = (m) => ({ 300: "5-hour limit", 10080: "Weekly limit", 43200: "30-day limit" }[m] || (m ? `${windowShort(m)} limit` : "Limit"));
const isoFromUnix = (t) => (t ? new Date(t * 1000).toISOString() : null);
const agentName = (s) => ({ codex: "Codex", opencode: "OpenCode", gemini: "Gemini" }[s.agent] || "Claude");
/* Short tag for the sidebar: which agent, and whether it runs on a local model (Ollama or llama.cpp). */
function agentTag(s) {
  const parts = [];
  if (s.task) parts.push("Scheduled");
  if (s.agent === "codex") parts.push("Codex");
  if (s.agent === "opencode") parts.push("OpenCode");
  if (s.agent === "gemini") parts.push("Gemini");
  if (s.ollama) parts.push(s.local_kind || "Ollama");
  return parts.join(" + ");
}

function sessionHref(s) {
  return s.id ? `#/s/${s.id}` : `#/t/${s.tmux?.name}`;
}

const projectOptions = (selected) => `<option value="">No project</option>` + state.projects.map((p) =>
  `<option value="${p.id}"${p.id === selected ? " selected" : ""}>${esc(p.name)}</option>`).join("");

async function moveChat(sid, projectId) {
  try {
    await api(`/api/sessions/${sid}/project`, { method: "PATCH", body: { project_id: projectId || null } });
    await loadSessions();
  } catch (e) { toast(e.message); }
}

function renderSidebar() {
  const list = $("#session-list");
  const route = location.hash;
  const projects = [...new Set(state.sessions.map((s) => s.project).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  const sel = $("#project-filter");
  // With Sidus projects around, this cwd-name filter is called folders.
  const all = state.projects.length ? "All folders" : "All projects";
  const want = [all, ...projects].join("\n");
  if (sel.dataset.opts !== want) {
    sel.innerHTML = `<option value="">${all}</option>` + projects.map((p) => `<option>${esc(p)}</option>`).join("");
    sel.value = projects.includes(state.project) ? state.project : "";
    sel.dataset.opts = want;
  }

  const items = state.sessions.filter((s) =>
    (!state.project || s.project === state.project) && (state.showArchived ? s.meta?.archived : !s.meta?.archived || s.tmux));

  const now = new Date();
  const startOfDay = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
  const groups = [["Today", startOfDay], ["Yesterday", startOfDay - 86400], ["Previous 7 days", startOfDay - 7 * 86400],
    ["Previous 30 days", startOfDay - 30 * 86400], ["Older", -Infinity]];

  const row = (s) => {
    const st = liveStatus(s);
    const href = sessionHref(s);
    const sub = [s.project, agentTag(s), st ? STATUS_TEXT[st] : fmt.ago(s.updated)].filter(Boolean).join(" · ");
    const dotCls = st || (s.meta?.pinned ? "pin" : "");
    const to = s.id && !s.project_id && state.projects.find((p) => p.id === s.suggest_project);
    const chip = to ? `<button type="button" class="chip s-suggest" data-suggest="${esc(s.id)}" data-project="${to.id}">Add to ${esc(to.name)}</button>` : "";
    return `<a class="s-item${route === href ? " active" : ""}" href="${esc(href)}" title="${esc(s.title)}">
      <span class="dot ${dotCls}" aria-hidden="true"></span><span class="s-title">${esc(s.title)}</span>
      <span class="s-sub">${esc(sub)}</span></a>${chip}`;
  };

  const folders = window.sidus.projects?.sidebar(items, row) || { html: "", loose: items };
  const running = folders.loose.filter((s) => s.tmux);
  const pinned = folders.loose.filter((s) => !s.tmux && s.meta?.pinned);
  const buckets = groups.map(() => []);
  for (const s of folders.loose) {
    if (!s.tmux && !s.meta?.pinned) buckets[groups.findIndex(([, t]) => (s.updated || 0) >= t)].push(s);
  }

  let html = folders.html;
  if (running.length) html += `<div class="group-label">Running <span>${running.length}</span></div>` + running.map(row).join("");
  if (state.restorable && !items.some((s) => s.tmux) && !state.q) {
    html += `<div class="group-label">Last run</div><button class="btn small wide" data-act="restore">Restore ${state.restorable} session${state.restorable > 1 ? "s" : ""}</button>`;
  }
  if (pinned.length) html += `<div class="group-label">Pinned</div>` + pinned.map(row).join("");
  buckets.forEach((b, i) => { if (b.length) html += `<div class="group-label">${groups[i][0]}</div>` + b.map(row).join(""); });
  if (!items.length) html = folders.html + ui.emptyState({ title: state.q ? "No chats match." : state.showArchived ? "No archived chats." : "No chats yet." });
  list.innerHTML = html;
}

function renderSideFoot() {
  const o = state.overview;
  if (!o) return;
  const u = o.usage?.limits || [];
  const pick = ["five_hour", "seven_day"].map((k) => u.find((l) => l.key === k)).filter(Boolean);
  const gpt = o.codex_usage?.windows || [];
  const linked = o.linked || { claude: !!pick.length, chatgpt: !!gpt.length };
  const meter = (label, p, title) => {
    const lv = level(p ?? 0);
    return `<div class="mini-meter" title="${esc(title || "")}"><span>${esc(label)}</span>
      <div class="bar"><i class="${lv.cls}" style="width:${Math.min(100, p || 0)}%"></i></div><span class="val">${fmt.pct(p)}</span></div>`;
  };
  // One section per signed-in plan: a heading, its meters, or why they're missing (reason on hover).
  const section = (name, meters, err) => `<div class="usage-sec"><div class="usage-h">${esc(name)}</div>
    ${meters.length ? meters.join("") : `<div class="dim" title="${esc(err || "")}">${err ? "Usage unavailable" : "Checking…"}</div>`}</div>`;
  const theme = document.documentElement.dataset.theme || "auto";
  $("#side-foot").innerHTML = `
    ${linked.claude ? section("Claude", pick.map((l) => meter(l.key === "five_hour" ? "5h" : "7d", l.utilization,
        `Claude ${l.label}: resets in ${fmt.until(l.resets_at)}`)), o.error) : ""}
    ${linked.chatgpt ? section("ChatGPT", gpt.map((w) => meter(windowShort(w.window_minutes), w.used_percent,
        `ChatGPT ${windowLong(w.window_minutes).toLowerCase()}: resets in ${fmt.until(isoFromUnix(w.resets_at))}`)),
        o.codex_usage_error) : ""}
    <div class="foot-row"><span title="Host">${esc(state.me?.hostname || "")}</span>
      <span>${ui.iconButton({ icon: theme === "dark" ? "moon" : theme === "light" ? "sun" : "theme", ariaLabel: "Change theme", title: `Theme: ${theme}`, attrs: 'data-act="theme"' })}
      ${ui.iconButton({ icon: "logout", ariaLabel: "Sign out", title: "Sign out", attrs: 'data-act="logout"' })}</span></div>`;
}

$("#search").addEventListener("input", (e) => {
  state.q = e.target.value.trim();
  clearTimeout(renderSidebar._t);
  renderSidebar._t = setTimeout(loadSessions, 200);
});
$("#project-filter").addEventListener("change", (e) => { state.project = e.target.value; renderSidebar(); });
$("#show-archived").addEventListener("change", (e) => { state.showArchived = e.target.checked; renderSidebar(); });
$("#new-session").addEventListener("click", () => { toggleSide(false); location.hash = "#/pm"; });
// A link to #main would be read as an address by the router, so move the focus by hand.
$(".skip-link").addEventListener("click", (e) => { e.preventDefault(); $("#main").focus(); });
$("#side-settings").addEventListener("click", () => toggleSide(false));
$("#close-side").addEventListener("click", () => toggleSide(false));
$("#scrim").addEventListener("click", () => toggleSide(false));
$("#session-list").addEventListener("click", (e) => {
  if (e.target.closest(".s-item")) toggleSide(false);
});

document.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;
  if (act === "logout") {
    await api("/api/logout", { method: "POST" }).catch(() => {});
    showLogin();
  } else if (act === "usage-refresh") {
    refreshUsage();
  } else if (act === "theme") {
    const order = ["auto", "light", "dark"];
    const cur = document.documentElement.dataset.theme || "auto";
    const next = order[(order.indexOf(cur) + 1) % 3];
    if (next === "auto") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = next;
    try { next === "auto" ? (localStorage.removeItem("sidus.theme"), localStorage.removeItem("hangar.theme")) : localStorage.setItem("sidus.theme", next); } catch {}
    renderSideFoot();
    state.view?.onTheme?.();
  } else if (act === "restore") {
    btn.disabled = true;
    const r = await api("/api/restore", { method: "POST" }).catch((err) => toast(err.message));
    if (r) toast(`Restored ${r.started.length} session${r.started.length === 1 ? "" : "s"}`);
    loadSessions();
  } else if (act === "dismiss-restore") {
    await api("/api/restore/dismiss", { method: "POST" }).catch(() => {});
    loadSessions();
  } else if (act === "menu") {
    toggleSide(true);
  } else if (act === "new") {
    location.hash = "#/pm";
  }
});

function toggleSide(open) {
  $("#app").classList.toggle("side-open", open);
  $("#scrim").hidden = !open;
}

/* ---------------- charts ---------------- */

const tip = $("#tooltip");
function showTip(html, x, y) {
  tip.innerHTML = html;
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let left = x + 14, top = y - r.height - 10;
  if (left + r.width > innerWidth - 8) left = x - r.width - 14;
  if (top < 8) top = y + 16;
  tip.style.left = left + "px";
  tip.style.top = top + "px";
}
function hideTip() { tip.hidden = true; }

/* Bar chart: one series, rounded data-end, 2px gaps, hover tooltip per bar. */
function barChart(values, { labels, tips, height = 120, highlightLast = false, ticks = 3, fmtY = fmt.tokens } = {}) {
  const W = 600, H = height, padL = 34, padB = 18, padT = 6;
  const max = Math.max(1, ...values);
  const n = values.length;
  const slot = (W - padL) / n;
  const bw = Math.max(2, slot - 2);
  let g = "";
  for (let i = 0; i <= ticks; i++) {
    const v = (max / ticks) * i;
    const y = H - padB - ((H - padB - padT) * i) / ticks;
    g += `<line class="gridline" x1="${padL}" x2="${W}" y1="${y}" y2="${y}"/><text class="axis" x="${padL - 6}" y="${y + 3.5}" text-anchor="end">${esc(fmtY(v))}</text>`;
  }
  values.forEach((v, i) => {
    const h = (v / max) * (H - padB - padT);
    const x = padL + i * slot + 1;
    const y = H - padB - h;
    const r = Math.min(4, bw / 2, h);
    // Rounded top, square base.
    const path = h <= 0 ? "" : `M${x},${H - padB} L${x},${y + r} Q${x},${y} ${x + r},${y} L${x + bw - r},${y} Q${x + bw},${y} ${x + bw},${y + r} L${x + bw},${H - padB} Z`;
    const dim = highlightLast && i !== n - 1 ? " dim" : "";
    g += `<path class="mark${dim}" d="${path}"/>`;
    g += `<rect class="hit" x="${padL + i * slot}" y="${padT}" width="${slot}" height="${H - padT}" data-tip="${esc(tips ? tips[i] : fmtY(v))}"/>`;
    if (labels && labels[i]) g += `<text class="axis" x="${x + bw / 2}" y="${H - 4}" text-anchor="middle">${esc(labels[i])}</text>`;
  });
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:${H}px" role="img">${g}</svg>`;
}

document.addEventListener("pointermove", (e) => {
  const hit = e.target.closest?.("[data-tip]");
  if (hit) { showTip(hit.dataset.tip, e.clientX, e.clientY); return; }
  hideTip();
});
document.addEventListener("pointerdown", (e) => { if (!e.target.closest?.("[data-tip]")) hideTip(); });

/* ---------------- router ---------------- */

function setMain(html) {
  $("#main").innerHTML = html;
}

function route() {
  state.view?.dispose?.();
  state.view = null;
  hideTip();
  const h = location.hash || "#/";
  const redirect = window.sidusNavigation.redirect(h);
  if (redirect) { location.replace(redirect); return; }
  document.body.classList.toggle("chat-route", /^#\/(?:pm(?:\/|$)|new(?:\/|$)|s\/|t\/)/.test(h));
  let m;
  const page = pageRoutes.find((r) => r.pattern.test(h));
  if (page) state.view = page.view(h.match(page.pattern));
  else if ((m = h.match(/^#\/s\/([\w-]+)/))) state.view = sessionView({ id: m[1] });
  else if ((m = h.match(/^#\/t\/([\w-]+)/))) state.view = sessionView({ tmuxName: m[1] });
  else if (h.startsWith("#/view?")) state.view = viewerView(new URLSearchParams(h.slice(7)));
  else if (h === "#/settings") state.view = settingsView();
  else if (h === "#/" || h === "#") state.view = window.sidus.inboxView();
  else if (h === "#/scheduled") state.view = schedulesView();
  else if (h === "#/welcome") state.view = welcomeView();
  else if (h === "#/welcome/manager") state.view = backerView();
  else if (h === "#/welcome/work") state.view = workView();
  else if (/^#\/dashboard(\?demo)?$/.test(h)) state.view = dashboardView();
  else { location.replace("#/"); return; }
  renderSidebar();
  renderSideNav();
}
window.addEventListener("hashchange", (e) => {
  // A view with unsaved edits can refuse; the address goes back and the page stays.
  if (state.view?.canLeave?.() === false) history.replaceState(null, "", e.oldURL);
  else route();
});

function topbar(title) {
  return `<div class="topbar">${document.body.classList.contains("chat-route") ? `<a class="icon-btn" href="#/pm" aria-label="Back to chats" title="Back to chats">←</a>${ui.iconButton({ icon: "menu", ariaLabel: "Open session list", title: "Open session list", attrs: 'data-act="menu"' })}` : ui.iconButton({ icon: "menu", ariaLabel: "Open menu", title: "Open menu", attrs: 'data-act="menu"' })}
    <span class="t">${esc(title)}</span>${ui.iconButton({ icon: "plus", ariaLabel: "Message the project manager", title: "Message the project manager", attrs: 'data-act="new"' })}</div>`;
}

/* ---------------- AI providers (welcome page + settings) ---------------- */

/* Renders the Claude, ChatGPT, Gemini (if agy is installed), Ollama, and GitHub cards into `root`. Returns { dispose }. */
function providerCards(root) {
  let disposed = false;
  let poll = null;
  const ui = { claudeCode: "", codexUrl: "", ollamaUrl: "", ollamaName: "", ollamaKind: "ollama", ollamaKey: "", githubToken: "", githubTokenMode: false, found: null, busy: {} };
  let data = null;

  const plan = (p) => (p ? ` · ${esc(p[0].toUpperCase() + p.slice(1))} plan` : "");
  const linkedLine = (who, p) => `<p class="linked"><span class="ok-mark" aria-hidden="true">✓</span> Linked${who ? ` as <b>${esc(who)}</b>` : ""}${plan(p)}</p>`;
  const errLine = (id) => `<p class="error" id="${id}" role="alert"></p>`;

  function claudeCard(c) {
    let body;
    if (c.linked) {
      body = `${linkedLine(c.email, c.plan)}
        <div class="form-actions"><button class="btn" data-pa="claude-logout">Unlink</button></div>`;
    } else if (c.login?.url) {
      body = `<ol class="steps">
          <li><span>Sign in on claude.ai.</span>
            <a class="btn primary" href="${esc(c.login.url)}" target="_blank" rel="noopener noreferrer">Open Claude sign-in ↗</a></li>
          <li><span>claude.ai then shows a code. Paste it here.</span>
            <form class="inline-form" data-pf="claude-code">
              <input type="text" id="claude-code" autocomplete="off" spellcheck="false" placeholder="Paste the code" value="${esc(ui.claudeCode)}" required>
              <button class="btn primary" type="submit">Finish</button></form></li>
        </ol>
        <div class="form-actions"><button class="btn ghost" data-pa="claude-cancel">Cancel</button></div>`;
    } else {
      body = `<p class="muted">Use your Claude subscription (Pro or Max). No API key needed.</p>
        <div class="form-actions"><button class="btn primary" data-pa="claude-login">Sign in with Claude</button></div>`;
    }
    return `<section class="card provider" aria-labelledby="pv-claude"><h3 id="pv-claude">Claude <small>Claude Code</small></h3>
      ${c.error ? `<p class="error">${esc(c.error)}</p>` : body}${errLine("claude-error")}
      <p class="hint">Login folder: <code>${esc(c.folder)}</code></p></section>`;
  }

  function codexCard(x) {
    let body;
    const inst = x.install || {};
    if (x.linked) {
      body = `${linkedLine(x.email, x.plan)}
        <div class="form-actions"><button class="btn" data-pa="codex-logout">Unlink</button></div>`;
    } else if (["downloading", "verifying", "unpacking"].includes(inst.state)) {
      const pct = inst.total_bytes ? Math.min(100, (100 * inst.done_bytes) / inst.total_bytes) : 0;
      const label = inst.state === "downloading" ? `Downloading Codex… ${Math.round(inst.done_bytes / 1e6)} of ${Math.round(inst.total_bytes / 1e6)} MB`
        : inst.state === "verifying" ? "Checking the download…" : "Unpacking…";
      body = `<p>${label}</p><div class="bar" role="progressbar" aria-valuenow="${Math.round(pct)}" aria-valuemin="0" aria-valuemax="100"><i style="width:${pct}%"></i></div>`;
    } else if (!x.installed) {
      body = `<p class="muted">Use your ChatGPT plan through OpenAI's Codex CLI. No API key needed.
          Sidus downloads Codex ${esc(x.version)} once (about ${x.download_mb} MB) and checks it before installing.</p>
        ${inst.state === "error" ? `<p class="error">${esc(inst.error)}</p>` : ""}
        <div class="form-actions"><button class="btn primary" data-pa="codex-install">Install Codex and sign in</button></div>`;
    } else if (x.login?.mode === "device" && x.login.code) {
      body = `<ol class="steps">
          <li><span>In ChatGPT, open Settings → Security and turn on <b>device code sign-in</b> for Codex. You only need to do this once.</span>
            <a class="btn" href="${esc(x.device_settings_url)}" target="_blank" rel="noopener noreferrer">Open ChatGPT settings ↗</a></li>
          <li><span>Open the Codex sign-in page and enter this code:</span>
            <div class="device-code"><code id="codex-code">${esc(x.login.code)}</code>
              <button class="btn small" data-pa="codex-copy" type="button">Copy</button></div>
            <a class="btn primary" href="${esc(x.login.url)}" target="_blank" rel="noopener noreferrer">Open ChatGPT sign-in ↗</a></li>
        </ol>
        <p class="waiting" aria-live="polite">${x.login.running ? "Waiting for you to finish signing in…" : esc(x.login.error || "Sign-in stopped.")}</p>
        <div class="form-actions"><button class="btn ghost" data-pa="codex-cancel">Cancel</button>
          <button class="btn ghost" data-pa="codex-browser">Use browser sign-in instead</button></div>`;
    } else if (x.login?.mode === "browser" && x.login.url) {
      body = `<ol class="steps">
          <li><span>Sign in with ChatGPT.</span>
            <a class="btn primary" href="${esc(x.login.url)}" target="_blank" rel="noopener noreferrer">Open ChatGPT sign-in ↗</a></li>
          <li><span>Afterwards your browser opens a page on <code>localhost:1455</code> that won't load. That's expected.
            Copy that page's whole address from the address bar and paste it here.</span>
            <form class="inline-form" data-pf="codex-callback">
              <input type="url" id="codex-url" autocomplete="off" spellcheck="false" placeholder="http://localhost:1455/auth/callback?code=…" value="${esc(ui.codexUrl)}" required>
              <button class="btn primary" type="submit">Finish</button></form></li>
        </ol>
        ${x.login.running ? "" : `<p class="error">${esc(x.login.error || "Sign-in stopped. Start again.")}</p>`}
        <div class="form-actions"><button class="btn ghost" data-pa="codex-cancel">Cancel</button></div>`;
    } else {
      body = `<p class="muted">Codex ${esc(x.version)} is installed. Sign in with your ChatGPT account.</p>
        <div class="form-actions"><button class="btn primary" data-pa="codex-login">Sign in with ChatGPT</button></div>`;
    }
    return `<section class="card provider" aria-labelledby="pv-codex"><h3 id="pv-codex">ChatGPT <small>Codex</small></h3>
      ${body}${errLine("codex-error")}</section>`;
  }

  function geminiCard(m) {
    const body = m.linked ? `${linkedLine()}<p class="muted">For workers with the platform Gemini on the Team page.</p>`
      : `<p class="error">${esc(m.error)}</p>
        <div class="form-actions"><button class="btn" data-pa="gemini-check">Check again</button></div>`;
    return `<section class="card provider" aria-labelledby="pv-gemini"><h3 id="pv-gemini">Gemini <small>Antigravity CLI</small></h3>
      ${body}${errLine("gemini-error")}
      <p class="hint">Login folder: <code>${esc(m.folder)}</code></p></section>`;
  }

  /* Local model servers: Ollama and llama.cpp. */
  const KIND = { ollama: { label: "Ollama", port: 11434 }, llamacpp: { label: "llama.cpp", port: 9931 } };
  const kindLabel = (k) => (KIND[k] || KIND.ollama).label;
  function ollamaCard(o) {
    const count = (n) => `${n} model${n === 1 ? "" : "s"}`;
    const rows = o.servers.map((sv) => `<li class="server">
        <div><b>${esc(sv.name)}</b> <span class="tag">${esc(kindLabel(sv.kind))}</span> <code>${esc(sv.url)}</code>
          ${sv.ok ? `<span class="ok-text">✓ ${esc(kindLabel(sv.kind))} ${esc(sv.version || "")} · ${count(sv.models.length)}${sv.has_key ? " · API key" : ""}</span>`
            : `<span class="error">${esc(sv.error)}</span>`}
          ${sv.warning ? `<br><span class="hint warn">${esc(sv.warning)}</span>` : ""}</div>
        <button class="btn small ghost" data-pa="ollama-remove" data-id="${esc(sv.id)}" aria-label="Remove ${esc(sv.name)}">Remove</button></li>`).join("");
    const found = (ui.found || []).map((f) => `<li class="server found">
        <div>Found ${esc(kindLabel(f.kind))} at <code>${esc(f.url)}</code><span class="muted">${count(f.models.length)}</span></div>
        <button class="btn small" data-pa="ollama-add-found" data-url="${esc(f.url)}" data-kind="${esc(f.kind || "ollama")}">Add</button></li>`).join("");
    const llama = ui.ollamaKind === "llamacpp";
    return `<section class="card provider" aria-labelledby="pv-ollama"><h3 id="pv-ollama">Local models <small>Ollama, llama.cpp</small></h3>
      <p class="muted">Run open models on this machine or another one on your network. Claude Code and Codex sessions can use them.</p>
      ${rows || found ? `<ul class="servers">${rows}${found}</ul>` : ""}
      <form class="ollama-form" data-pf="ollama-add">
        <fieldset class="field agent-pick"><legend>Server type</legend>
          <label class="seg"><input type="radio" name="ollama-kind" value="ollama"${llama ? "" : " checked"}><span>Ollama</span></label>
          <label class="seg"><input type="radio" name="ollama-kind" value="llamacpp"${llama ? " checked" : ""}><span>llama.cpp</span></label>
        </fieldset>
        <label class="field"><span>Address</span><input type="text" id="ollama-url" placeholder="http://192.168.1.20:${KIND[ui.ollamaKind].port}" value="${esc(ui.ollamaUrl)}" required></label>
        ${llama ? `<label class="field"><span>API key <small>(only if llama-server uses --api-key)</small></span><input type="password" id="ollama-key" autocomplete="off" value="${esc(ui.ollamaKey)}"></label>` : ""}
        <label class="field"><span>Name <small>(optional)</small></span><input type="text" id="ollama-name" maxlength="60" placeholder="Desktop GPU" value="${esc(ui.ollamaName)}"></label>
        <p class="hint">${llama ? "Start llama-server with <code>--host 0.0.0.0</code> so other machines can reach it, and a context of at least 32k (<code>-c 65536</code>) for Claude Code."
          : "Ollama on another machine must listen on the network (<code>OLLAMA_HOST=0.0.0.0</code>)."}</p>
        <div class="form-actions"><button class="btn primary" type="submit">Add server</button></div>
      </form>${errLine("ollama-error")}</section>`;
  }

  function githubCard(g) {
    let body;
    const f = g.login_flow;
    if (!g.installed) {
      body = `<p class="muted">The GitHub CLI (<code>gh</code>) isn't installed here. Rebuild the Sidus image to add it.</p>`;
    } else if (g.linked) {
      body = `${linkedLine(g.login)}
        ${g.git ? `<p class="muted">Sessions can clone, pull, and push github.com repos over HTTPS. No SSH keys needed.</p>`
          : `<p class="error">Git isn't set up to use this login. Unlink and sign in again.</p>`}
        <div class="form-actions"><button class="btn" data-pa="github-logout">Unlink</button></div>`;
    } else if (f?.code) {
      body = `<ol class="steps">
          <li><span>Copy this code:</span>
            <div class="device-code"><code id="github-code">${esc(f.code)}</code>
              <button class="btn small" data-pa="github-copy" type="button">Copy</button></div></li>
          <li><span>Open GitHub, paste the code, and approve <b>GitHub CLI</b>.</span>
            <a class="btn primary" href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">Open GitHub sign-in ↗</a></li>
        </ol>
        <p class="waiting" aria-live="polite">${f.running ? "Waiting for you to finish signing in…" : esc(f.error || "Sign-in stopped.")}</p>
        <div class="form-actions"><button class="btn ghost" data-pa="github-cancel">Cancel</button></div>`;
    } else if (ui.githubTokenMode) {
      body = `<ol class="steps">
          <li><span>Create a classic token with the <b>repo</b>, <b>read:org</b>, and <b>workflow</b> scopes.</span>
            <a class="btn" href="${esc(g.token_url)}" target="_blank" rel="noopener noreferrer">Create a token on GitHub ↗</a></li>
          <li><span>Paste it here.</span>
            <form class="inline-form" data-pf="github-token">
              <input type="password" id="github-token" autocomplete="off" spellcheck="false" placeholder="ghp_…" value="${esc(ui.githubToken)}" required>
              <button class="btn primary" type="submit">Link</button></form></li>
        </ol>
        <div class="form-actions"><button class="btn ghost" data-pa="github-token-mode">Back</button></div>`;
    } else {
      body = `<p class="muted">Clone, pull, and push your repos from any session, over HTTPS. No SSH keys needed.</p>
        <div class="form-actions"><button class="btn primary" data-pa="github-login">Sign in with GitHub</button>
          <button class="btn ghost" data-pa="github-token-mode">Use a token instead</button></div>`;
    }
    return `<section class="card provider" aria-labelledby="pv-github"><h3 id="pv-github">GitHub <small>git over HTTPS</small></h3>
      ${body}${errLine("github-error")}</section>`;
  }

  function render() {
    if (disposed || !data) return;
    const focus = document.activeElement?.id;
    root.innerHTML = `<div class="providers">${claudeCard(data.claude)}${codexCard(data.codex)}${data.gemini?.installed ? geminiCard(data.gemini) : ""}${ollamaCard(data.ollama)}${data.github ? githubCard(data.github) : ""}</div>`;
    if (focus && $(`#${focus}`, root)) $(`#${focus}`, root).focus();
    schedule();
  }

  function schedule() {
    clearTimeout(poll);
    const x = data.codex;
    const codexBusy = ["downloading", "verifying", "unpacking"].includes(x.install?.state) || (x.login?.mode === "device" && x.login.running);
    const githubBusy = !!data.github?.login_flow?.running;
    if (codexBusy || githubBusy) {
      poll = setTimeout(() => { if (codexBusy) refreshCodex(); if (githubBusy) refreshGithub(); }, 1500);
    }
  }

  async function refreshGithub() {
    try {
      const before = data.github;
      data.github = await api("/api/providers/github");
      if (!before?.linked && data.github.linked) toast("GitHub linked");
      render();
    } catch { schedule(); }
  }

  async function load() {
    try {
      data = await api("/api/providers");
      if (ui.found === null) ui.found = (await api("/api/providers/ollama/discover")).found;
      render();
    } catch (ex) {
      if (!disposed) root.innerHTML = `<p class="error">${esc(ex.message)}</p>`;
    }
  }

  async function refreshCodex() {
    try {
      const before = data.codex;
      data.codex = await api("/api/providers/codex");
      if (before.install?.state !== "done" && data.codex.installed && !data.codex.linked && !data.codex.login) {
        return act("codex-login");  // installed just now: go straight to sign-in
      }
      if (!before.linked && data.codex.linked) toast("ChatGPT linked");
      render();
    } catch { schedule(); }
  }

  function showErr(id, ex) { const el = $(`#${id}`, root); if (el) el.textContent = ex.message; }

  async function act(what, el) {
    if (ui.busy[what]) return;
    ui.busy[what] = true;
    try {
      if (what === "claude-login") { data.claude.login = await api("/api/providers/claude/login", { method: "POST" }); }
      else if (what === "claude-cancel") { await api("/api/providers/claude/cancel", { method: "POST" }); data.claude.login = null; ui.claudeCode = ""; }
      else if (what === "claude-logout") { data.claude = await api("/api/providers/claude/logout", { method: "POST" }); }
      else if (what === "codex-install") { data.codex.install = await api("/api/providers/codex/install", { method: "POST" }); if (data.codex.install.state === "done") return refreshCodex(); }
      else if (what === "codex-login" || what === "codex-browser") {
        data.codex.login = await api("/api/providers/codex/login", { method: "POST", body: { mode: what === "codex-browser" ? "browser" : "device" } });
      }
      else if (what === "codex-cancel") { await api("/api/providers/codex/cancel", { method: "POST" }); data.codex.login = null; ui.codexUrl = ""; }
      else if (what === "codex-logout") { data.codex = await api("/api/providers/codex/logout", { method: "POST" }); }
      else if (what === "codex-copy") { await copyWithToast($("#codex-code", root).textContent, "Code copied"); return; }
      else if (what === "gemini-check") { data.gemini = await api("/api/providers/gemini"); }
      else if (what === "github-login") { ui.githubTokenMode = false; data.github.login_flow = await api("/api/providers/github/login", { method: "POST" }); }
      else if (what === "github-cancel") { await api("/api/providers/github/cancel", { method: "POST" }); data.github.login_flow = null; }
      else if (what === "github-logout") { data.github = await api("/api/providers/github/logout", { method: "POST" }); }
      else if (what === "github-copy") { await copyWithToast($("#github-code", root).textContent, "Code copied"); return; }
      else if (what === "github-token-mode") { ui.githubTokenMode = !ui.githubTokenMode; ui.githubToken = ""; }
      else if (what === "ollama-remove") { await api(`/api/providers/ollama/${el.dataset.id}`, { method: "DELETE" }); data.ollama = await api("/api/providers/ollama"); }
      else if (what === "ollama-add-found") {
        await api("/api/providers/ollama", { method: "POST", body: { url: el.dataset.url, kind: el.dataset.kind } });
        ui.found = ui.found.filter((f) => f.url !== el.dataset.url);
        data.ollama = await api("/api/providers/ollama");
      }
      render();
    } catch (ex) {
      showErr(what.split("-")[0] + "-error", ex);
    } finally { ui.busy[what] = false; }
  }

  async function submit(what) {
    try {
      if (what === "claude-code") {
        ui.claudeCode = $("#claude-code", root).value;
        $("#claude-error", root).textContent = "Checking the code…";
        data.claude = await api("/api/providers/claude/code", { method: "POST", body: { code: ui.claudeCode } });
        ui.claudeCode = "";
        toast("Claude linked");
      } else if (what === "codex-callback") {
        ui.codexUrl = $("#codex-url", root).value;
        $("#codex-error", root).textContent = "Finishing sign-in…";
        data.codex = await api("/api/providers/codex/callback", { method: "POST", body: { url: ui.codexUrl } });
        ui.codexUrl = "";
        toast("ChatGPT linked");
      } else if (what === "github-token") {
        ui.githubToken = $("#github-token", root).value;
        $("#github-error", root).textContent = "Checking the token…";
        data.github = await api("/api/providers/github/token", { method: "POST", body: { token: ui.githubToken } });
        ui.githubToken = "";
        ui.githubTokenMode = false;
        toast("GitHub linked");
      } else if (what === "ollama-add") {
        ui.ollamaUrl = $("#ollama-url", root).value;
        ui.ollamaName = $("#ollama-name", root).value;
        const server = { url: ui.ollamaUrl, name: ui.ollamaName, kind: ui.ollamaKind, api_key: ui.ollamaKind === "llamacpp" ? ui.ollamaKey : "" };
        const t = await api("/api/providers/ollama/test", { method: "POST", body: server });
        if (!t.ok) throw new Error(t.error);
        await api("/api/providers/ollama", { method: "POST", body: server });
        ui.ollamaUrl = ui.ollamaName = ui.ollamaKey = "";
        ui.found = (ui.found || []).filter((f) => f.url !== t.url);
        data.ollama = await api("/api/providers/ollama");
        toast(`Added ${kindLabel(server.kind)} with ${t.models.length} model${t.models.length === 1 ? "" : "s"}`);
      }
      render();
    } catch (ex) {
      if (what === "claude-code") {
        // The attempt is over; go back to a fresh "Sign in with Claude" and keep the reason on screen.
        data.claude.login = null;
        ui.claudeCode = "";
        render();
      }
      showErr(what.split("-")[0] + "-error", ex);
    }
  }

  root.addEventListener("click", (e) => {
    const b = e.target.closest("[data-pa]");
    if (b) { e.preventDefault(); act(b.dataset.pa, b); }
  });
  // The cards re-render while Codex installs or signs in; keep whatever was typed in the meantime.
  root.addEventListener("input", (e) => {
    const map = { "claude-code": "claudeCode", "codex-url": "codexUrl", "ollama-url": "ollamaUrl", "ollama-name": "ollamaName", "ollama-key": "ollamaKey", "github-token": "githubToken" };
    if (map[e.target.id]) ui[map[e.target.id]] = e.target.value;
    if (e.target.name === "ollama-kind") { ui.ollamaKind = e.target.value; render(); }
  });
  root.addEventListener("submit", (e) => {
    const f = e.target.closest("[data-pf]");
    if (f) { e.preventDefault(); submit(f.dataset.pf); }
  });
  root.innerHTML = `<p class="muted">Checking what's linked…</p>`;
  load();
  return { dispose() { disposed = true; clearTimeout(poll); } };
}

/* ---------------- sign in with an OIDC provider (settings) ---------------- */

async function ssoCard(root) {
  let c;
  try { c = await api("/api/oidc"); } catch (ex) { root.innerHTML = `<p class="error">${esc(ex.message)}</p>`; return; }
  const redirect = c.redirect_uri || c.suggested_redirect_uri;
  const preset = (k) => c.presets[k] || c.presets.generic;
  const linked = c.linked;
  root.innerHTML = `<section class="card settings-card sso">
    <p class="muted">Sign in with Authentik, Microsoft, Google, Keycloak, Duo, or any OpenID Connect provider.
      Sidus still has one owner: you link your own identity at the provider, and only that identity can sign in.</p>
    ${linked ? `<p class="linked"><span class="ok-mark" aria-hidden="true">✓</span> Linked to <b>${esc(linked.email || linked.name || linked.sub)}</b>
        <span class="muted">at ${esc(linked.iss)}</span></p>` : ""}
    <form id="sso-form" class="form-stack sso-form">
      <div class="row2">
        <label class="field"><span>Provider</span><select id="sso-preset">${Object.entries(c.presets).map(([k, p]) =>
          `<option value="${k}"${k === c.preset ? " selected" : ""}>${esc(k === "generic" ? "Other (OpenID Connect)" : p.label)}</option>`).join("")}</select></label>
        <label class="field"><span>Button text <small>(optional)</small></span><input type="text" id="sso-label" maxlength="40" value="${esc(c.configured ? c.label : "")}" placeholder="${esc(preset(c.preset).label)}"></label>
      </div>
      <p class="hint" id="sso-help">${esc(preset(c.preset).help)}</p>
      <label class="field"><span>Issuer URL</span><input type="url" id="sso-issuer" required spellcheck="false" value="${esc(c.issuer)}" placeholder="${esc(preset(c.preset).issuer)}"></label>
      <div class="row2">
        <label class="field"><span>Client ID</span><input type="text" id="sso-client" required spellcheck="false" autocomplete="off" value="${esc(c.client_id)}"></label>
        <label class="field"><span>Client secret ${c.has_secret ? "<small>(saved; leave empty to keep)</small>" : ""}</span>
          <input type="password" id="sso-secret" autocomplete="new-password" spellcheck="false"></label>
      </div>
      <div class="field"><label for="sso-redirect">Redirect URI <small>(add exactly this at the provider)</small></label>
        <div class="inline-form"><input type="text" id="sso-redirect" spellcheck="false" value="${esc(redirect)}"${c.public_url ? " readonly" : ""}>
          <button class="btn" type="button" id="sso-copy">Copy</button></div>
        <p class="hint">${c.public_url ? "Set by SIDUS_PUBLIC_URL."
          : "Use the address you open Sidus at from your other devices, for example https://sidus.your-tailnet.ts.net/api/auth/oidc/callback. Edit it if it shows localhost."}</p>
        <p class="hint warn" id="sso-local"${/^https?:\/\/(localhost|127\.0\.0\.1)([:/]|$)/.test(redirect) ? "" : " hidden"}>This is a localhost address, so signing in will only work on this computer.</p>
        ${c.redirect_uri && !c.redirect_uri.startsWith(c.current_origin + "/") ? `<p class="hint">You're on ${esc(c.current_origin)} right now. Linking has to be done from ${esc(new URL(c.redirect_uri).origin)}; signing in works from either.</p>` : ""}
      </div>
      <div class="form-actions"><button class="btn${c.configured ? "" : " primary"}" type="submit">Save</button>
        ${c.configured ? `<a class="btn primary" href="/api/oidc/link">${linked ? "Link again" : `Link with ${esc(c.label)}`}</a>` : ""}
        ${c.configured ? `<button class="btn ghost" type="button" id="sso-remove">Remove</button>` : ""}</div>
      <p class="error" id="sso-error" role="alert"></p>
    </form>
    ${linked ? `<div class="settings-row">
      <div><b>Password sign-in</b><p class="muted">${c.password_login ? "On. You can sign in with your username and password, or with " + esc(c.label) + "."
        : "Off. Only " + esc(c.label) + " can sign in. If you get locked out, run <code>python -m sidus reset-password</code> on the server."}</p></div>
      <button class="btn" type="button" id="sso-pw">${c.password_login ? "Turn off password sign-in" : "Turn password sign-in back on"}</button></div>
      <div class="settings-row"><div><b>Unlink</b><p class="muted">Stops ${esc(c.label)} sign-in and turns password sign-in back on.</p></div>
      <button class="btn" type="button" id="sso-unlink">Unlink</button></div>` : ""}
  </section>`;

  $("#sso-preset", root).addEventListener("change", (e) => {
    const p = preset(e.target.value);
    $("#sso-help", root).textContent = p.help;
    $("#sso-issuer", root).placeholder = p.issuer;
    $("#sso-label", root).placeholder = p.label;
  });
  $("#sso-redirect", root).addEventListener("input", (e) => {
    $("#sso-local", root).hidden = !/^(https?:\/\/)?(localhost|127\.0\.0\.1)([:/]|$)/.test(e.target.value.trim());
  });
  $("#sso-copy", root).addEventListener("click", async () => {
    await copyWithToast($("#sso-redirect", root).value);
  });
  $("#sso-form", root).addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#sso-error", root).textContent = "Checking the provider…";
    try {
      await api("/api/oidc", { method: "PUT", body: { preset: $("#sso-preset", root).value, issuer: $("#sso-issuer", root).value,
        client_id: $("#sso-client", root).value, client_secret: $("#sso-secret", root).value || null,
        redirect_uri: $("#sso-redirect", root).value, label: $("#sso-label", root).value } });
      toast("Saved. Now link your identity.");
      ssoCard(root);
    } catch (ex) { $("#sso-error", root).textContent = ex.message; }
  });
  $("#sso-remove", root)?.addEventListener("click", async () => {
    if (!(await ui.confirm("Remove the sign-in provider? Password sign-in will be the only way in.", { title: "Remove sign-in provider", confirmLabel: "Remove", danger: true }))) return;
    await api("/api/oidc", { method: "DELETE" }).catch((ex) => toast(ex.message));
    ssoCard(root);
  });
  $("#sso-pw", root)?.addEventListener("click", async () => {
    if (c.password_login && !(await ui.confirm(`Turn off password sign-in? You'll only be able to sign in with ${c.label}.`, { title: "Turn off password sign-in", confirmLabel: "Turn off", danger: true }))) return;
    try { await api("/api/oidc/password-login", { method: "POST", body: { enabled: !c.password_login } }); ssoCard(root); }
    catch (ex) { toast(ex.message); }
  });
  $("#sso-unlink", root)?.addEventListener("click", async () => {
    await api("/api/oidc/unlink", { method: "POST" }).catch((ex) => toast(ex.message));
    ssoCard(root);
  });
}

/* ---------------- welcome (first run) ---------------- */

function welcomeView() {
  setMain(`${topbar("Welcome")}<div class="scroll"><div class="page welcome">
    <ol class="wizard" aria-label="Setup steps"><li class="done">Account</li><li class="on" aria-current="step">Connect AI</li><li>Project manager</li><li>Your work</li><li>Start working</li></ol>
    <div class="page-head"><div><h1>Connect your AI</h1>
      <p class="muted">Link the services you want to use in sessions. You can skip any of them and come back in Settings.</p></div></div>
    <div id="welcome-providers"></div>
    <div class="welcome-foot"><button class="btn primary" id="welcome-next">Next</button></div>
  </div></div>`);
  const cards = providerCards($("#welcome-providers"));
  $("#welcome-next").addEventListener("click", () => { location.hash = "#/welcome/manager"; });
  return cards;
}

/* What backs the project manager. Until this is saved it is Claude Code. */
function backerView() {
  setMain(`${topbar("Welcome")}<div class="scroll"><div class="page welcome">
    <ol class="wizard" aria-label="Setup steps"><li class="done">Account</li><li class="done">Connect AI</li><li class="on" aria-current="step">Project manager</li><li>Your work</li><li>Start working</li></ol>
    <div class="page-head"><div><h1>What backs your project manager?</h1>
      <p class="muted">The project manager is the chat you talk to. It hands work to the other workers, and the starter team runs on the same platform. Nothing else needs to be linked. You can change this on the Team page.</p></div></div>
    <div id="backer"><p class="muted">Loading…</p></div>
    <div class="welcome-foot"><a class="btn ghost" href="#/welcome">Back</a> <button class="btn primary" id="backer-next" disabled>Next</button></div>
  </div></div>`);
  let disposed = false;
  const next = $("#backer-next");
  window.sidus.backer.mount($("#backer"), { team: true }).then((form) => {
    if (disposed || !form) return;
    next.disabled = false;
    next.addEventListener("click", async () => {
      next.disabled = true;
      if (await form.save()) location.hash = "#/welcome/work";
      else next.disabled = false;
    });
  });
  return { dispose() { disposed = true; } };
}

async function finishWelcome() {
  await api("/api/onboarding/done", { method: "POST" }).catch(() => {});
  state.me.onboarding = false;
  location.hash = "#/";
}

/* The second setup step, also run again from Team > Templates. */
function workView() {
  const first = state.me.onboarding;
  setMain(`${topbar(first ? "Welcome" : "Your work")}<div class="scroll"><div class="page welcome">
    ${first ? `<ol class="wizard" aria-label="Setup steps"><li class="done">Account</li><li class="done">Connect AI</li><li class="done">Project manager</li><li class="on" aria-current="step">Your work</li><li>Start working</li></ol>` : ""}
    <div class="page-head"><div><h1>What kind of work is this?</h1>
      <p class="muted">Pick a preset for goals and a team to start with. Everything here is optional.</p></div></div>
    <div id="work"><p class="muted">Loading…</p></div>
    <div class="welcome-foot"><button class="btn ghost" id="work-skip">${first ? "Skip" : "Cancel"}</button> <button class="btn primary" id="work-save" disabled>${first ? "Finish setup" : "Save"}</button></div>
  </div></div>`);
  let disposed = false;
  const root = $("#work"), save = $("#work-save");
  const field = (key, label, value, max) => `<label class="field"><span>${label} <small>(optional)</small></span><input name="${key}" maxlength="${max}" value="${esc(value || "")}"></label>`;
  $("#work-skip").addEventListener("click", finishWelcome);
  (async () => {
    let data;
    try { data = await api("/api/pm/onboarding"); }
    catch (e) { if (!disposed) root.innerHTML = `<p>${esc(e.message)}</p>`; return; }
    if (disposed) return;
    const p = data.profile || {};
    root.innerHTML = `<form id="work-form">
      <label class="field"><span>Kind of work</span><select name="preset"><option value="">Something else</option>
        ${data.presets.map((t) => `<option value="${esc(t.id)}"${p.preset === t.id ? " selected" : ""}>${esc(t.name)}</option>`).join("")}</select></label>
      <div id="work-preview"></div>
      ${field("about", "What does the business do?", p.about, 600)}
      ${field("size", "Team or company size", p.size, 100)}
      ${field("tools", "Main tools", p.tools, 300)}
      ${field("first", "What do you want help with first?", p.first, 600)}
      <p class="muted">The project manager reads these answers to tailor the team.</p></form>`;
    const form = $("#work-form");
    const preview = () => {
      const t = data.presets.find((x) => x.id === form.preset.value);
      const w = data.worker;
      $("#work-preview").innerHTML = !t ? "" : `<p class="muted">${esc(t.summary)}</p>` + (data.applied.includes(t.id) ? `<p>Applied already. Only your answers are saved.</p>` : `
        <p><b>Adds these goals:</b></p><ul>${t.goals.map((g) => `<li>${esc(g.title)}: ${g.milestones.map((m) => esc(m.title)).join(", ")}</li>`).join("")}</ul>
        <p><b>Adds these workers, turned off</b> (${esc(w.model)}, ${Number(w.month_tokens).toLocaleString()} tokens a month):</p>
        <ul>${t.workers.map((x) => `<li><b>${esc(x.nick)}</b> · ${esc(x.role)}<br><span class="muted">${esc(x.strengths)}</span></li>`).join("")}</ul>`)
        + `<p>This turns on <b>Business templates</b> and <b>Planning</b> in Settings > Automation. Templates also lets the project manager apply presets and edit the workers they added. It can turn them on only with “Project manager decides hires” on.</p>`;
    };
    form.preset.addEventListener("change", preview);
    form.addEventListener("submit", (e) => { e.preventDefault(); save.click(); });
    preview();
    save.disabled = false;
    save.addEventListener("click", async () => {
      save.disabled = true;
      try {
        await api("/api/pm/onboarding", { method: "POST", body: Object.fromEntries(new FormData(form)) });
        toast("Saved");
        await finishWelcome();
      } catch (e) { toast(e.message, 8000); save.disabled = false; }
    });
  })();
  return { dispose() { disposed = true; } };
}

/* ---------------- settings ---------------- */

function settingsView() {
  setMain(`${topbar("Settings")}<div class="scroll"><div class="page settings" id="settings">
    <div class="page-head"><h1>Settings</h1></div><p class="muted">Loading…</p></div></div>`);
  let disposed = false;
  let cards = null;

  function render(a) {
    const since = a.created ? new Date(a.created * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "";
    const envNote = a.env_password
      ? `<p class="note">SIDUS_PASSWORD is set in Sidus's environment. A password you set here stays until you change
         SIDUS_PASSWORD; after that, Sidus switches to the new value the next time it starts.</p>` : "";
    $("#settings").innerHTML = `
      <div class="page-head"><h1>Settings</h1></div>
      <section class="card settings-card" aria-labelledby="acct-h">
        <h2 id="acct-h">Account</h2>
        <p>Signed in as <b>${esc(a.username)}</b>${since ? ` <span class="muted">· owner since ${esc(since)}</span>` : ""}</p>
        ${envNote}
        <div class="settings-forms">
          <form id="pw-form" class="form-stack">
            <h3>Change password</h3>
            <input type="text" autocomplete="username" value="${esc(a.username)}" hidden aria-hidden="true">
            <label class="field"><span>Current password</span><input type="password" id="pw-current" autocomplete="current-password" required></label>
            <label class="field"><span>New password <small>(at least ${a.min_password} characters)</small></span>
              <input type="password" id="pw-new" autocomplete="new-password" minlength="${a.min_password}" required></label>
            <label class="field"><span>Confirm new password</span><input type="password" id="pw-confirm" autocomplete="new-password" required></label>
            <div class="form-actions"><button class="btn primary" type="submit">Change password</button></div>
            <p class="hint">Signs out every other device.</p>
            <p class="error" id="pw-error" role="alert"></p>
          </form>
          <form id="name-form" class="form-stack">
            <h3>Change username</h3>
            <label class="field"><span>New username</span>
              <input type="text" id="name-new" autocomplete="username" autocapitalize="none" spellcheck="false" value="${esc(a.username)}" required></label>
            <label class="field"><span>Password</span><input type="password" id="name-pw" autocomplete="current-password" required></label>
            <div class="form-actions"><button class="btn primary" type="submit">Save username</button></div>
            <p class="error" id="name-error" role="alert"></p>
          </form>
        </div>
        <div class="settings-row">
          <div><b>Sign out everywhere</b><p class="muted">Signs out every device except this one.</p></div>
          <button class="btn" id="signout-all" type="button">Sign out other devices</button>
        </div>
      </section>
      <div id="settings-policy"></div>
      <div id="settings-integrations"></div>
      <h2 class="section-title" id="sso-h">Sign-in</h2>
      <div id="settings-sso" aria-labelledby="sso-h"></div>
      <h2 class="section-title" id="ai-h">AI providers</h2>
      <div id="settings-providers" aria-labelledby="ai-h"></div>`;
    ssoCard($("#settings-sso"));
    window.sidus.policyCard($("#settings-policy"));
    window.sidus.integrationsCard($("#settings-integrations"));
    cards?.dispose();
    cards = providerCards($("#settings-providers"));

    $("#pw-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $("#pw-error");
      err.textContent = "";
      if ($("#pw-new").value !== $("#pw-confirm").value) { err.textContent = "The new passwords don't match."; return; }
      try {
        await api("/api/account/password", { method: "POST", body: { current: $("#pw-current").value, new: $("#pw-new").value } });
        e.target.reset();
        toast("Password changed. Other devices are signed out.");
      } catch (ex) { err.textContent = ex.message; }
    });
    $("#name-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $("#name-error");
      err.textContent = "";
      try {
        const r = await api("/api/account/username", { method: "POST", body: { username: $("#name-new").value, password: $("#name-pw").value } });
        state.me.user = r.username;
        toast(`Username is now ${r.username}`);
        load();
      } catch (ex) { err.textContent = ex.message; }
    });
    $("#signout-all").addEventListener("click", async () => {
      try {
        await api("/api/account/signout-all", { method: "POST" });
        toast("Other devices are signed out.");
      } catch (ex) { toast(ex.message); }
    });
  }

  async function load() {
    try {
      const a = await api("/api/account");
      if (!disposed) render(a);
    } catch (ex) {
      if (!disposed) $("#settings").innerHTML = `<div class="page-head"><h1>Settings</h1></div><p class="error">${esc(ex.message)}</p>`;
    }
  }
  load();
  return { dispose() { disposed = true; cards?.dispose(); } };
}

/* ---------------- dashboard ---------------- */

function dashboardView() {
  const demo = location.hash.endsWith("?demo");
  setMain(`${topbar("Dashboard")}<div class="studio" id="studio"><header class="st-strip" id="st-strip"></header>
    <div class="st-stage" id="st-stage"></div>
    <details class="st-drawer"><summary>Token activity, projects and hourly chart</summary><div class="grid" id="st-more"></div></details></div>`);
  const studio = window.sidusStudio.mount($("#studio"), { demo, stage: $("#st-stage") });

  // One limit: name, bar, percentage and when it resets.
  function limit(label, used, resets, ends, note) {
    const lv = level(used);
    return `<div class="st-limit" title="${esc([resets ? fmt.when(resets) : "", lv.label, note].filter(Boolean).join(" · "))}">
      <span>${esc(label)}</span><b>${fmt.pct(used)}</b><div class="bar"><i class="${lv.cls}" style="width:${Math.min(100, used)}%"></i></div>
      <small>${resets ? `${ends === "expires" ? "Expires" : "Resets"} in ${fmt.until(resets)}` : ""}${note ? ` · ${esc(note)}` : ""}</small></div>`;
  }
  function plan(name, badge, limits, note) {
    return `<div class="st-plan"><div class="st-plan-h">${esc(name)}${badge ? ` <span class="badge">${esc(badge)}</span>` : ""}
      ${note ? `<small class="dim">${esc(note)}</small>` : ""}</div><div class="st-limits">${limits.join("") || `<small class="muted">No limits reported.</small>`}</div></div>`;
  }
  function usage(o) {
    if (!o) return `<span class="muted">Loading usage…</span>`;
    const linked = o.linked || { claude: true, chatgpt: !!o.codex_usage };
    const out = [], u = o.usage, c = o.codex_usage;
    if (linked.claude) {
      const extra = u?.extra_usage ? `Extra usage: ${fmt.money(u.extra_usage.used_credits / 100)} of ${fmt.money(u.extra_usage.monthly_limit / 100)}` : "";
      out.push(plan("Claude", u?.plan, (u?.limits || []).map((l) => limit(l.label, l.utilization, l.resets_at, l.ends,
        l.pace != null && l.pace >= 100 && l.utilization >= 20 ? `on pace for ${Math.round(l.pace)}%` : "")),
        [o.error || (u ? "" : "Loading…"), extra].filter(Boolean).join(" · ")));
    }
    if (linked.chatgpt) {
      out.push(plan("ChatGPT", c?.plan, (c?.windows || []).map((w) => limit(windowLong(w.window_minutes), w.used_percent, isoFromUnix(w.resets_at))),
        [c ? (c.source === "live" ? `Checked ${fmt.ago(c.as_of)}` : `From Codex's last reply, ${fmt.ago(c.as_of)}`) : "", o.codex_usage_error].filter(Boolean).join(" · ")));
    }
    if (!out.length) return `<span class="muted">No Claude or ChatGPT plan is signed in. <a href="#/settings">Connect your AI in Settings</a> to see your limits here.</span>`;
    return `${out.join("")}<button class="btn small ghost" data-act="usage-refresh" title="Refresh usage${u ? `. Updated ${esc(fmt.when(u.fetched_at))}` : ""}">↻</button>`;
  }

  function activityCard(st) {
    const days = st.days;
    const labels = days.map((d, i) => (i % 2 === (days.length - 1) % 2 ? new Date(d.date + "T12:00").toLocaleDateString(undefined, { weekday: "narrow" }) : ""));
    const tips = days.map((d) => `${new Date(d.date + "T12:00").toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })}<br><b>${fmt.tokens(d.io)}</b> input + output · ${d.messages} replies<br>${fmt.tokens(d.cache)} cache`);
    const t = st.today;
    return `<div class="card span-7"><h2><span>Token activity</span><span class="dim">this machine’s logs</span></h2>
      <div class="stat-row">
        <div class="stat"><div class="k">Today in / out</div><div class="v">${fmt.tokens(t.input + t.output)}</div><div class="s">${fmt.tokens(t.input)} in · ${fmt.tokens(t.output)} out</div></div>
        <div class="stat"><div class="k">Cache today</div><div class="v">${fmt.tokens(t.cache_read + t.cache_write)}</div><div class="s">${fmt.tokens(t.cache_read)} read</div></div>
        <div class="stat"><div class="k">Replies today</div><div class="v">${t.messages}</div><div class="s">${t.sessions} session${t.sessions === 1 ? "" : "s"}</div></div>
        <div class="stat"><div class="k">Last activity</div><div class="v" style="font-size:var(--fs-16);padding-top:var(--space-4)">${st.last_activity ? fmt.ago(st.last_activity) : "–"}</div></div>
      </div>
      <div style="margin-top:var(--space-16)" class="dim">Input + output tokens per day, last 14 days</div>
      ${barChart(days.map((d) => d.io), { labels, tips, height: 120, highlightLast: true })}
      <details style="margin-top:var(--space-8)"><summary class="dim" style="cursor:pointer;font-size:var(--fs-12)">Table view</summary>
        <table class="data"><tr><th>Day</th><th>In + out</th><th>Cache</th><th>Replies</th></tr>
        ${days.slice().reverse().map((d) => `<tr><td>${esc(d.date)}</td><td>${fmt.tokens(d.io)}</td><td>${fmt.tokens(d.cache)}</td><td>${d.messages}</td></tr>`).join("")}</table></details>
    </div>`;
  }

  function projectsCard(st, wide = false) {
    const max = Math.max(1, ...st.projects.map((p) => p.tokens));
    const models = st.today_models.length ? `<div class="dim" style="margin:var(--space-16) 0 var(--space-8)">Models today</div><div class="chips">${st.today_models.map(([m, n]) => `<span class="badge">${esc(m)} · ${fmt.tokens(n)}</span>`).join("")}</div>` : "";
    return `<div class="card ${wide ? "span-7" : "span-5"}"><h2>Projects, last 14 days</h2>
      <div class="list">${st.projects.map((p) => `<div class="list-row"><span class="name">${esc(p.name)}</span><span class="num">${fmt.tokens(p.tokens)}</span>
        <div class="hbar"><i style="width:${(p.tokens / max) * 100}%"></i></div></div>`).join("") || `<span class="dim">No activity yet.</span>`}</div>${models}</div>`;
  }

  function hoursCard(st) {
    const hours = st.today_hours;
    const nowH = new Date().getHours();
    const labels = hours.map((_, h) => (h % 6 === 0 ? (h === 0 ? "12a" : h === 12 ? "12p" : h < 12 ? h + "a" : h - 12 + "p") : ""));
    const tips = hours.map((v, h) => `${h}:00–${h}:59<br><b>${fmt.tokens(v)}</b> input + output`);
    return `<div class="card span-12"><h2><span>Today by hour</span><span class="dim">input + output tokens</span></h2>
      ${barChart(hours.map((v, h) => (h > nowH ? 0 : v)), { labels, tips, height: 150 })}</div>`;
  }

  function statusLine(o) {
    const s = o.status;
    if (!s) return "";
    const ok = s.indicator === "none";
    const inc = (s.incidents || []).map((i) => `<a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.name)}</a>`).join(", ");
    return `<span class="inc"><span class="dot" style="background:var(--${ok ? "good" : s.indicator === "minor" ? "warning" : "critical"})"></span>
      ${esc(s.description || "")}${inc ? " · " + inc : ""}</span>`;
  }

  function render() {
    const o = state.overview;
    const el = $("#st-strip");
    if (!el) return;
    const running = state.sessions.filter((s) => s.tmux);
    el.innerHTML = `
      <div class="st-head"><div><h1>${esc(state.me?.hostname || "Sidus")}</h1>
        <div class="muted">${running.length} running · ${state.sessions.filter((s) => !s.pending).length} sessions on record ${o ? "· " + statusLine(o) : ""}</div></div>
        <div class="st-usage">${usage(o)}</div>
        <button class="btn primary" data-act="new">Message ${esc(state.pm?.agent?.nick || "the project manager")}</button></div>
      ${state.restorable && !running.length ? `<div class="notice"><span>${state.restorable} session${state.restorable > 1 ? "s were" : " was"} running when Sidus last stopped.</span><span><button class="btn small ghost" data-act="dismiss-restore">Dismiss</button> <button class="btn primary small" data-act="restore">Restore</button></span></div>` : ""}`;
    $("#st-more").innerHTML = o ? activityCard(o.stats) + projectsCard(o.stats) + hoursCard(o.stats) : "";
  }

  render();
  return {
    onOverview: render,
    onSessions: render,
    onTheme: studio.theme,
    dispose: studio.dispose,
  };
}

/* ---------------- session view ---------------- */

function sessionView({ id, tmuxName }) {
  let disposed = false;
  let term = null;
  let tab = null;
  let chat = null;          // the Chat tab (chat.js)
  let lastTab = null;       // the tmux tab this chat was last seen in, to follow /clear
  let headHtml = "";
  let filesDir = null;      // folder shown in the Files tab
  let showHidden = false;

  const find = () => state.sessions.find((s) => (id ? s.id === id : s.tmux?.name === tmuxName));
  let s = find() || { id, title: "Loading…", tmux: tmuxName ? { name: tmuxName } : null, meta: {} };

  setMain(`${topbar(s.title)}<header class="s-head" id="s-head"></header><div id="s-body" style="flex:1;min-height:0;display:flex;flex-direction:column"></div>`);

  if (id && !find()) {
    api(`/api/sessions/${id}`).then((d) => { if (!disposed) { s = d; renderHead(); pickTab(); } })
      .catch(() => { if (!disposed) { setMain(`${topbar("Not found")}<div class="page"><h1>Session not found</h1><p class="muted">It may have been deleted. <a href="#/">Back to dashboard</a></p></div>`); } });
  }

  /* Plain shells, OpenCode and Gemini have no transcript to show as a chat. */
  function hasChat() {
    if (["opencode", "gemini"].includes(s.agent) || ["opencode", "gemini"].includes(s.tmux?.agent)) return false;
    return !!s.id || ["claude", "codex"].includes(s.tmux?.agent);
  }

  function renderHead(force = false) {
    const el = $("#s-head");
    if (!el) return;
    const live = s.tmux;
    const st = liveStatus(s);
    const tk = s.tokens ? s.tokens.input + s.tokens.output : null;
    const meta = [
      s.cwd && `<span title="${esc(s.cwd)}">${esc(s.cwd.replace(/^.*\/([^/]+\/[^/]+)$/, "…/$1"))}</span>`,
      s.git_branch && `<span>⎇ ${esc(s.git_branch)}</span>`,
      s.agent === "codex" && `<span class="tag">Codex${s.codex_mode ? ` · ${s.codex_mode === "full" ? "Full access" : "Asks before commands"}` : ""}</span>`,
      s.ollama && `<span class="tag" title="Runs on a local model">${esc(s.local_kind || "Ollama")} · ${esc(s.ollama)}</span>`,
      s.models?.length && !s.ollama && `<span>${esc(s.models.join(", "))}</span>`,
      tk != null && `<span>${fmt.tokens(tk)} tokens in/out</span>`,
      s.cost != null && `<span>${fmt.money(s.cost)} API-equivalent</span>`,
      s.updated && `<span class="hide-sm">Updated ${fmt.ago(s.updated)}</span>`,
      live && `<span class="hide-sm">tmux: ${esc(live.name)}</span>`,
    ].filter(Boolean).join("");
    const actions = [];
    if (!live && s.id && !s.pending) {
      actions.push(`<button class="btn small" id="resume" title="Start it again without sending a message">Resume</button>`);
    }
    if (s.id && !s.pending) actions.push(`<button class="btn small" id="fork" title="Start a copy of this conversation with a new ID">Fork</button>`);
    if (s.id) {
      actions.push(`<button class="btn small" id="pin">${s.meta?.pinned ? "Unpin" : "Pin"}</button>`);
      actions.push(`<button class="btn small" id="archive">${s.meta?.archived ? "Unarchive" : "Archive"}</button>`);
      actions.push(`<button class="btn small ghost" id="copy" title="Copy the command to resume this session in any terminal">Copy resume cmd</button>`);
    }
    if (live) actions.push(`<button class="btn small danger" id="kill" title="Close the tmux session (the conversation stays resumable)">Stop</button>`);
    const tabs = [hasChat() && "chat", live && "terminal", folder() && "files", s.id && "notes"].filter(Boolean);
    const st2 = live ? ui.statusBadge(st === "busy" ? "working" : st === "waiting" ? "needs" : "idle", STATUS_TEXT[st] || "Running") : "";
    const html = `<h1>${s.id ? `<button id="rename" title="Rename">${esc(s.title)}</button>` : esc(s.title)}</h1>${st2}
      <div class="tabs" role="tablist">${tabs.map((t) => `<button class="tab" role="tab" data-tab="${t}" aria-selected="${t === tab}">${t[0].toUpperCase() + t.slice(1)}</button>`).join("")}</div>
      <details class="s-more"><summary class="icon-btn" title="Details and actions" aria-label="Details and actions">${ui.icon("more", 18)}</summary>
        <div class="s-menu"><div class="s-meta">${meta}</div>${s.id && state.projects.length
        ? `<label class="field"><span>Project</span><select id="s-project">${projectOptions(s.project_id)}</select></label>` : ""}<div class="s-actions">${actions.join("")}</div></div></details>`;
    if (html === headHtml || (el.querySelector(".s-more")?.open && !force)) return;   // don't close an open menu under the pointer
    headHtml = html;
    el.innerHTML = html;
    const tb = $(".topbar .t");
    if (tb) tb.textContent = s.title;

    el.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
    $("#resume")?.addEventListener("click", () => resume(false));
    $("#fork")?.addEventListener("click", () => resume(true));
    $("#pin")?.addEventListener("click", () => saveMeta({ pinned: !s.meta?.pinned }));
    $("#archive")?.addEventListener("click", () => saveMeta({ archived: !s.meta?.archived }));
    $("#rename")?.addEventListener("click", rename);
    $("#s-project")?.addEventListener("change", async (e) => {
      await moveChat(s.id, +e.target.value);
      s = find() || s;
      renderHead(true);
    });
    $("#copy")?.addEventListener("click", async () => {
      const cmd = s.agent === "codex" ? `cd ${JSON.stringify(s.cwd || ".")} && codex resume ${s.id}`
        : `cd ${JSON.stringify(s.cwd || ".")} && claude --resume ${s.id}`;
      if (!(await copyText(cmd))) prompt("Copy this command:", cmd); else toast("Copied");
    });
    $("#kill")?.addEventListener("click", async () => {
      if (!(await ui.confirm(`Stop this tmux session? ${agentName(s)} will exit, but you can resume the conversation later.`, { title: "Stop session", confirmLabel: "Stop", danger: true }))) return;
      await api(`/api/tmux/${live.name}/kill`, { method: "POST" }).catch((e) => toast(e.message));
      term?.dispose(); term = null;
      $(".s-more")?.removeAttribute("open");
      await loadSessions();
      chat?.reload();
    });
  }

  function folder() { return s.cwd || s.tmux?.cwd || ""; }
  /* While a question waits in the chat, the terminal only shows a spinner; say so. */
  function askNote() { const el = $("#ask-note"); if (el) el.hidden = !s.tmux?.asking; }

  /* Upload into the session folder and put @file references into Claude's prompt (not sent). */
  async function attach(fileList) {
    if (!folder()) return toast("This session has no folder");
    const done = await uploadAll(fileList, folder());
    if (!done.length) return;
    if (s.tmux && tab === "terminal") {
      const text = done.map((d) => mention(d.path, folder())).join(" ") + " ";
      await api(`/api/tmux/${s.tmux.name}/send`, { method: "POST", body: { text, enter: false } }).catch((e) => toast(e.message));
      term?.focus();
    }
    if (tab === "files") loadFiles();
  }

  async function saveMeta(fields) {
    try {
      const m = await api(`/api/sessions/${s.id}/meta`, { method: "PATCH", body: fields });
      s.meta = { name: m.name, pinned: !!m.pinned, archived: !!m.archived, notes: m.notes };
      if (fields.name !== undefined) s.title = m.name || s.ai_title || s.first_prompt || s.title;
      renderHead(true);
      loadSessions();
    } catch (e) { toast(e.message); }
  }

  function rename() {
    const name = prompt("Session name (leave empty to use the AI title):", s.meta?.name || s.title);
    if (name === null) return;
    saveMeta({ name: name.trim() });
  }

  async function resume(fork) {
    try {
      const r = await api(`/api/sessions/${s.id}/resume`, { method: "POST", body: { fork } });
      toast(fork ? "Forked into a new session" : r.already_running ? "Already running" : "Resumed in tmux");
      await loadSessions();
      if (fork) {
        // The fork gets a new ID once Claude writes its log; open it by tmux name until then.
        location.hash = `#/t/${r.name}`;
      } else {
        s = find() || s;
        $(".s-more")?.removeAttribute("open");
        renderHead(true);
        chat?.reload();
      }
    } catch (e) { toast(e.message); }
  }

  function pickTab() {
    const want = state.sessionTab[id || tmuxName];
    if (want && (want !== "terminal" || s.tmux)) return showTab(want);
    showTab(hasChat() ? "chat" : s.tmux ? "terminal" : "notes");
  }

  function showTab(name) {
    if (name === tab && $("#s-body").childElementCount) return;
    tab = name;
    state.sessionTab[id || tmuxName] = name;
    if (name !== "chat" && chat) { chat.dispose(); chat = null; }
    if (name !== "terminal" && term) { term.dispose(); term = null; }
    renderHead(true);
    const body = $("#s-body");
    if (name === "terminal") {
      body.innerHTML = `<div class="notice ask-note" id="ask-note" hidden><span>${esc(agentName(s))} has a question for you in the chat.</span>
        <span><button class="btn small ghost" id="ask-here">Show it here</button> <button class="btn small primary" id="ask-chat">Open the chat</button></span></div><div class="term-wrap"><div class="term" id="term"></div>
        <div class="keybar" aria-label="Keys">${KEYS.map(([l, , t]) => `<button data-key="${esc(l)}" title="${esc(t || l)}">${esc(l)}</button>`).join("")}
          <button data-key="attach" title="Upload files to the session folder and mention them in the prompt">+ Attach</button>
          <button data-key="compose" title="Type or paste a longer message">✎ Type</button></div>
        <input type="file" id="attach-input" multiple hidden>
        <form class="compose" id="compose" hidden><textarea id="compose-text" rows="1" placeholder="Message to send to the session (Enter sends, Shift+Enter for a new line)"></textarea>
          <button class="btn primary" type="submit">Send</button></form></div>`;
      askNote();
      $("#ask-chat").addEventListener("click", () => showTab("chat"));
      $("#ask-here").addEventListener("click", async () => {
        try {
          const d = await api(`/api/chat?${new URLSearchParams({ name: s.tmux.name, limit: 20 })}`);
          for (const a of d.asks) if (a.kind === "question") await api(`/api/chat/asks/${a.id}`, { method: "POST", body: { terminal: true } });
          $("#ask-note").hidden = true;
          term?.focus();
        } catch (e) { toast(e.message); }
      });
      term = new TermClient($("#term"), s.tmux.name, () => { s.tmux = null; loadSessions(); });
      body.querySelector(".keybar").addEventListener("click", (e) => {
        const b = e.target.closest("[data-key]");
        if (!b) return;
        if (b.dataset.key === "attach") { $("#attach-input").click(); return; }
        if (b.dataset.key === "compose") {
          const f = $("#compose"); f.hidden = !f.hidden; if (!f.hidden) $("#compose-text").focus(); term.fit(); return;
        }
        const k = KEYS.find(([l]) => l === b.dataset.key);
        term.send(k[1]);
        term.focus();
      });
      $("#attach-input").addEventListener("change", (e) => { const f = e.target.files; if (f.length) attach(f); e.target.value = ""; });
      const ta = $("#compose-text");
      ta.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#compose").requestSubmit(); } });
      ta.addEventListener("input", () => { ta.style.height = "auto"; ta.style.height = Math.min(160, ta.scrollHeight) + "px"; });
      $("#compose").addEventListener("submit", async (e) => {
        e.preventDefault();
        const text = ta.value;
        if (!text.trim()) return;
        try {
          await api(`/api/tmux/${s.tmux.name}/send`, { method: "POST", body: { text, enter: true } });
          ta.value = ""; ta.style.height = "auto";
        } catch (err) { toast(err.message); }
      });
    } else if (name === "chat") {
      body.innerHTML = `<div class="pc-root" id="chat-root"></div>`;
      chat = window.sidus.sessionChat($("#chat-root"), { sid: id, name: tmuxName, agent: s.agent || "claude", nick: agentName(s),
        openTerminal: () => (s.tmux ? showTab("terminal") : toast("This chat isn't running")) });
    } else if (name === "files") {
      if (!filesDir) filesDir = folder();
      body.innerHTML = `<div class="scroll" id="files-scroll"><div class="files">
        <div class="files-bar"><div class="files-path" id="files-path"></div>
          <label class="dim files-hidden"><input type="checkbox" id="files-hidden" ${showHidden ? "checked" : ""}> Hidden</label>
          <button class="btn small" id="files-refresh" title="Refresh">Refresh</button>
          <button class="btn primary small" id="files-upload">Upload</button>
          <input type="file" id="files-input" multiple hidden></div>
        <div class="dropzone" id="dropzone">Drop files anywhere here to upload them to this folder</div>
        <div id="files-list"><p class="muted">Loading…</p></div></div></div>`;
      $("#files-upload").addEventListener("click", () => $("#files-input").click());
      $("#files-input").addEventListener("change", async (e) => {
        const f = e.target.files; if (!f.length) return;
        await uploadAll(f, filesDir); e.target.value = ""; loadFiles();
      });
      $("#files-refresh").addEventListener("click", loadFiles);
      $("#files-hidden").addEventListener("change", (e) => { showHidden = e.target.checked; loadFiles(); });
      loadFiles();
    } else if (name === "notes") {
      body.innerHTML = `<div class="scroll"><div class="notes"><label for="notes" class="dim">Private notes for this session (saved in Sidus, not sent to Claude)</label>
        <textarea id="notes" placeholder="What was this for? What's left to do?">${esc(s.meta?.notes || "")}</textarea>
        <div><button class="btn primary small" id="save-notes">Save notes</button></div></div></div>`;
      $("#save-notes").addEventListener("click", async () => { await saveMeta({ notes: $("#notes").value }); toast("Notes saved"); });
    }
  }

  async function loadFiles() {
    const el = $("#files-list");
    if (!el) return;
    let d;
    try { d = await api(`/api/files?path=${encodeURIComponent(filesDir)}`); }
    catch (e) { el.innerHTML = `<p class="muted">${esc(e.message)}</p>`; return; }
    if (disposed || !$("#files-list")) return;
    filesDir = d.path;
    const root = folder();
    const rel = d.path === root ? "" : d.path.startsWith(root + "/") ? d.path.slice(root.length + 1) : null;
    $("#files-path").innerHTML = (d.parent ? `<button class="btn small ghost" data-go="${esc(d.parent)}" title="Up one folder">↑ Up</button>` : "")
      + `<span title="${esc(d.path)}">${rel === null ? esc(d.path) : rel === "" ? "Session folder" : `Session folder / ${esc(rel)}`}</span>`
      + (rel !== "" ? ` <button class="btn small ghost" data-go="${esc(root)}">Back to session folder</button>` : "");
    const entries = d.entries.filter((e) => showHidden || !e.name.startsWith("."));
    const href = (e, inline) => `/api/files/download?path=${encodeURIComponent(d.path + "/" + e.name)}${inline ? "&inline=true" : ""}`;
    const canMention = !!s.tmux;
    el.innerHTML = entries.length ? `<table class="file-list"><thead><tr><th>Name</th><th class="hide-sm">Modified</th><th>Size</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>
      ${entries.map((e) => `<tr>
        <td class="fname">${e.dir ? `<button class="linkish" data-go="${esc(d.path + "/" + e.name)}"><span class="ficon">▸</span>${esc(e.name)}/</button>`
          : `<a href="${href(e, true)}" target="_blank" rel="noopener">${esc(e.name)}</a>`}</td>
        <td class="dim hide-sm">${fmt.ago(e.mtime)}</td><td class="dim">${e.dir ? "" : fmt.size(e.size)}</td>
        <td class="factions">${e.dir ? "" : `<a class="btn small ghost" href="${href(e)}" download title="Download">Download</a>`}
          ${canMention ? `<button class="btn small ghost" data-mention="${esc(d.path + "/" + e.name)}" title="Type a reference to this into Claude's prompt">@ Mention</button>` : ""}</td></tr>`).join("")}
      </tbody></table>${d.truncated ? `<p class="muted">Showing the first 2000 items.</p>` : ""}`
      : `<p class="muted">This folder is empty${!showHidden && d.entries.length ? " (hidden files not shown)" : ""}.</p>`;
    $("#files-scroll").querySelectorAll("[data-go]").forEach((b) => b.addEventListener("click", () => { filesDir = b.dataset.go; loadFiles(); }));
    el.querySelectorAll("[data-mention]").forEach((b) => b.addEventListener("click", async () => {
      await api(`/api/tmux/${s.tmux.name}/send`, { method: "POST", body: { text: mention(b.dataset.mention, root) + " ", enter: false } })
        .then(() => toast("Added to the prompt. Open the Terminal tab to finish your message.")).catch((e) => toast(e.message));
    }));
  }

  // Drag and drop: Files tab uploads to the shown folder; elsewhere to the session folder (+ mention in the terminal).
  const sbody = $("#s-body");
  let dragDepth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  sbody.addEventListener("dragenter", (e) => { if (!hasFiles(e) || !folder() || tab === "chat") return; e.preventDefault(); dragDepth++; sbody.classList.add("dragging"); });
  sbody.addEventListener("dragover", (e) => { if (hasFiles(e) && folder()) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; } });
  sbody.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; sbody.classList.remove("dragging"); } });
  sbody.addEventListener("drop", async (e) => {
    if (!hasFiles(e) || !folder()) return;
    e.preventDefault(); dragDepth = 0; sbody.classList.remove("dragging");
    if (tab === "chat") return;   // the chat's message box takes these
    const f = e.dataTransfer.files;
    if (!f.length) return;
    if (tab === "files") { await uploadAll(f, filesDir); loadFiles(); } else attach(f);
  });

  renderHead();
  if (find()) pickTab();

  return {
    onSessions() {
      // /clear and /resume inside Claude give the same tab a new conversation; follow it there.
      const moved = id && lastTab && state.sessions.find((x) => x.tmux?.name === lastTab.name && x.tmux.created === lastTab.created);
      if (moved?.id && moved.id !== id) { location.replace(`#/s/${moved.id}`); return; }
      const fresh = find();
      if (!fresh) return;
      const wasLive = !!s.tmux;
      s = fresh;
      renderHead();
      if (wasLive !== !!s.tmux) {
        if (!s.tmux && tab === "terminal") showTab(hasChat() ? "chat" : "notes");
      } else if (!tab) pickTab();
      lastTab = s.tmux ? { name: s.tmux.name, created: s.tmux.created } : null;
      askNote();
    },
    onTheme() { term?.applyTheme(); },
    dispose() { disposed = true; chat?.dispose(); term?.dispose(); },
  };
}

/* ---------------- terminal ---------------- */

const KEYS = [
  ["Esc", "\x1b", "Escape (interrupt Claude)"], ["Tab", "\t"], ["⇧Tab", "\x1b[Z", "Shift+Tab (switch mode)"],
  ["↑", "\x1b[A"], ["↓", "\x1b[B"], ["←", "\x1b[D"], ["→", "\x1b[C"], ["⏎", "\r", "Enter"],
  ["^C", "\x03", "Ctrl+C"], ["^D", "\x04", "Ctrl+D"], ["^R", "\x12", "Ctrl+R"], ["^O", "\x0f", "Ctrl+O (transcript)"],
  ["PgUp", "\x1b[5~"], ["PgDn", "\x1b[6~"], ["y", "y"], ["n", "n"], ["1", "1"], ["2", "2"], ["3", "3"],
];

const TERM_THEME = {
  background: "#14161b", foreground: "#d8dae0", cursor: "#d8dae0", cursorAccent: "#14161b",
  selectionBackground: "#3b4252", black: "#1c1f26", brightBlack: "#5c6370", red: "#e06c75", brightRed: "#ef8891",
  green: "#98c379", brightGreen: "#b5e090", yellow: "#e5c07b", brightYellow: "#f0d197", blue: "#61afef",
  brightBlue: "#8cc5f5", magenta: "#c678dd", brightMagenta: "#d79ae8", cyan: "#56b6c2", brightCyan: "#7fd0db",
  white: "#d8dae0", brightWhite: "#ffffff",
};

class TermClient {
  constructor(el, name, onGone) {
    this.el = el;
    this.name = name;
    this.onGone = onGone;
    this.retry = 0;
    this.closed = false;
    const small = innerWidth < 600;
    this.term = new Terminal({
      fontFamily: '"JetBrains Mono", "SF Mono", Menlo, Consolas, "DejaVu Sans Mono", monospace',
      fontSize: small ? 11 : 13.5, lineHeight: 1.12, cursorBlink: true, scrollback: 5000,
      allowProposedApi: true, theme: TERM_THEME, macOptionIsMeta: true,
    });
    this.fitAddon = new FitAddon.FitAddon();
    this.term.loadAddon(this.fitAddon);
    this.term.loadAddon(new WebLinksAddon.WebLinksAddon());
    this.term.open(el);
    this.enc = new TextEncoder();
    // Copying out of the terminal. Dragging selects inside tmux (mouse mode), and tmux sends the selection as an
    // OSC 52 sequence; programs like Claude Code's /copy do the same. Put it on this device's clipboard.
    this.term.parser.registerOscHandler(52, (data) => {
      const b64 = data.slice(data.indexOf(";") + 1);
      if (!b64 || b64 === "?") return true;  // a read request; never hand the clipboard to the remote side
      try {
        const text = new TextDecoder().decode(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)));
        if (text) copyWithToast(text, `Copied ${text.length} character${text.length === 1 ? "" : "s"}`);
      } catch { /* not base64 */ }
      return true;
    });
    // Shift+drag selects in the browser instead of tmux; Ctrl+Shift+C (or Cmd+C) copies that selection.
    this.term.attachCustomKeyEventHandler((e) => {
      const combo = e.type === "keydown" && e.key.toLowerCase() === "c" &&
        ((e.ctrlKey && e.shiftKey) || (e.metaKey && !e.ctrlKey));
      if (combo && this.term.hasSelection()) {
        copyWithToast(this.term.getSelection(), "Copied");
        e.preventDefault();
        return false;
      }
      return true;
    });
    this.term.onData((d) => this.send(d));
    this.term.onBinary((d) => this.sendBytes(Uint8Array.from(d, (c) => c.charCodeAt(0))));
    this.term.onResize(({ cols, rows }) => this.ctl({ type: "resize", cols, rows }));
    this.ro = new ResizeObserver(() => this.fit());
    this.ro.observe(el);
    this.fit();
    this.connect();
    if (!small) this.term.focus();
  }
  applyTheme() { this.term.options.theme = TERM_THEME; }
  fit() { try { this.fitAddon.fit(); } catch {} }
  focus() { this.term.focus(); }
  overlay(html) {
    let o = this.el.parentElement.querySelector(".term-overlay");
    if (!html) { o?.remove(); return; }
    if (!o) { o = document.createElement("div"); o.className = "term-overlay"; this.el.parentElement.appendChild(o); }
    o.innerHTML = `<div class="box">${html}</div>`;
  }
  connect() {
    if (this.closed) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const { cols, rows } = this.term;
    const ws = new WebSocket(`${proto}://${location.host}/ws/term/${encodeURIComponent(this.name)}?cols=${cols}&rows=${rows}`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onopen = () => { this.retry = 0; this.overlay(null); this.term.reset(); this.fit(); this.ctl({ type: "resize", cols: this.term.cols, rows: this.term.rows }); };
    ws.onmessage = (e) => {
      if (typeof e.data === "string") {
        try { if (JSON.parse(e.data).type === "gone") { this.gone = true; } } catch {}
        return;
      }
      this.term.write(new Uint8Array(e.data));
    };
    ws.onclose = (e) => {
      if (this.closed) return;
      if (this.gone) {
        this.overlay(`<b>This tmux session has ended.</b><span>The conversation is saved; use Resume to pick it back up.</span>`);
        this.onGone?.();
        return;
      }
      if (e.code === 4401) { showLogin(); return; }
      this.retry++;
      const wait = Math.min(10000, 500 * 2 ** this.retry);
      // A clean close with no error usually means the session exited.
      if (e.code === 1000 && this.retry > 2) {
        this.overlay(`<b>Session closed.</b><button class="btn small" id="term-reconnect">Reconnect</button>`);
        this.el.parentElement.querySelector("#term-reconnect")?.addEventListener("click", () => { this.retry = 0; this.connect(); });
        this.onGone?.();
        return;
      }
      this.overlay(`<b>Disconnected</b><span>Reconnecting…</span>`);
      this.timer = setTimeout(() => this.connect(), wait);
    };
  }
  send(str) { this.sendBytes(this.enc.encode(str)); }
  sendBytes(bytes) { if (this.ws?.readyState === 1) this.ws.send(bytes); }
  ctl(obj) { if (this.ws?.readyState === 1) this.ws.send(JSON.stringify(obj)); }
  dispose() {
    this.closed = true;
    clearTimeout(this.timer);
    this.ro.disconnect();
    try { this.ws?.close(); } catch {}
    this.term.dispose();
  }
}

/* ---------------- new session dialog ---------------- */

async function openNewSession() {
  toggleSide(false);
  const dlg = $("#dialog");
  const recent = [...new Set(state.sessions.map((s) => s.cwd).filter(Boolean))].slice(0, 8);
  let cwd = recent[0] || state.me?.workspaces?.[0] || "";
  const avail = { codex: null, ollama: null };  // filled in below
  dlg.innerHTML = `<form method="dialog" id="new-form">
    <h2>New session</h2>
    ${state.projects.length ? `<label class="field"><span>Project</span><select id="nf-project">${projectOptions()}</select></label>
    <p class="hint" id="nf-project-note" hidden>Project instructions only apply to Claude Code.</p>` : ""}
    <div class="field"><span>Folder</span>
      ${recent.length ? `<div class="chips">${recent.map((p) => `<button type="button" class="chip" data-cwd="${esc(p)}" title="${esc(p)}">${esc(p.split("/").pop() || p)}</button>`).join("")}</div>` : ""}
      <div class="picker"><div class="picker-path"><button type="button" class="btn small ghost" id="pk-up" aria-label="Up one folder" title="Up one folder">${ui.icon("arrow-up", 16)}</button><span id="pk-path"></span></div>
      <div class="picker-list" id="pk-list"></div></div>
      <details class="clone" id="cl"><summary>Clone from GitHub</summary>
        <input type="text" id="cl-q" placeholder="Search your repos, or paste owner/name" autocomplete="off" spellcheck="false" aria-label="Repo">
        <div class="picker-list" id="cl-list"></div>
        <p class="hint" id="cl-note"></p></details></div>
    <div class="field"><span>Name <small>(optional)</small></span><input type="text" id="nf-label" maxlength="60" placeholder="e.g. Fix login bug"></div>
    <fieldset class="field agent-pick"><legend>Agent</legend>
      <label class="seg"><input type="radio" name="nf-agent" value="claude" checked><span>Claude Code</span></label>
      <label class="seg"><input type="radio" name="nf-agent" value="codex"><span>Codex</span></label>
      <label class="seg"><input type="radio" name="nf-agent" value="shell"><span>Plain shell</span></label>
    </fieldset>
    <p class="hint" id="nf-agent-note"></p>
    <div class="row2" id="nf-opts">
      <label class="field"><span>Model</span><select id="nf-model"></select></label>
      <label class="field" id="nf-perm-wrap"><span>Permission mode</span><select id="nf-perm"><option value="">Default</option><option value="acceptEdits">Accept edits</option><option value="plan">Plan</option><option value="auto">Auto</option><option value="bypassPermissions">Bypass permissions</option></select></label>
      <label class="field" id="nf-mode-wrap" hidden><span>Commands</span><select id="nf-mode">
        <option value="ask">Ask before commands</option><option value="full">Full access, don't ask</option></select></label>
    </div>
    <p class="hint" id="nf-mode-note" hidden></p>
    <p class="error" id="nf-err"></p>
    <div class="dialog-actions"><button type="button" class="btn" id="nf-cancel">Cancel</button><button class="btn primary" id="nf-go" type="submit">Start session</button></div>
  </form>`;
  dlg.showModal();

  const agent = () => dlg.querySelector("[name=nf-agent]:checked").value;
  const MODE_NOTES = {
    ask: "Codex's sandbox can't run inside Docker, so each command first fails there and Codex then asks you to run it for real.",
    full: "Codex runs commands without asking. The container is the only boundary.",
  };

  function ollamaOptions() {
    const servers = (avail.ollama || []).filter((sv) => sv.ok && sv.models.length);
    return servers.map((sv) => `<optgroup label="${sv.kind === "llamacpp" ? "llama.cpp" : "Ollama"} · ${esc(sv.name)}">${sv.models.map((m) =>
      `<option value="ollama:${esc(sv.id)}:${esc(m.name)}">${esc(m.name)}${m.size ? ` (${esc(m.size)})` : ""}</option>`).join("")}</optgroup>`).join("");
  }

  const project = () => state.projects.find((p) => p.id === +($("#nf-project")?.value || 0));
  function syncAgent() {
    const a = agent();
    if ($("#nf-project-note")) $("#nf-project-note").hidden = a === "claude" || !project()?.instructions;
    const x = avail.codex;
    $("#nf-opts").hidden = a === "shell";
    $("#nf-perm-wrap").hidden = a !== "claude";
    $("#nf-mode-wrap").hidden = a !== "codex";
    $("#nf-mode-note").hidden = a !== "codex";
    $("#nf-mode-note").textContent = MODE_NOTES[$("#nf-mode").value];
    const keep = $("#nf-model").value;
    const own = a === "codex"
      ? (x?.linked ? `<option value="">Default (ChatGPT)</option>` : "")
      : `<option value="">Default</option><option value="opus">Opus</option><option value="sonnet">Sonnet</option><option value="haiku">Haiku</option>`;
    $("#nf-model").innerHTML = own + ollamaOptions();
    if ([...$("#nf-model").options].some((o) => o.value === keep)) $("#nf-model").value = keep;
    let note = "";
    if (a === "codex") {
      if (!x) note = "Checking Codex…";
      else if (!x.installed) note = `Codex isn't installed yet. <a href="#/settings">Link ChatGPT in Settings</a>.`;
      else if (!x.linked && !$("#nf-model").options.length) note = `Sign in with ChatGPT in <a href="#/settings">Settings</a>, or add a local model server (Ollama or llama.cpp) to use Codex with a local model.`;
      else if (!x.linked) note = "Not signed in to ChatGPT, so Codex can only use local models.";
    }
    if (avail.ollama === null && a !== "shell") note += `${note ? " " : ""}Looking for local models…`;
    $("#nf-agent-note").innerHTML = note;
    $("#nf-go").disabled = a === "codex" && (!x?.installed || !$("#nf-model").options.length);
  }
  dlg.querySelectorAll("[name=nf-agent]").forEach((r) => r.addEventListener("change", syncAgent));
  $("#nf-mode").addEventListener("change", syncAgent);
  $("#nf-project")?.addEventListener("change", () => { syncAgent(); if (project()?.folder) browse(project().folder); });
  $("#nf-agent-note").addEventListener("click", (e) => { if (e.target.closest("a")) dlg.close(); });
  syncAgent();
  api("/api/providers/codex").then((x) => { avail.codex = x; syncAgent(); }).catch(() => { avail.codex = { installed: false }; syncAgent(); });
  api("/api/providers/ollama").then((o) => { avail.ollama = o.servers; syncAgent(); }).catch(() => { avail.ollama = []; syncAgent(); });

  // Clone from GitHub: lists the linked account's repos; any owner/name can be typed in.
  const clone = { repos: null, note: "", busy: false };
  const REPO_RE = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com[/:]|git@github\.com:)?([A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9._-]+?)(?:\.git)?\/?$/;
  function renderClone() {
    const q = $("#cl-q").value.trim();
    const typed = q.match(REPO_RE)?.[1];
    const list = (clone.repos || []).filter((r) => !q || r.full_name.toLowerCase().includes(q.toLowerCase())).slice(0, 50);
    const rows = list.map((r) => `<button type="button" data-repo="${esc(r.full_name)}" title="${esc(r.description)}">${esc(r.full_name)}${r.private ? ` <small class="dim">private</small>` : ""}</button>`);
    if (typed && !list.some((r) => r.full_name.toLowerCase() === typed.toLowerCase())) {
      rows.unshift(`<button type="button" data-repo="${esc(typed)}">Clone <b>${esc(typed)}</b></button>`);
    }
    $("#cl-list").innerHTML = rows.join("") || (clone.repos === null ? "" : `<div class="empty">No matching repos</div>`);
    $("#cl-note").innerHTML = clone.note || (cwd ? `Clones into <code>${esc(cwd)}</code>, the folder selected above.` : "Pick a folder above first.");
  }
  $("#cl").addEventListener("toggle", async () => {
    if (!$("#cl").open || clone.repos !== null) return renderClone();
    clone.note = "Loading your repos…";
    renderClone();
    try { clone.repos = (await api("/api/providers/github/repos")).repos; clone.note = ""; }
    catch { clone.repos = []; clone.note = `<a href="#/settings">Link GitHub in Settings</a> to see your repos and clone private ones. Public repos work by name.`; }
    renderClone();
    $("#cl-q").focus();
  });
  $("#cl-q").addEventListener("input", renderClone);
  $("#cl-note").addEventListener("click", (e) => { if (e.target.closest("a")) dlg.close(); });
  $("#cl-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-repo]");
    if (!b || clone.busy) return;
    if (!cwd) { $("#nf-err").textContent = "Pick a folder to clone into."; return; }
    clone.busy = true;
    $("#nf-go").disabled = true;
    $("#nf-err").textContent = "";
    clone.note = `Cloning ${esc(b.dataset.repo)}…`;
    renderClone();
    try {
      const r = await api("/api/providers/github/clone", { method: "POST", body: { repo: b.dataset.repo, parent: cwd } });
      toast(`Cloned ${r.repo}`);
      clone.note = "";
      $("#cl").open = false;
      if (!$("#nf-label").value) $("#nf-label").value = r.repo.split("/").pop();
      await browse(r.path);
    } catch (err) {
      clone.note = "";
      $("#nf-err").textContent = err.message;
      renderClone();
    } finally { clone.busy = false; syncAgent(); }
  });

  async function browse(path) {
    try {
      const d = await api("/api/dirs?path=" + encodeURIComponent(path || ""));
      if (d.path) cwd = d.path;
      if ($("#cl").open) renderClone();
      $("#pk-path").textContent = d.path ? "‎" + d.path : "Workspaces";
      $("#pk-up").disabled = !d.parent && !d.path;
      $("#pk-up").onclick = () => browse(d.parent || "");
      $("#pk-list").innerHTML = d.dirs.map((x) => `<button type="button" data-path="${esc(x.path)}">${esc(x.name)}</button>`).join("") || `<div class="empty">No subfolders</div>`;
    } catch (e) {
      $("#nf-err").textContent = e.message;
      if (path) browse("");
    }
  }
  $("#pk-list").addEventListener("click", (e) => { const b = e.target.closest("[data-path]"); if (b) browse(b.dataset.path); });
  dlg.querySelectorAll("[data-cwd]").forEach((b) => b.addEventListener("click", () => browse(b.dataset.cwd)));
  $("#nf-cancel").addEventListener("click", () => dlg.close());
  browse(cwd);

  $("#new-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!cwd) { $("#nf-err").textContent = "Pick a folder."; return; }
    const a = agent();
    const model = $("#nf-model").value;
    const body = { cwd, project_id: project()?.id ?? null, label: $("#nf-label").value, shell: a === "shell", agent: a === "codex" ? "codex" : "claude" };
    if (model.startsWith("ollama:")) {
      const [, server, ...rest] = model.split(":");
      Object.assign(body, { ollama_server: server, ollama_model: rest.join(":") });
    } else body.model = model;
    if (a === "claude") body.permission_mode = $("#nf-perm").value;
    if (a === "codex") body.codex_mode = $("#nf-mode").value;
    $("#nf-go").disabled = true;
    try {
      const r = await api("/api/tmux/new", { method: "POST", body });
      dlg.close();
      await loadSessions();
      location.hash = r.claude_id ? `#/s/${r.claude_id}` : `#/t/${r.name}`;
    } catch (err) {
      $("#nf-err").textContent = err.message;
      $("#nf-go").disabled = false;
    }
  });
}

/* ---------------- scheduled tasks ---------------- */

const RUN_TEXT = { sent: "Sent", started: "Started", skipped: "Skipped", missed: "Missed", error: "Failed" };
const SESSION_TEXT = { busy: "Working", waiting: "Needs you", idle: "Ready", shell: "Agent exited", stopped: "Not running" };
const DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "");

function schedulesView() {
  setMain(`${topbar("Scheduled")}<div class="scroll"><div class="page" id="sched">
    <div class="page-head"><h1>Scheduled tasks</h1><button class="btn primary" id="sched-new">+ New task</button></div>
    <p class="muted">Each task has its own session and sends it a prompt on a schedule. If the session is still working, that run is skipped; if it was stopped, it starts again and picks up the same conversation. Tasks run unattended: Claude Code with bypass permissions, Codex with full access.</p>
    <div id="sched-list"><p class="muted">Loading…</p></div></div></div>`);
  let disposed = false;
  let tasks = [];
  let tz = "";

  function runLine(r) {
    return `<span class="run-${esc(r.result)}">${esc(RUN_TEXT[r.result] || r.result)}</span> <span class="muted">${esc(fmt.ago(r.at))}${r.detail ? ` · ${esc(r.detail)}` : ""}</span>`;
  }

  function card(t) {
    const s = t.session;
    const href = s.claude_id ? `#/s/${encodeURIComponent(s.claude_id)}` : s.name ? `#/t/${encodeURIComponent(s.name)}` : "";
    return `<section class="card task" data-id="${esc(t.id)}">
      <div class="task-head">
        <h2><span>${esc(t.name)}</span></h2>
        <label class="switch" title="${t.enabled ? "On" : "Off"}"><input type="checkbox" data-ta="toggle"${t.enabled ? " checked" : ""} aria-label="Run ${esc(t.name)} on schedule"><span></span></label>
      </div>
      <p class="task-when"><b>${esc(t.summary)}</b>${t.enabled && t.next_run_text ? ` <span class="muted">· next ${esc(t.next_run_text)}${tz ? ` ${esc(tz)}` : ""}</span>` : t.enabled ? "" : ` <span class="muted">· off</span>`}</p>
      <p class="task-meta muted"><span class="tag">${t.agent === "codex" ? "Codex" : "Claude"}${t.ollama_model ? ` · ${esc(t.ollama_model)}` : t.model ? ` · ${esc(t.model)}` : ""}</span>
        <span title="${esc(t.cwd)}">${esc(t.cwd.replace(/^.*\/([^/]+\/[^/]+)$/, "…/$1"))}</span></p>
      <blockquote class="task-prompt">${esc(t.prompt.length > 240 ? t.prompt.slice(0, 240) + "…" : t.prompt)}</blockquote>
      <p class="task-session"><span class="dot ${s.state === "busy" ? "busy" : s.state === "idle" ? "idle" : "shell"}"></span>
        ${esc(SESSION_TEXT[s.state] || s.state)}${href ? ` · <a href="${href}">Open session</a>` : ""}</p>
      ${t.runs.length ? `<details class="task-runs"><summary>Last run: ${runLine(t.runs[0])}</summary><ul>${t.runs.map((r) => `<li>${esc(when(r.at))} · ${runLine(r)}</li>`).join("")}</ul></details>`
        : `<p class="muted">Hasn't run yet.</p>`}
      <div class="form-actions"><button class="btn small" data-ta="run">Run now</button><button class="btn small ghost" data-ta="edit">Edit</button>
        <button class="btn small ghost" data-ta="delete">Delete</button></div>
    </section>`;
  }

  function render() {
    if (disposed) return;
    $("#sched-list").innerHTML = tasks.length ? `<div class="task-grid">${tasks.map(card).join("")}</div>`
      : ui.emptyState({ title: "No scheduled tasks yet.", body: "A scheduled task sends its own chat a prompt on a timer, like a nightly test run.", action: ui.button({ label: "Create one", variant: "primary", id: "sched-first" }) });
  }

  async function load() {
    try { const r = await api("/api/schedules"); tasks = r.tasks; tz = r.timezone || ""; state.serverTz = tz; render(); }
    catch (ex) { if (!disposed) $("#sched-list").innerHTML = `<p class="error">${esc(ex.message)}</p>`; }
  }

  const replace = (t) => { tasks = tasks.map((x) => (x.id === t.id ? t : x)); render(); };

  $("#sched").addEventListener("click", async (e) => {
    if (e.target.closest("#sched-new, #sched-first")) { e.preventDefault(); return openTaskDialog(null, load); }
    const b = e.target.closest("button[data-ta]");
    if (!b) return;
    const t = tasks.find((x) => x.id === b.closest("[data-id]").dataset.id);
    try {
      if (b.dataset.ta === "run") {
        b.disabled = true;
        const r = await api(`/api/schedules/${t.id}/run`, { method: "POST" });
        toast(`${t.name}: ${RUN_TEXT[r.run.result] || r.run.result}${r.run.detail ? ` · ${r.run.detail}` : ""}`);
        replace(r.task);
        loadSessions();
      } else if (b.dataset.ta === "edit") openTaskDialog(t, load);
      else if (b.dataset.ta === "delete") {
        if (!(await ui.confirm(`Delete "${t.name}"? Its session and conversation stay.`, { title: "Delete scheduled task", confirmLabel: "Delete", danger: true }))) return;
        await api(`/api/schedules/${t.id}`, { method: "DELETE" });
        tasks = tasks.filter((x) => x.id !== t.id);
        render();
      }
    } catch (ex) { toast(ex.message, 6000); b.disabled = false; }
  });
  $("#sched").addEventListener("change", async (e) => {
    const box = e.target.closest("input[data-ta=toggle]");
    if (!box) return;
    const id = box.closest("[data-id]").dataset.id;
    try { replace(await api(`/api/schedules/${id}/enabled`, { method: "POST", body: { enabled: box.checked } })); }
    catch (ex) { toast(ex.message, 6000); box.checked = !box.checked; }
  });

  load();
  const timer = setInterval(() => !document.hidden && !$("#dialog").open && load(), 10000);
  return { dispose() { disposed = true; clearInterval(timer); } };
}

/* Create (task = null) or edit a scheduled task. Calls done() after saving. */
function openTaskDialog(task, done) {
  const dlg = $("#dialog");
  const t = task || { name: "", cwd: state.sessions.find((s) => s.cwd)?.cwd || state.me?.workspaces?.[0] || "", agent: "claude",
    model: "", ollama_server: "", ollama_model: "", prompt: "", enabled: true, schedule: { type: "daily", time: "09:00" } };
  const sc = t.schedule;
  const folders = [...new Set([...(state.me?.workspaces || []), ...state.sessions.map((s) => s.cwd).filter(Boolean)])].slice(0, 30);
  const soon = new Date(Date.now() + 3600e3);
  soon.setMinutes(0, 0, 0);
  const localIso = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  dlg.innerHTML = `<form method="dialog" id="task-form">
    <h2>${task ? "Edit task" : "New scheduled task"}</h2>
    <label class="field"><span>Name</span><input type="text" id="tf-name" maxlength="60" required placeholder="e.g. Nightly test run" value="${esc(t.name)}"></label>
    <label class="field"><span>Folder</span><input type="text" id="tf-cwd" list="tf-folders" required spellcheck="false" value="${esc(t.cwd)}">
      <datalist id="tf-folders">${folders.map((f) => `<option value="${esc(f)}">`).join("")}</datalist></label>
    <fieldset class="field agent-pick"><legend>Agent</legend>
      <label class="seg"><input type="radio" name="tf-agent" value="claude"${t.agent === "codex" ? "" : " checked"}><span>Claude Code</span></label>
      <label class="seg"><input type="radio" name="tf-agent" value="codex"${t.agent === "codex" ? " checked" : ""}><span>Codex</span></label>
    </fieldset>
    <label class="field"><span>Model</span><select id="tf-model"></select></label>
    <label class="field"><span>Prompt <small>(sent on every run)</small></span><textarea id="tf-prompt" rows="5" required placeholder="e.g. Pull the latest main, run the test suite, and fix anything that fails.">${esc(t.prompt)}</textarea></label>
    <div class="row2">
      <label class="field"><span>Repeat</span><select id="tf-type">
        ${[["once", "Once"], ["hourly", "Every hour"], ["daily", "Every day"], ["weekly", "Every week"], ["cron", "Custom (cron)"]]
          .map(([v, l]) => `<option value="${v}"${sc.type === v ? " selected" : ""}>${l}</option>`).join("")}</select></label>
      <label class="field" data-for="once"><span>Date and time</span><input type="datetime-local" id="tf-at" value="${esc(sc.at || localIso(soon))}"></label>
      <label class="field" data-for="hourly"><span>Minutes past the hour</span><input type="number" id="tf-minute" min="0" max="59" value="${sc.minute ?? 0}"></label>
      <label class="field" data-for="daily weekly"><span>Time</span><input type="time" id="tf-time" value="${esc(sc.time || "09:00")}"></label>
      <label class="field" data-for="cron"><span>Cron expression</span><input type="text" id="tf-cron" spellcheck="false" placeholder="0 9 * * 1-5" value="${esc(sc.expr || "")}"></label>
    </div>
    <fieldset class="field agent-pick" data-for="weekly"><legend>Days</legend>
      ${DAY_NAMES.map((d, i) => `<label class="seg"><input type="checkbox" name="tf-day" value="${i}"${(sc.days || [1, 2, 3, 4, 5]).includes(i) ? " checked" : ""}><span>${d}</span></label>`).join("")}
    </fieldset>
    <p class="hint" data-for="cron">Minute, hour, day of month, month, day of week. <code>0 9 * * 1-5</code> is 09:00 on weekdays; <code>*/30 * * * *</code> is every 30 minutes.</p>
    <p class="hint">Times are in the server's time zone${state.serverTz ? ` (${esc(state.serverTz)})` : ""}. Runs unattended: Claude Code in bypass-permissions mode, Codex with full access. A run is skipped while the previous one is still working.</p>
    <label class="check"><input type="checkbox" id="tf-enabled"${t.enabled ? " checked" : ""}> Run on this schedule</label>
    <p class="error" id="tf-err"></p>
    <div class="dialog-actions"><button type="button" class="btn" id="tf-cancel">Cancel</button><button class="btn primary" id="tf-save" type="submit">${task ? "Save" : "Create task"}</button></div>
  </form>`;
  dlg.showModal();

  let servers = [];
  const agent = () => dlg.querySelector("[name=tf-agent]:checked").value;
  function models() {
    const keep = $("#tf-model").value || (t.ollama_server ? `ollama:${t.ollama_server}:${t.ollama_model}` : t.model);
    const own = agent() === "codex" ? `<option value="">Default (ChatGPT)</option>`
      : `<option value="">Default</option><option value="opus">Opus</option><option value="sonnet">Sonnet</option><option value="haiku">Haiku</option>`;
    const local = servers.filter((sv) => sv.ok && sv.models.length).map((sv) => `<optgroup label="${sv.kind === "llamacpp" ? "llama.cpp" : "Ollama"} · ${esc(sv.name)}">${sv.models.map((m) =>
      `<option value="ollama:${esc(sv.id)}:${esc(m.name)}">${esc(m.name)}</option>`).join("")}</optgroup>`).join("");
    $("#tf-model").innerHTML = own + local;
    if ([...$("#tf-model").options].some((o) => o.value === keep)) $("#tf-model").value = keep;
  }
  function syncType() {
    const type = $("#tf-type").value;
    dlg.querySelectorAll("[data-for]").forEach((el) => { el.hidden = !el.dataset.for.split(" ").includes(type); });
  }
  dlg.querySelectorAll("[name=tf-agent]").forEach((r) => r.addEventListener("change", models));
  $("#tf-type").addEventListener("change", syncType);
  $("#tf-cancel").addEventListener("click", () => dlg.close());
  models();
  syncType();
  api("/api/providers/ollama").then((o) => { servers = o.servers; models(); }).catch(() => {});

  $("#task-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const type = $("#tf-type").value;
    const schedule = { type };
    if (type === "once") schedule.at = $("#tf-at").value;
    if (type === "hourly") schedule.minute = parseInt($("#tf-minute").value, 10);
    if (type === "daily" || type === "weekly") schedule.time = $("#tf-time").value;
    if (type === "weekly") schedule.days = [...dlg.querySelectorAll("[name=tf-day]:checked")].map((c) => +c.value);
    if (type === "cron") schedule.expr = $("#tf-cron").value;
    const model = $("#tf-model").value;
    const body = { name: $("#tf-name").value, cwd: $("#tf-cwd").value, agent: agent(), prompt: $("#tf-prompt").value,
      enabled: $("#tf-enabled").checked, schedule, model: "", ollama_server: "", ollama_model: "" };
    if (model.startsWith("ollama:")) {
      const [, server, ...rest] = model.split(":");
      Object.assign(body, { ollama_server: server, ollama_model: rest.join(":") });
    } else body.model = model;
    $("#tf-save").disabled = true;
    try {
      await api(task ? `/api/schedules/${task.id}` : "/api/schedules", { method: task ? "PUT" : "POST", body });
      dlg.close();
      toast(task ? "Task saved" : "Task created");
      done?.();
    } catch (ex) {
      $("#tf-err").textContent = ex.message;
      $("#tf-save").disabled = false;
    }
  });
}

/* ---------------- file viewer ---------------- */

/* Agents link to files by path (/root/x/report.md, docs/a.md:12, file:///…). Those open in the file viewer
   (#/view?path=…), which shows the file the way Claude shows an artifact: markdown formatted, HTML pages run in a
   sandbox, images, PDFs, tables, code. */
function localPath(href, base = "") {
  if (!href) return null;
  if (/^file:\/\//i.test(href)) href = href.slice(7);
  else if (/^([a-z][a-z0-9+.-]*:|\/\/|#|\?)/i.test(href)) return null;
  href = href.replace(/#.*$/, "").replace(/:\d+(:\d+)?$/, "");
  try { href = decodeURIComponent(href); } catch { /* keep as written */ }
  if (!href) return null;
  if (!href.startsWith("/") && !href.startsWith("~")) {
    if (!base) return null;
    const parts = (base.replace(/\/+$/, "") + "/" + href).split("/");
    const out = [];
    for (const part of parts) {
      if (part === "..") out.pop();
      else if (part && part !== ".") out.push(part);
    }
    href = "/" + out.join("/");
  }
  return href;
}

function viewHref(path) {
  return "#/view?" + new URLSearchParams({ path }).toString();
}

/* Point every file link in sanitized HTML at the viewer. `base` resolves relative links (else they're left alone). */
function fileLinks(html, { base = "" } = {}) {
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  for (const a of tpl.content.querySelectorAll("a[href]")) {
    const path = localPath(a.getAttribute("href"), base);
    if (!path) continue;
    a.setAttribute("href", viewHref(path));
    a.removeAttribute("target");
    a.classList.add("file-link");
  }
  // Bare paths in prose or `code` (/root/x/report.md) become links too, outside links and code blocks.
  const PATH = /(^|[\s(“"'])((?:\/|~\/)[\w.@+~-]+(?:\/[\w.@+~-]+)*\.[A-Za-z0-9]{1,8})(?=$|[\s),.;:!?”"'])/g;
  const walker = document.createTreeWalker(tpl.content, NodeFilter.SHOW_TEXT);
  const hits = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.parentElement?.closest("a, pre") || !n.nodeValue.includes("/")) continue;
    PATH.lastIndex = 0;
    if (PATH.test(n.nodeValue)) hits.push(n);
  }
  for (const n of hits) {
    const frag = document.createDocumentFragment();
    let last = 0;
    n.nodeValue.replace(PATH, (m, pre, path, at) => {
      const start = at + pre.length;
      frag.append(n.nodeValue.slice(last, start));
      const a = document.createElement("a");
      a.className = "file-link";
      a.href = viewHref(path);
      a.textContent = path;
      frag.append(a);
      last = start + path.length;
      return m;
    });
    frag.append(n.nodeValue.slice(last));
    n.replaceWith(frag);
  }
  return tpl.innerHTML;
}

const VIEW_KINDS = [
  ["markdown", /\.(md|markdown|mdx)$/i], ["html", /\.(html?|xhtml)$/i], ["svg", /\.svg$/i],
  ["image", /\.(png|jpe?g|gif|webp|avif|bmp|ico)$/i], ["pdf", /\.pdf$/i], ["table", /\.(csv|tsv)$/i],
  ["json", /\.(json|jsonl|ipynb)$/i],
  ["binary", /\.(zip|gz|tgz|xz|7z|rar|tar|exe|msi|dmg|iso|img|bin|so|dll|o|a|class|jar|apk|aab|db|sqlite|mp3|mp4|mov|mkv|wav|flac|ogg|webm|woff2?|ttf|otf|docx?|xlsx?|pptx?|intunewin)$/i],
];
const VIEW_MAX = 5 * 1024 * 1024;

function viewerView(params) {
  const path = params.get("path") || "";
  const name = path.split("/").pop() || path;
  const dir = path.slice(0, path.length - name.length);
  const kind = (VIEW_KINDS.find(([, re]) => re.test(name)) || ["text"])[0];
  const src = (extra = {}) => {
    const q = new URLSearchParams({ path, ...extra });
    return `/api/files/view?${q}`;
  };
  let disposed = false, source = false, text = null;

  setMain(`${topbar(name)}<h1 class="sr-only">${esc(name)}</h1><div class="viewer">
    <div class="viewer-bar">
      <button class="btn small ghost" data-v="back" title="Back">←</button>
      <div class="viewer-title"><b>${esc(name)}</b><span class="muted" title="${esc(path)}">${esc(dir)}</span></div>
      <div class="viewer-btns">
        ${["markdown", "html", "svg", "json", "table"].includes(kind) ? `<button class="btn small" data-v="source">Source</button>` : ""}
        <button class="btn small" data-v="reload" title="Reload the file">Reload</button>
        <button class="btn small" data-v="copy">Copy path</button>
        <a class="btn small" href="${esc(src(kind === "html" ? { scripts: "true" } : {}))}" target="_blank" rel="noopener">Open</a>
        <a class="btn small" href="${esc(src({ download: "true" }))}">Download</a>
      </div>
    </div>
    <div class="viewer-body" id="vbody"><p class="muted">Loading…</p></div></div>`);

  const body = () => $("#vbody");
  const fail = (msg) => { if (!disposed) body().innerHTML = `<div class="viewer-msg"><p class="error">${esc(msg)}</p></div>`; };

  async function fetchText() {
    const res = await fetch(src(), { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `Couldn't open the file (${res.status})`;
      try { msg = (await res.json()).detail || msg; } catch { /* not JSON */ }
      throw new Error(msg);
    }
    if (+res.headers.get("content-length") > VIEW_MAX) throw new Error("big");
    return res.text();
  }

  function showSource() {
    body().innerHTML = `<pre class="viewer-pre">${esc(text)}</pre>`;
  }

  function renderTable(t) {
    const sep = /\.tsv$/i.test(name) ? "\t" : ",";
    const rows = [];
    let row = [], cell = "", q = false;
    for (let i = 0; i < t.length && rows.length < 2000; i++) {
      const c = t[i];
      if (q) { if (c === '"' && t[i + 1] === '"') { cell += '"'; i++; } else if (c === '"') q = false; else cell += c; }
      else if (c === '"') q = true;
      else if (c === sep) { row.push(cell); cell = ""; }
      else if (c === "\n" || c === "\r") { if (c === "\r" && t[i + 1] === "\n") i++; row.push(cell); rows.push(row); row = []; cell = ""; }
      else cell += c;
    }
    if (cell || row.length) { row.push(cell); rows.push(row); }
    const [head, ...rest] = rows;
    return `<div class="viewer-table"><table><thead><tr>${(head || []).map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead>
      <tbody>${rest.map((r) => `<tr>${r.map((c) => `<td>${esc(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
      ${rows.length >= 2000 ? `<p class="muted viewer-note">Showing the first 2,000 rows.</p>` : ""}`;
  }

  async function load() {
    try {
      if (kind === "html") {
        body().innerHTML = `<iframe class="viewer-frame" sandbox="allow-scripts allow-popups allow-forms allow-modals allow-downloads"
          referrerpolicy="no-referrer" src="${esc(src({ scripts: "true", t: Date.now() }))}" title="${esc(name)}"></iframe>`;
        text = null;
        return;
      }
      if (kind === "image" || kind === "svg") {
        // An SVG shown as an image can't run scripts.
        body().innerHTML = `<div class="viewer-media"><img alt="${esc(name)}" src="${esc(src({ t: Date.now() }))}"></div>`;
        text = null;
        return;
      }
      if (kind === "pdf") {
        body().innerHTML = `<iframe class="viewer-frame" src="${esc(src({ t: Date.now() }))}" title="${esc(name)}"></iframe>`;
        return;
      }
      if (kind === "binary") {
        body().innerHTML = `<div class="viewer-msg"><p>This file can't be shown here.</p><a class="btn primary" href="${esc(src({ download: "true" }))}">Download ${esc(name)}</a></div>`;
        return;
      }
      text = await fetchText();
      if (disposed) return;
      if (source) return showSource();
      if (kind === "markdown") {
        const html = DOMPurify.sanitize(marked.parse(text, { gfm: true }), { FORBID_TAGS: ["style", "form", "iframe", "object", "embed"] });
        const tpl = document.createElement("template");
        tpl.innerHTML = fileLinks(html, { base: dir });
        // Pictures next to the file load through the same route.
        for (const img of tpl.content.querySelectorAll("img[src]")) {
          const p = localPath(img.getAttribute("src"), dir);
          if (p) img.setAttribute("src", `/api/files/view?path=${encodeURIComponent(p)}`);
        }
        // The page already has its h1 (the file name), so the document's own become h2.
        for (const h of tpl.content.querySelectorAll("h1")) {
          const h2 = document.createElement("h2");
          h2.className = "doc-title";
          h2.append(...h.childNodes);
          h.replaceWith(h2);
        }
        body().innerHTML = `<article class="viewer-doc">${tpl.innerHTML}</article>`;
      } else if (kind === "table") {
        body().innerHTML = renderTable(text);
      } else if (kind === "json" && !/\.jsonl$/i.test(name)) {
        let pretty = text;
        try { pretty = JSON.stringify(JSON.parse(text), null, 2); } catch { /* show as written */ }
        body().innerHTML = `<pre class="viewer-pre">${esc(pretty)}</pre>`;
      } else {
        showSource();
      }
    } catch (e) {
      if (e.message === "big") {
        body().innerHTML = `<div class="viewer-msg"><p>This file is over 5 MB, too big to show here.</p><a class="btn primary" href="${esc(src())}" target="_blank" rel="noopener">Open it in a new tab</a></div>`;
      } else fail(e.message);
    }
  }

  $(".viewer").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-v]");
    if (!b) return;
    const v = b.dataset.v;
    if (v === "back") { if (history.length > 1) history.back(); else location.hash = "#/"; }
    else if (v === "copy") copyWithToast(path, "Path copied");
    else if (v === "reload") load();
    else if (v === "source") {
      source = !source;
      b.classList.toggle("primary", source);
      if (source && text == null) { try { text = await fetchText(); } catch (err) { return fail(err.message === "big" ? "Too big to show here" : err.message); } }
      if (source) showSource(); else load();
    }
  });
  load();
  return { dispose() { disposed = true; } };
}

/* ---------------- pages in their own scripts ---------------- */

// Pages kept in their own file (agents.js) add hash routes through window.sidus.
const pageRoutes = [];
window.sidus = {
  api, esc, toast, fmt, level, state, topbar, setMain, toggleSide, loadSessions, loadOverview, copyWithToast,
  localPath, viewHref, fileLinks, uploadFile, openNewSession, liveStatus, sessionHref, STATUS_TEXT, renderSideNav: () => renderSideNav(),
  renderSidebar, projectOptions, moveChat, ui, loadAttention, phoneNeeds,
  registerRoute(pattern, view) { pageRoutes.push({ pattern, view }); },
};

function renderSideNav() {
  const nav = $("#side-nav");
  const a = state.overview?.agents;
  const alert = a ? a.attention + a.failing : 0;
  const pm = state.pm;
  $("#new-session").textContent = `Message ${pm?.agent?.nick || "project manager"}`;
  const current = window.sidusNavigation.destination(location.hash || "#/");
  const needs = window.sidusNavigation.waiting(state.attention).length + phoneNeeds();
  const links = [
    { href: "#/", label: "Inbox", badge: needs, badgeTip: `${needs} waiting for you` },
    { href: "#/pm", label: "Chats" }, { href: "#/projects", label: "Work" },
    { href: "#/team", label: "Team", badge: alert, badgeTip: a ? agentsBadgeTip(a) : "" },
    { href: "#/dashboard", label: "Insights" },
  ];
  const settings = $("#side-settings");
  settings.classList.toggle("active", current === "Settings");
  if (current === "Settings") settings.setAttribute("aria-current", "page"); else settings.removeAttribute("aria-current");
  nav.hidden = false;
  nav.innerHTML = links.map((l) => {
    const active = current === l.label;
    return `<a class="side-link${active ? " active" : ""}" href="${esc(l.href)}"${active ? ' aria-current="page"' : ""}>${esc(l.label)}${l.badge
      ? `<span class="side-badge" title="${esc(l.badgeTip)}">${l.badge}</span>` : ""}</a>`;
  }).join("");
  const tabs = {
    Chats: [{ href: "#/pm", label: pm?.agent?.nick || "Project manager" }, { href: "#/new", label: "Direct chat" }, { href: "#/pm/history", label: "History" }],
    Work: [{ href: "#/projects", label: "Projects" }, { href: "#/tasks", label: "All tasks" }, { href: "#/scheduled", label: "Scheduled" }],
    Team: [{ href: "#/team", label: "Team" }, { href: "#/conversations", label: "Conversations" }, { href: "#/context", label: "Context" }, { href: "#/memory", label: "Memory" }],
    Insights: [{ href: "#/dashboard", label: "Overview" }, { href: "#/activity", label: "Activity" }, { href: "#/costs", label: "Costs" }, { href: "#/insights", label: "Insights" }],
    Settings: [{ href: "#/settings", label: "Settings" }, { href: "#/phone", label: "Phone" }],
  }[current] || [];
  const tabNav = $("#dest-tabs");
  tabNav.hidden = !tabs.length;
  tabNav.setAttribute("aria-label", `${current} pages`);
  // The longest match, so #/pm/history marks History and not the project manager as well.
  const here = tabs.filter((l) => location.hash === l.href || location.hash.startsWith(l.href + "/") || location.hash.startsWith(l.href + "?"))
    .sort((x, y) => y.href.length - x.href.length)[0];
  const tabHtml = tabs.map((l) => `<a href="${l.href}"${l === here ? ' aria-current="page"' : ""}>${esc(l.label)}</a>`).join("");
  if (tabNav.innerHTML !== tabHtml) tabNav.innerHTML = tabHtml;
  const phone = $("#phone-tabs");
  phone.hidden = document.body.classList.contains("chat-route");
  phone.innerHTML = links.map((l) => `<a href="${l.href}"${current === l.label ? ' aria-current="page"' : ""}>${l.label}${l.badge ? ` <b>${l.badge}</b>` : ""}</a>`).join("");
}
function agentsBadgeTip(a) {
  const parts = [];
  if (a.attention) parts.push(`${a.attention} need${a.attention === 1 ? "s" : ""} you`);
  if (a.failing) parts.push(`${a.failing} failing`);
  return parts.join(", ");
}
$(".side-direct").addEventListener("click", () => toggleSide(false));
$("#side-nav").addEventListener("click", (e) => { if (e.target.closest("a")) toggleSide(false); });

/* ---------------- boot ---------------- */

async function boot() {
  try {
    state.me = await api("/api/me");
  } catch { return; }
  // The Inbox and other pages are in scripts after this one.
  if (document.readyState === "loading") await new Promise((r) => document.addEventListener("DOMContentLoaded", r, { once: true }));
  $("#login").hidden = true;
  $("#app").hidden = false;
  if (takeQuery("oidc") === "linked") toast("Sign-in provider linked");
  const err = takeQuery("oidc_error");
  if (err) toast(err, 6000);
  startPolling();
  if (state.me.onboarding && !location.hash.startsWith("#/welcome")) location.hash = "#/welcome";
  else route();
}

boot();
