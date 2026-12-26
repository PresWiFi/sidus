/* Shared UI components and inline SVG icon set (Phase 1 design system). */
(() => {
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]));

  /* ---------- 1.5px stroke inline SVG icon set ---------- */
  const ICONS = {
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>',
    moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
    theme: '<circle cx="12" cy="12" r="9"/><path d="M12 3v18a9 9 0 0 0 0-18z" fill="currentColor" stroke="none"/>',
    logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
    menu: '<line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/>',
    close: '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    "arrow-up": '<line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>',
    paperclip: '<path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>',
    check: '<polyline points="20 6 9 17 4 12"/>',
    search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
  };

  function icon(name, size = 18, cls = "") {
    const body = ICONS[name] || "";
    const c = cls ? ` class="ui-ic ${esc(cls)}"` : ' class="ui-ic"';
    return `<svg${c} width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
  }

  /* ---------- Button ---------- */
  function button({ label = "", variant = "", size = "", wide = false, icon: ic = "", ariaLabel = "", title = "",
      type = "button", href = "", id = "", className = "", attrs = "", disabled = false } = {}) {
    const cls = ["btn", variant, size, wide ? "wide" : "", className].filter(Boolean).join(" ");
    const icHtml = ic ? icon(ic, size === "small" ? 15 : 17) : "";
    const content = `${icHtml}${label ? `<span>${esc(label)}</span>` : ""}`;
    const common = [
      `class="${esc(cls)}"`,
      id ? `id="${esc(id)}"` : "",
      ariaLabel ? `aria-label="${esc(ariaLabel)}"` : "",
      title ? `title="${esc(title)}"` : "",
      attrs || "",
    ].filter(Boolean).join(" ");
    if (href) return `<a ${common} href="${esc(href)}">${content}</a>`;
    return `<button ${common} type="${esc(type)}"${disabled ? " disabled" : ""}>${content}</button>`;
  }

  function iconButton({ icon: ic, ariaLabel, title = "", href = "", id = "", className = "", attrs = "", size = 18 } = {}) {
    const cls = ["icon-btn", className].filter(Boolean).join(" ");
    const tip = title || ariaLabel;
    const common = [
      `class="${esc(cls)}"`,
      id ? `id="${esc(id)}"` : "",
      `aria-label="${esc(ariaLabel)}"`,
      tip ? `title="${esc(tip)}"` : "",
      attrs || "",
    ].filter(Boolean).join(" ");
    if (href) return `<a ${common} href="${esc(href)}">${icon(ic, size)}</a>`;
    return `<button ${common} type="button">${icon(ic, size)}</button>`;
  }

  /* ---------- Status badge (Working green, Needs you amber, Failed red, Idle grey, always with a word) ---------- */
  const STATUS_TONE = {
    working: "working", running: "working", busy: "working", ok: "working", done: "working",
    needs: "needs", needs_you: "needs", needs_ok: "needs", attention: "needs", warn: "needs", paused: "needs",
    failed: "failed", error: "failed", lost: "failed", bad: "failed",
    idle: "idle", off: "idle", queued: "idle", waiting: "idle", cancelled: "idle", blocked: "needs", new: "idle", update: "working",
  };
  const STATUS_LABEL = {
    working: "Working", running: "Working", busy: "Working",
    needs: "Needs you", needs_you: "Needs you", needs_ok: "Needs your OK", waiting: "Waiting",
    failed: "Failed", error: "Failed",
    idle: "Idle", off: "Off",
  };

  function statusBadge(status, label = "", { className = "", title = "", dot = true } = {}) {
    const key = String(status || "idle").toLowerCase();
    const tone = STATUS_TONE[key] || "idle";
    const text = label || STATUS_LABEL[key] || "Idle";
    const cls = ["status-badge", `sb-${tone}`, className].filter(Boolean).join(" ");
    return `<span class="${esc(cls)}"${title ? ` title="${esc(title)}"` : ""}>${dot ? '<span class="sb-dot" aria-hidden="true"></span>' : ""}${esc(text)}</span>`;
  }

  /* ---------- List row ---------- */
  function listRow({ leading = "", title = "", subtitle = "", meta = "", trailing = "", href = "", attrs = "", className = "" } = {}) {
    const cls = ["ui-row", href ? "ui-row-link" : "", className].filter(Boolean).join(" ");
    const tag = href ? "a" : "div";
    const hrefAttr = href ? ` href="${esc(href)}"` : "";
    const body = `${leading ? `<div class="ui-row-lead">${leading}</div>` : ""}
      <div class="ui-row-main">
        <div class="ui-row-title">${title}</div>
        ${subtitle ? `<div class="ui-row-sub">${subtitle}</div>` : ""}
        ${meta ? `<div class="ui-row-meta">${meta}</div>` : ""}
      </div>
      ${trailing ? `<div class="ui-row-trail">${trailing}</div>` : ""}`;
    return `<${tag} class="${esc(cls)}"${hrefAttr}${attrs ? ` ${attrs}` : ""}>${body}</${tag}>`;
  }

  /* ---------- Empty state ---------- */
  function emptyState({ icon: ic = "", title = "", body = "", action = "", className = "" } = {}) {
    const cls = ["ui-empty", className].filter(Boolean).join(" ");
    return `<div class="${esc(cls)}">
      ${ic ? `<div class="ui-empty-ic">${icon(ic, 24)}</div>` : ""}
      ${title ? `<p class="ui-empty-title">${esc(title)}</p>` : ""}
      ${body ? `<p class="ui-empty-body">${esc(body)}</p>` : ""}
      ${action ? `<div class="ui-empty-act">${action}</div>` : ""}
    </div>`;
  }

  /* ---------- Side panel ---------- */
  function createSidePanel({ id = "ui-panel", parent = null, onClose = null } = {}) {
    let el = document.getElementById(id);
    if (!el) {
      el = document.createElement("aside");
      el.id = id;
      el.className = "ui-panel";
      el.hidden = true;
      el.setAttribute("role", "region");
      el.setAttribute("aria-label", "Details");
      el.innerHTML = `<div class="ui-panel-head"><h2 class="ui-panel-title"></h2>${iconButton({ icon: "close", ariaLabel: "Close panel", title: "Close", className: "ui-panel-close" })}</div>
        <div class="ui-panel-body"></div><div class="ui-panel-foot" hidden></div>`;
      (parent || document.body).appendChild(el);
    }
    const titleEl = el.querySelector(".ui-panel-title");
    const bodyEl = el.querySelector(".ui-panel-body");
    const footEl = el.querySelector(".ui-panel-foot");
    const closeBtn = el.querySelector(".ui-panel-close");
    const close = () => {
      if (el.hidden) return;
      el.hidden = true;
      onClose?.();
    };
    closeBtn.onclick = close;
    el.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
    return {
      el,
      open({ title = "", body = "", footer = "" } = {}) {
        titleEl.textContent = title;
        bodyEl.innerHTML = body;
        footEl.innerHTML = footer;
        footEl.hidden = !footer;
        el.hidden = false;
      },
      close,
    };
  }

  /* ---------- Confirm dialog ---------- */
  function confirmDialog(message, { title = "Confirm", confirmLabel = "Confirm", cancelLabel = "Cancel", danger = false } = {}) {
    let dlg = document.getElementById("confirm-dialog");
    if (!dlg) {
      dlg = document.createElement("dialog");
      dlg.id = "confirm-dialog";
      dlg.className = "dialog";
      document.body?.appendChild(dlg);
    }
    if (typeof dlg.showModal !== "function") {
      return Promise.resolve(window.confirm(message));
    }
    if (dlg.open) dlg.close();
    return new Promise((resolve) => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        dlg.removeEventListener("close", onClose);
        if (dlg.open) dlg.close();
        resolve(ok);
      };
      const onClose = () => done(false);
      dlg.innerHTML = `<form method="dialog" class="ui-confirm">
        <h2>${esc(title)}</h2>
        <p class="ui-confirm-msg">${esc(message)}</p>
        <div class="dialog-actions">
          <button class="btn" type="button" data-confirm="no">${esc(cancelLabel)}</button>
          <button class="btn ${danger ? "danger" : "primary"}" type="submit" data-confirm="yes">${esc(confirmLabel)}</button>
        </div>
      </form>`;
      dlg.addEventListener("close", onClose);
      dlg.querySelector('[data-confirm="no"]').addEventListener("click", () => done(false));
      dlg.querySelector("form").addEventListener("submit", (e) => { e.preventDefault(); done(true); });
      dlg.showModal();
    });
  }

  /* ---------- Toast ---------- */
  function toast(msg, ms = 2600, action = null) {
    const t = document.getElementById("toast");
    if (!t) return;
    t.replaceChildren(document.createTextNode(msg));
    if (action) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn small";
      b.textContent = action.label;
      b.onclick = () => { t.hidden = true; action.run(); };
      t.append(" ", b);
    }
    t.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { t.hidden = true; }, ms);
  }

  window.sidusUI = {
    icon,
    button,
    iconButton,
    statusBadge,
    listRow,
    emptyState,
    createSidePanel,
    confirm: confirmDialog,
    toast,
  };
})();
