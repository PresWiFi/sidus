# Changelog

## Unreleased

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
