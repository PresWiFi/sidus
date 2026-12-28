# Changelog

## 0.37.0

Changes since 0.36.0.

### Added and changed

- Pick what backs the project manager at setup or on its Team page: Claude Code, Codex, Gemini, a local model, OpenRouter or OpenCode. No Claude login is needed for the others, and the starter team follows the pick. Local models, OpenRouter and OpenCode only propose, unless you allow more. Codex and Gemini are untested with the real services in this role. See [Install at work](docs/work-install.md).
- A local model, OpenRouter or OpenCode as project manager is now a live chat like Claude's: messages reach it while it works, questions and permission requests are cards, attached files go along, and it survives a crash or restart. **Same authority as on Claude** can be picked at setup. Sidus checks that the model's context is at least 32,768 tokens. [What still differs](docs/work-install.md#what-works-differently-from-claude-code). Without its sandbox it runs no shell commands or subagents, and it doesn't read the workspace's `opencode.json`.
- A message sent while the project manager's chat is still starting waits for it instead of getting lost, also when the machine's login shell is slow.
- Fix: on Ubuntu 26.04, sandboxed tasks and a sandboxed project manager got none of the environment variables passed to them, such as API keys, so some never started.
- Connections: on a worker's page you can give it its own way into another system, with an SSH key Sidus makes, an account and an optional API token. Only that worker's sandbox gets them. They need the worker sandbox and the project manager sandbox. See [Connections](docs/security.md#connections).
- Industry presets: Systems administration, Cybersecurity, Managed IT services, Marketing agency and Local service business. Setup now asks what kind of work you do and can apply one; with business templates on, the project manager can apply and tailor them. The three earlier templates are version 2. See [Templates](docs/templates.md).
- Apple Silicon Macs: install steps for Docker Desktop, and a CI workflow that builds the arm64 image.

### Security

- Keys and tokens are no longer passed on command lines. In 0.36.0, worker tokens, the Claude sign-in token and local or OpenRouter API keys could be read from process arguments. A tmux server and tasks that are already running keep them there until restarted: finish or stop your tasks, then run `tmux kill-server` or restart the machine or container. If others can list processes on that machine, replace those keys.
- A sandboxed task keeps its transcripts and Claude Code memory in `~/.claude/projects/sidus-<worker>-<folder>`, never in your folder for that directory. A running task's conversation moves there when it restarts. To resume a worker's conversation yourself, move its `.jsonl` back first.
- The project manager can't approve a hire whose role is reserved to you, such as Reviewer or Tester.
- Failed sign-ins through a trusted proxy (by default anything on this machine) also share a limit of 30 per 5 minutes, so made-up addresses don't get past the rate limit. A browser that has signed in before has its own limit.

### In 0.36.0, but missing from its notes

- Security: `X-Forwarded-*` headers count only from the proxies in the new `SIDUS_TRUSTED_PROXIES` (default: this machine). Before, any client could forge its address and get past the sign-in rate limit. **If your reverse proxy or tunnel runs on another machine or in another container, set it** to the proxy's address. See [Behind a reverse proxy](docs/security.md#behind-a-reverse-proxy). The Tailscale sidecar needs no change with the updated `docker-compose.tailscale.yml`.
- Links in messages use this machine's LAN address when `SIDUS_PUBLIC_URL` isn't set. Set it if you open Sidus through a proxy, or run it in Docker.
- Off by default: business templates (`templates`): Software project, Content publishing and Small online shop, applied and undone from Team > Templates. See [Templates](docs/templates.md).
- Off by default: team memory (`memory`, `memory_read`, `memory_write`): decisions and past work, searchable by agents within their own project, with a Memory page for the owner.
- Insights page: results (first-pass, rework, tokens, waiting time), improvement proposals and a plan usage forecast.
- Off by default: team changes by the project manager (`pm_team`), including adding workers within a token budget, with Team > Changes and Undo.
- Off by default: the project manager may approve for the owner (`pm_approves`) and decide hires (`pm_hires`).
- Off by default: release agent (`release_agent`), which also resolves merge conflicts for review. The Phone page lists what runs outside the sandbox. Every proposed merge is now tested on the merge result, and a merge waits for that test.
- Telegram: Merge, Approve/Deny and question buttons (with the project manager sandbox). By default only approvals and questions waiting on you are sent.
- A running task picks up a replaced Claude sign-in by itself. Retried reviews count.
- Faster chat on phones: unchanged chats are no longer resent, responses are compressed, and session listing scans processes once. A finished task's tab closes 30 minutes later unless in use.
- Off by default: incoming webhooks (`hooks_in`), under Settings > Integrations. `POST /api/v1/hook` records a delivery in the board's Inbox or starts one read-only scheduled task you picked. See [Incoming webhooks](docs/integrations.md#incoming-webhooks).
- Off by default: outgoing webhooks, under Settings > Integrations. Signed POSTs to one URL when a task changes status or merge state, a milestone is done or overdue, or something new waits for you. See [Outgoing webhooks](docs/integrations.md#outgoing-webhooks).
- Off by default: `planning`, under Settings > Automation. A Board page with sprint filter and progress; goals and milestones over the web API, goal tools for the project manager's chat, priority and due dates that order the queue, and due and overdue notices.
- For changes to Sidus, reviewers and the project manager say whether the change could affect sign-in, approval, merge, deploy, reach or secrets, or delete stored data. Shown on the Tasks page.
- Off by default: auto-merge Sidus's own code (`merge_sidus`) while the project manager's chat is sandboxed. See [Sidus code without a click](docs/automation.md#sidus-code-without-a-click).
- Off by default: network limits for workers, test runs and the sandboxed project manager. They reach public addresses only, through a proxy per tab that logs host names. See [Network limits](docs/security.md#network-limits).
- The guard tests fail if a worker's sandbox holds any path outside the known ones, such as `/root/.ssh` or `/etc/ssh`.

## 0.36.0

Changes since 0.35.0.

- New navigation: **Inbox**, **Chats**, **Work**, **Team**, **Insights** and **Settings**, with a bottom tab bar on phones. Sidus now opens on the Inbox; the dashboard is under Insights > Overview. Old addresses still work.
- Inbox: approvals, merges, questions, blocked and failed tasks, waiting chats and running work in one list, answered from a side panel.
- Work: Projects, All tasks and Scheduled, with a Board and task list for each project.
- Redesigned Team page, new icons and confirmation dialogs, and keyboard and screen reader fixes.
- Gemini workers, through Google's Antigravity CLI (`agy`). Off until you add a worker with the platform Gemini. See [Gemini workers](docs/how-it-works.md#gemini-workers).
- Fixed: the board showed already merged work as needing you; an ordinary reply could be titled "needs your approval"; bare `ACCESS_KEY` values weren't scrubbed.

## 0.35.0

Changes since 0.34.0.

### Off by default

- Operator agent (Antares): changes the machine Sidus runs on, as root, outside the sandbox. Once turned on, the project manager's tasks to it start without approval. Start a new project manager chat before its first task. See [Operator](docs/security.md#operator).
- Project manager sandbox: runs the manager chat in bubblewrap. See [Project manager sandbox](docs/security.md#project-manager-sandbox).
- Deploy without a click: `request_deploy` starts the deploy itself. See [Deploy requests](docs/automation.md#deploy-requests).

### Added

- 3D studio office on `#/dashboard`, rebuilt as a hacker house. It shows agents only, not Claude or Codex sessions.
- Stuck-worker recovery: the worker's link to `finish()` restarts if killed. A worker that ends without reporting, after changing files or reviewing, is marked done but unreported and is never merged automatically.
- Sidus runs tests itself: the test command set for a repository runs on a finished code task's branch, and the result is shown next to the worker's. Nothing runs without a command or with `SIDUS_SANDBOX=off`. An already set single test command now applies to every repository without its own.
- Tool-call log per task (Claude Code workers only). See [its limits](docs/how-it-works.md#tool-call-log).
- Deploy requests: the project manager can ask for a deploy with `request_deploy`; you approve it on the Tasks page. It can also read `host_status`.
- Sign-in renewal: with the sandbox on, Sidus renews the Claude sign-in before it expires.
- Telegram notifications from Sidus's bot for proposed merges, approvals, blocked or stuck tasks, hire requests and questions.
- Restricted homelab key: workers with homelab access get `SIDUS_HOMELAB_SSH` (default `~/.ssh-homelab-worker`). Only the worker named in `SIDUS_HOMELAB_WORKER` (default: none) gets the full key.

### Changed

- Reviewers and other read tasks can read the repository's git data, including in linked worktrees.
- Sidus refuses to run git on repositories in, or reached through, folders the project manager's sandbox can write to, such as the context folder, `memory/` and handoff notes. This applies with the sandbox off too. See [Project manager sandbox](docs/security.md#project-manager-sandbox).
