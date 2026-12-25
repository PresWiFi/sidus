# Sidus 1.0: PM and workers (design)

Design of 2026-12-17, updated 2026-12-24. Most of it is built. Not built: the full-text search (FTS5, Ctrl+K), the Memory browser and Pipelines. The sections below are the original design; [how-it-works.md](how-it-works.md) describes the current behaviour. Added since: [goals, planning, board and webhooks](#goals-planning-board-and-webhooks).

## Goal

You talk to one agent, the PM. It answers questions, keeps the docs current, and hands tasks to whichever worker fits best: free or paid OpenRouter models, local models on a GPU, Codex, or Claude. Each handoff is its own Sidus tab you can watch or take over. Everything (chats, tasks, results, costs, agent runs, notes) can be looked up later from one search box.

Borrowed from ClawPort: Org Map, Agent Detail, Memory Browser, Activity Console with a floating live feed, Cost Dashboard, Pipelines, themes. Not borrowed: the OpenClaw gateway. Kanban was left out at first; a [board](#goals-planning-board-and-webhooks) was added later.

## Why not Team again

Team (0.7–0.8) worked from goals and phases in the background and went unused. Each run spent 15–25k tokens of CLI overhead on Claude or Codex. This design differs in three ways:

- Chat first. The PM is a normal chat; nothing happens out of sight. Every handoff opens a visible tab.
- Cheap work goes to free and local models. Claude does the PM job and only the tasks that need it.
- No phases, plans or approvals unless a task costs money. [Planning](#goals-planning-board-and-webhooks) is optional and off by default.

## Pieces

### Workers

A worker is a saved launch profile: runtime + backend + model, plus notes the PM reads when choosing.

| Field | Example |
|---|---|
| name | a short agent name shown in chat, e.g. `Rigel` |
| role | `Local coder`, `Tester`, `Reviewer` |
| runtime | `claude` / `codex` / `opencode` (see Stage 1) |
| backend | `anthropic`, `openai`, `openrouter`, an Ollama or llama.cpp server already set up in Sidus |
| model | `qwen/qwen3-coder:free` |
| tier | `local`, `free`, `paid`, `subscription` |
| strengths | "Small, well-specified code edits. Weak at long multi-file refactors." |
| limits | context size, rate limits, daily spend cap |
| enabled | yes/no |

Tier decides approval: `local` and `free` start on their own; `paid` and `subscription` (Claude, Codex, paid OpenRouter) wait for your OK. Sidus enforces this; the PM cannot skip it.

A **principal engineer** (demo: Sirius) is a standing worker: Claude Code on Opus. It takes complex or risky coding (multi-file features, architecture calls, security-sensitive changes), any task another worker has failed twice, and keeps the coding standards the other workers follow. Setting "Let the principal engineer start without asking" (on by default, Blake 2026-12-17): it starts on its own while the Claude 5-hour window is under a limit (default 60%, choices 40–80%); above it, its tasks wait for approval and the approval offers Sonnet instead. Set in Settings and on its Team page.

Each agent (the PM included) has a soul file, `agents/<id>/SOUL.md` under the workspace root: its personality, how it talks and its rules. Sidus passes it to the agent's runtime as its system prompt addition at the start of each task. Name, role, colour, model and tier live in Sidus's database and are edited on the Team page next to the soul file; `<id>` stays fixed, so renaming an agent doesn't move its file. The layout matches ClawPort's `agents/<name>/SOUL.md`, and keeping it under `/root/claude` lets the context repo version it (needs a `.gitignore` whitelist entry).

Sidus ships a starter set of workers and you edit them in Settings. Each worker keeps a running record (tasks done, failed, average cost and time) that the PM sees, so routing gets better from real results instead of guesses.

### PM

- Named agent (demo: Polaris). Every chat message shows the speaker's name with `role · task` under it; workers post their own result messages into the PM thread, and the PM replies under them.

- A Claude Code session on Sonnet, pinned at the top of the sidebar as the home screen. Working folder: the workspace root (`/root/claude` on CT 110), so it follows CLAUDE.md and the `context/` system like any other session.
- Gets a Sidus MCP server (`sidus-pm`) with these tools:
  - `workers()`: profiles, live usage for Claude and Codex, OpenRouter credit, which local servers are up.
  - `delegate(title, brief, worker, cwd, after=[])`: creates a task. `after` makes it wait for other tasks (this is what Pipelines draws).
  - `tasks(status=)`, `task(id)`: status, result summary, cost, link to the tab.
  - `cancel(id)`, `retry(id, worker=)`.
  - `search(query)`: the same search as the UI.
- Its instructions: answer directly when it can; delegate when the work is more than a quick answer; write a brief that stands alone (the worker has none of the chat); check each result before telling you it's done; update the project's context file after each finished task.
- Sandbox (2026-12-23, optional): the chat runs in the workers' bubblewrap box with its own mounts. Projects are read-only, so every project edit goes to a worker. See [security.md](security.md#project-manager-sandbox).
- Context control: the PM session is replaced each day (or when its context passes a set size) with a short handoff note, so it doesn't grow without limit. Past PM days stay searchable.

### Tasks

One row per handoff: id, title, brief, worker, cwd, status (`waiting` on dependencies, `needs_ok`, `running`, `needs_you`, `done`, `failed`, `cancelled`), tab name, timestamps, result summary, tokens, cost, `after` list.

Flow:
1. PM calls `delegate`. If the worker is paid, the task shows under Needs you (and on the phone) with Approve / Change worker / Cancel.
2. Sidus opens a tab: the worker's runtime in the task's folder, the brief as the opening prompt. The tab is labelled with the task title and shows which task it belongs to.
3. The worker gets a small MCP tool, `finish(summary, status)`, and is told to call it at the end. If a worker can't call tools reliably, Sidus falls back to the last message of the transcript when the session goes idle.
4. Sidus posts the result into the PM chat when the PM is idle ("Task 14 done by qwen-coder-free: …"), and notifies the phone if the PM then needs you.
5. You can open any task's tab and type into it at any time.

### Search and history

SQLite FTS5 index over: Claude and Codex transcripts (Sidus already indexes them incrementally), tasks and results, agent events and run output, PM daily handoff notes, and the Markdown files under the memory roots (default `context/` and `memory/`). One search box in the top bar (Ctrl+K), results grouped by kind, each linking to the place it came from.

### Pages

| Page | What it shows |
|---|---|
| PM (home) | The PM chat, with a task strip above it: running, waiting for you, finished today. |
| Tasks | All tasks, filterable; task detail with brief, tab, result, cost; Pipelines view for tasks linked by `after`. |
| Sessions | Every tab, as today. Worker tabs are grouped under their task. |
| Team | Org Map: you → PM → workers, and cron agents beside them, with live status. Click any box for Agent Detail: instructions, model, tools, record, recent tasks or runs, schedule, a link to open a chat. |
| Memory | Browse and search the memory roots, rendered Markdown, edit in place. |
| Activity | Everything that happened, newest first (task changes, agent runs, sessions started and ended, approvals), each row expandable to the raw record. A small live feed can float over any page. |
| Costs | Spend by day, by worker and by model; OpenRouter dollars, Claude and Codex usage windows, local = free. Flags a day that costs far more than usual. |
| Settings | Workers, PM, memory roots, theme, plus what's there today. |

The current Agents and Scheduled pages move into Team and Activity. The Phone page stays in Settings.

No build step, as today: plain JS, no React. The Org Map is a small tree drawn with SVG, which is enough for a team of this size.

Themes: Dark, Light, System, plus one or two more if they're cheap to do. Colours become CSS variables first, which also cleans up the current stylesheet.

## Goals, planning, board and webhooks

**Planning** (Settings > Automation, off by default, web sign-in only):

- Goals have milestones; a sprint is a milestone with dates. Status is `open`, `done` or `dropped`.
- Milestones, priority (1 to 3, 1 most urgent) and due dates can be set on tasks and backlog items.
- Priority, then due date, orders queued tasks, after answer tasks. It changes no approval, budget or hold.
- Due dates only notify: once within 24 hours and once when overdue. The morning briefing lists them.
- The project manager's own chat gets `goals`, `goal_save` and `milestone_save`, and planning fields on `delegate`. It can't delete, or close a milestone with unfinished tasks.
- **Board** (`#/board`): backlog items and tasks in Planned, Waiting, Running, Needs you, Checking and Done, filtered by milestone, with progress. Columns follow the task's state; nothing is dragged.

**Events.** Task status and merge changes, milestones done or overdue and new items waiting for you are stored as structured rows in `pm.db`.

**Outgoing webhooks** (off by default) send some of those events to one URL, signed. See [integrations.md](integrations.md#outgoing-webhooks) and [n8n.md](n8n.md). **Incoming webhooks** (off by default) record a delivery in the board's Inbox or start one read-only scheduled task: see [integrations.md](integrations.md#incoming-webhooks).

## Open questions

1. **Worker runtime for non-Claude models.** Claude Code can point at OpenRouter (`ANTHROPIC_BASE_URL=https://openrouter.ai/api`), but OpenRouter says only Anthropic models are supported that way, and tool calls from other models are reported to fail. Candidates: Codex with OpenRouter as a custom provider, or OpenCode (a terminal coding agent that supports OpenRouter and Ollama directly and runs fine in a tmux tab). Stage 1 tests all three on the same small task.
2. **ZOMBIE's GPU.** The homelab inventory has no Ollama on ZOMBIE. The Ollama it lists is on lab-pve (T1200, 4 GB), too small for agent work. Sidus is internet-facing, and the command center's rule is never to give it more access. Reaching ZOMBIE means Blake confirming Ollama runs there and approving a path from CT 110 to ZOMBIE port 11434 (Tailscale ACL or firewall rule). That's an approval-class change and gets a command center proposal.
3. **ZOMBIE runs both Ollama and llama.cpp** (Blake, 2026-12-17): two local workers.
4. **OpenRouter key.** The existing key is shared by other projects. Sidus should get its own key with a monthly spend limit set on OpenRouter, so costs per key are clear and a runaway worker can't drain the others. Blake creates it (agreed 2026-12-17) and puts it in `sidus.env`.

## Stage 1 results (2026-12-17)

Task: add a method, a CLI subcommand and tests to a small Python project; a hidden checker runs 6 checks. Models on ZOMBIE's Ollama (RTX 4070 Ti, 12 GB), with 32k-context copies (`qwen3.5:9b-32k`, `gemma4:12b-32k`; Ollama's default here is 16k).

| Runtime | qwen3.5 9B | gemma4 12B |
|---|---|---|
| Claude Code | fail: its system prompt fills 32k, autocompact loops, no edits | fail, same |
| OpenCode 1.19.6 | **pass, 110 s** | 4/6 checks, 158 s |
| Codex 0.162.1 | **pass, 82 s** | fail: tool calls come out as text |

OpenRouter (OpenCode, same task, 2026-12-17): GLM 5.3 free pass 139 s; Nemotron 3 Ultra free pass 105 s; Gemma 4 31B free rate-limited upstream (no result); DeepSeek V4.1 Flash pass 89 s, $0.0034; Qwen 3.7 Flash pass 120 s, $0.0014. Defaults: Deneb = Nemotron 3 Ultra free, Altair = DeepSeek V4.1 Flash.

Decision: local workers default to OpenCode (it also speaks OpenRouter directly); Codex works too and is a per-agent choice. Claude Code stays for Claude models only. Use qwen3.5, not gemma4, for tool work. OpenRouter models not tested yet (key pending).

## Stages

Each stage ships on its own and is usable before the next.

1. **Runtime test.** Same task (a small multi-file change with a test) run by Claude Code, Codex and OpenCode against two free and two cheap paid OpenRouter models and one local model. Record pass/fail, tool-call errors, time and cost. Decide the runtime per backend. Output: a table in this doc.
2. **Workers and tasks.** Worker profiles in Settings, task table, `delegate` from a simple form, the tab opened per task, `finish` back, approvals for paid tiers, phone notifications.
3. **PM.** Pinned PM session, `sidus-pm` MCP tools, result posting into the PM chat, daily handoff, context-file updates.
4. **Search.** FTS index, top-bar search, Tasks page with history.
5. **Team, Memory, Activity.** Org Map, Agent Detail, Memory Browser, Activity Console and the live feed; Agents and Scheduled folded in.
6. **Costs and Pipelines.**
7. **Look.** CSS variables, themes, layout pass across every page. Version 1.0.

## Kept from today

Login and SSO, tmux sessions and resume, transcripts, usage polling, file uploads and the viewer, cron agents (`sidus-run`, events, replies), phone notifications, the Proxmox installer. Data stays in SQLite under the data folder; new tables live in a new `pm.db`.
