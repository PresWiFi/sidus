# Changelog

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
