# Sidus roadmap: Agentic OS

Goal: say "go do X" and the team does it, asking only when a mistake could cause serious damage.
Sidus grows in place; outside tools (n8n) plug into it.

Rules: least access; Sidus verifies, not the agent's claim; actions recorded where agents can't edit them;
new powers behind a setting, off by default; business features optional.

## Status (2026-12-25): Sprints 1-6 built

What is left is listed under each sprint.

### Sprint 1: trust the foundation (done, 0.35.0)
Stuck-worker recovery, reviewers read the branch, Sidus runs tests, tool-call log (Claude workers only),
manager sandbox (off), restricted homelab key, Telegram bot, operator agent (off).

### Sprint 2: permissions and tools

| Step | State |
|---|---|
| CPU/memory limits (#182, #189, #205) | merged, deployed; off by default |
| Only Sidus's tools for Claude workers (#184) | merged, deployed |
| Reviewer and manager state possible damage (#203) | merged, deployed |
| Guard tests run from the live branch (#204) | merged, deployed |
| Click-free merge of Sidus code, `merge_sidus` (#212) | merged, deployed; off |
| Replay the damage questions on past branches (#216) | failed the pass rule: 0 of 18 sensitive changes missed, but 2 of 4 others held (by the binary-file rule; small sample). `merge_sidus` stays off |
| Role permissions (`pm/access.py`, subtract only) | merged, deployed |
| Team > Tools page | merged, deployed |
| Network limits (block LAN and this machine) (#223) | merged, deployed; off |
| Network trial on each platform | needs the owner to turn "Limit the network" on |

Design: task #181 in Sidus (full text in its result).

Keep the manager sandbox off until reviewed Sidus code can merge without a click. Turning it on with
`merge_sidus` needs the owner.

### Sprint 3: goals and events

| Step | State |
|---|---|
| Goals, milestones (sprints are milestones with dates), structured events | merged |
| Priority, due dates, deadline notices, project manager tools | merged; off by default (`planning`) |
| Board page and API | merged; with `planning` |
| [Outgoing webhooks](integrations.md#outgoing-webhooks) | merged; off by default |
| [n8n workflows](n8n.md) for the webhooks and the read API | merged; not tried on a real n8n |
| [Incoming webhooks](integrations.md) | merged; off by default |
| Connect n8n | outgoing webhooks deliver to n8n; the example workflows are not tried |

### Sprint 4: memory (done)
Index, search and graph queries, sources, per-agent read and write access, decision history, Memory page.
All three [settings](security.md#team-memory) are off by default.

Memory trial (30 questions, search as the project manager): the right source was in the top 5 for 22, after
search learned to fall back to partial matches. The target is 80% (24). Embeddings are the next step if it matters.
The before and after token comparison has not been run.

### Sprint 5: measuring and learning (done)
Task history, metrics, the Insights page (results, proposals, forecast), team changes with `add_worker`,
team budget, Team > Changes.

The Insights, Memory, Team and Phone pages were checked in headless Chromium at desktop and phone widths.
Not checked: a paired Telegram bot, a real phone, the dark theme.

Left: team changes (`pm_team`) stay off until the owner tries them.

### Sprint 6: business templates (done)
Templates (software project, content publishing, small online shop) that add goals, milestones and turned-off workers,
with undo, on Team > Templates. See [templates.md](templates.md). Extended into industry presets, asked about at setup and tailored by the project manager.

Left: the setting stays off until the owner turns it on.
