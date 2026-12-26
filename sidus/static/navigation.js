/* Destination grouping and the short-lived public destination aliases. */
(() => {
  const aliases = { "#/chats": "#/pm", "#/work": "#/projects", "#/board": "#/projects", "#/team-home": "#/team", "#/insights-home": "#/dashboard" };
  const destination = (hash) => {
    hash = aliases[hash] || hash;
    if (/^#\/(?:settings|phone|rollback|welcome)(?:[/?]|$)/.test(hash)) return "Settings";
    if (/^#\/(?:pm(?:\/|$)|new(?:\/|$)|s\/|t\/)/.test(hash)) return "Chats";
    if (/^#\/(?:projects|board|tasks|scheduled)(?:[/?]|$)/.test(hash)) return "Work";
    if (/^#\/(?:team|agents|job|conversations|context|memory)(?:[/?]|$)/.test(hash)) return "Team";
    if (/^#\/(?:dashboard|activity|costs|insights)(?:[/?]|$)/.test(hash)) return "Insights";
    return /^#\/view\?/.test(hash) ? "" : "Inbox";
  };
  /* Open phone notes about something the Inbox doesn't already list, so nothing is counted twice. */
  const phoneOnly = (notes, attention) => (notes || []).filter((n) => n.state === "open" && !(attention || []).some((i) =>
    (n.target?.kind === "tmux" && i.kind === "session" && i.tmux === n.target.name)
    || (n.target?.kind === "agent" && i.kind === "job" && i.id === n.target.event)));
  /* What counts in the badge: running work is listed in the Inbox but isn't waiting on the owner. */
  const waiting = (attention) => (attention || []).filter((i) => i.kind !== "working");
  window.sidusNavigation = { destination, phoneOnly, waiting, redirect: (hash) => aliases[hash] || null };
})();
