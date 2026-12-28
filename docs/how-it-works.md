# How Sidus works

Details behind the [README](../README.md).

## First run

| First-run setup | Connect your AI |
|---|---|
| ![Setup](setup.png) | ![Connect your AI](connect-ai.png) |

After setup, Sidus opens on the **Inbox**. The other pages are **Chats**, **Work** (Projects, All tasks, Scheduled), **Team** (Conversations, Context, Memory), **Insights** (Overview, Activity, Costs, Insights) and **Settings** (with Phone). "Tasks page" below means **Work > All tasks**.

Sidus has one account, and only someone who can read its log (where the setup code is printed) can create it.

**Upgrading from a version before accounts:**

- Sidus creates the owner account `admin` with your `SIDUS_PASSWORD` (or the password it generated before). Sign in as `admin`, then rename the account in Settings if you like.
- Sidus now keeps its own Claude login by default instead of using the host's `~/.claude`. To keep sharing the host's login and history, add `CLAUDE_DIR=/home/you/.claude` to `.env` (the path the old default pointed at) before you run `docker compose up -d --build`.

## Agents and models

**Direct chat with Claude** starts a chat with a project, folder, model and mode. **More options** adds Codex, local models, a plain shell and cloning:

![New session](new-session.png)

- **Claude Code** with your Claude subscription (Opus, Sonnet, Haiku), or with any model on a linked Ollama or llama.cpp server.
- **Codex** with your ChatGPT plan, or with a local model on Ollama or llama.cpp (no ChatGPT sign-in needed for that).
- **Plain shell.**

Codex sessions get the same treatment as Claude's: they're listed in the sidebar (tagged *Codex*), have a transcript with tool calls, show working/waiting status, can be resumed, forked, and restored after a restart. The token activity under **Insights > Overview** counts both, and a **ChatGPT usage** card shows your Codex plan limits (also in the sidebar, next to Claude's).

Sessions on local models are tagged *Ollama* or *llama.cpp*. Sidus remembers which server and model a session used, so **Resume** and restore start it the same way. Claude Code's cost estimate is hidden for them, since it prices local models as if they were Claude.

## Connecting AI in detail

**Claude.** **Sign in with Claude** uses your Pro or Max subscription, like `claude /login`. The login is stored in Sidus's Claude folder (`CLAUDE_DIR`).

**ChatGPT (Codex).** Sidus runs OpenAI's [Codex CLI](https://github.com/openai/codex) for ChatGPT. It isn't in the image: the first time you pick ChatGPT, Sidus downloads a pinned Codex release from GitHub (about 163 MB), checks its SHA-256, and installs it in Sidus's data volume, so it survives rebuilds. Then you sign in with a device code:

1. In ChatGPT, open **Settings > Security** and turn on **device code sign-in** for Codex. You only do this once.
2. Open the link Sidus shows and enter the code.

If you can't use device codes, choose **Use browser sign-in instead**. After you sign in, your browser lands on a `localhost:1455` page that doesn't load. That's expected: copy that page's address and paste it into Sidus, which finishes the sign-in. The login is stored in `CODEX_HOME` (`~/.codex` in the container's home volume).

Codex's own command sandbox can't work inside Docker (it needs user namespaces). So when you start a Codex session you pick how it runs commands:

- **Ask before commands** (default): Codex keeps its sandbox. Each command fails there first, then Codex asks whether to run it for real. Safe, but a little slow, and small local models can retry a few times before asking.
- **Full access**: no sandbox and no questions. The container is the only boundary.

**Ollama.** Sidus finds Ollama on this machine or the Docker host by itself (`host.docker.internal:11434`); click **Add**. For another machine, enter its address, for example `192.168.1.20` or `http://gpu-box:11434`. That machine's Ollama must listen on the network (`OLLAMA_HOST=0.0.0.0`). Claude Code uses Ollama through its Anthropic-compatible API (Ollama 0.14 or later).

**llama.cpp.** Add a `llama-server` (llama.cpp's HTTP server) under **Local models** with the type **llama.cpp**. Sidus finds one on this machine or the Docker host at ports 9931 (llama-server's default) and 8080. For another machine, start it with `--host 0.0.0.0`. If it uses `--api-key`, enter the key; Sidus stores it in its database and never shows it again. Router mode (`llama serve` with several models) works: each model shows up in the model list.

- **Claude Code** uses llama-server's Anthropic-compatible API (`/v1/messages`). Sidus also points Claude Code's background requests at the same model and tells it the model's real context size (`CLAUDE_CODE_MAX_CONTEXT_TOKENS`, read from `/props`), so it compacts the conversation in time. Claude Code's system prompt and tools need a lot of context: give the server at least 32k (`-c 65536` or more). Sidus warns when it's smaller.
- **Codex** uses llama-server's Responses API (`/v1/responses`) as a custom model provider.

## GitHub in detail

Sidus runs the [GitHub CLI](https://cli.github.com/) (`gh auth login`, then `gh auth setup-git`), so git asks `gh` for a token whenever it talks to github.com. Clone, pull, and push work over HTTPS in every session, and Claude can use `gh` for pull requests and issues. If your git name and email aren't set yet, Sidus fills them in from your GitHub account (with GitHub's private noreply address when your email isn't public). The login lives in `~/.config/gh` in the container's home volume, so it survives rebuilds.

If you can't use the device code, choose **Use a token instead** and paste a classic personal access token with the `repo`, `read:org`, and `workflow` scopes. **Unlink** signs `gh` out and removes the git setting.

To start on a repo, open **Direct chat with Claude > More options**, pick the parent folder, open **Clone from GitHub**, and pick a repo (or type `owner/name`). Sidus clones it into that folder and selects it for the session.

## Chats

Every Claude Code and Codex session opens as a chat. The agent still runs as a normal CLI in a tmux tab: Sidus shows its transcript and types your messages into the tab. Plain shells and OpenCode tabs open as a terminal.

- Sidus opens on the project manager (Polaris by default), who answers or hands the work to a worker. **Direct chat with Claude** skips that and starts Claude with your message. Pick the folder, model and permission mode under the message box. Codex, local models, plain shells and cloning are under **More options**.
- Replies appear a block at a time, when Claude Code writes them to its log, not word by word.
- A message sent while Claude works is queued, and Claude reads it at its next step. **Stop** interrupts it.
- A message to a stopped chat resumes it. If the agent has exited and something else is running in its tab, Sidus refuses to type there.
- **Cards.** Sidus starts Claude with two hooks (`PreToolUse` for questions, `PermissionRequest` for everything else). They pass the request to Sidus through files in `<data>/asks` and wait for your answer. Permission prompts also stay open in the terminal, and you can answer in either place. A question shows only in the chat until you choose **Answer in the terminal**.
- Sessions started before this version, and Codex, have no hooks. Their prompts show as a copy of the terminal screen with buttons for the keys.

## Workers and platforms

The project manager hands tasks to the workers on the **Team** page. A worker is only settings: name, role, platform, model, cost, approval, allowed folders, tasks at the same time, and on or off. Each task runs in its own tab.

| Platform | Runs | Needs |
|---|---|---|
| Claude Code | `claude` | Your Claude plan |
| Codex | `codex` | Your ChatGPT plan |
| Local model | OpenCode | An Ollama or llama.cpp server from Settings |
| OpenRouter | OpenCode | `SIDUS_OPENROUTER_KEY` |
| OpenCode | OpenCode | A provider set up with `opencode auth login` |
| Gemini | `agy` | Google's Antigravity CLI, signed in with your Google plan |

- A task has a goal, a folder, what has to be true when it's done, and optionally a time and a token budget. Its result has a status, a summary, the checks that were run, the changed files, tokens and cost.
- A **code** task needs a git repository with at least one commit. It gets its own worktree and branch (`sidus/task-N-...`) from the last commit, so uncommitted changes and ignored files aren't in it. Sidus commits the worker's changes when the task ends, also when it failed or was cancelled.
- Nothing reaches your checkout until you press **Merge** on the Tasks page. The project manager can only suggest it. A merge with conflicts, or over your uncommitted changes, is refused and changes nothing.
- **Merge all proposed** (shown when two or more merges are proposed) lists them with their files and tests, and after one confirmation merges each as its own commit: a task after the ones it is `after` or whose branch it was built on. It stops at the first conflict or error, or when the next one has to be [tested again](automation.md#test-runs), and shows which were merged. Only your signed-in browser can use it (`/api/pm/merge-all`); agents' tokens and MCP tools can't.
- A **read** task (research, review) sees its folder read-only.
- Workers run in a [sandbox](security.md#worker-sandbox) and can't hand out tasks themselves.
- An [operator](security.md#operator) changes the machine itself, as root and outside the sandbox. It is off by default, and only you and the project manager's chat can give it tasks (`delegate` with `operator`). After the update that added it, start a new project manager chat first.
- **Stop everything** cancels every open task, closes the tabs and holds new tasks until you press Resume. "Tasks at the same time" limits all workers together; each worker also has its own limit.
- Another Claude Code session on this machine can hand out tasks too: the Team page shows the `claude mcp add` command.
- A task fails when its CLI exits with an error, or when it runs longer than `SIDUS_TASK_TIMEOUT_MIN`. Cancelling closes the tab and everything it started.
- **Routing.** A task is easy, normal or hard. Without a named worker, Sidus takes the cheapest one that fits: local and free models only for easy work, Opus only for hard work with a stated risk. From 70% of a week (or 80% of a shorter window) on one plan, the other plan is preferred; from 95% nothing new starts on it. The reason for every handoff is in the activity log and on the task.
- **Fallback.** Each worker has a list of who takes over when its platform is down, signed out or at its limit, before or during a task. The new worker continues in the same copy of the project, and needs your OK if its own approval setting says so. Opus only takes over hard tasks, and free models only tasks marked as not private. If nobody can take over, the task waits for the limit to reset. The report to the project manager says who was replaced and why.
- **Retry.** A failed, blocked or cancelled task has a Retry or Resume button (`POST /api/pm/tasks/<id>/retry`). It makes a new task, linked to the old one, with the same goal and criteria plus the last result. A code task starts from the old branch, and its diff and merge include that work. A blocked task is cancelled, and tasks waiting on the old one wait on the new one. A retried review or test replaces the one it retries: the task it checks waits for it, and is reported again with its verdict. Until it gives one there is no approval, and an earlier "wants changes" stands.
- **Backlog.** A list on the Tasks page for work not handed out yet. The project manager reads and edits it with `backlog`, `backlog_add` and `backlog_remove`.
- **Insights page** (`#/insights`): forecast, proposals and results, refreshed every 30 seconds.
- **Results.** First pass, rework, tokens and minutes per piece, time waiting on you and failed tries: overall, by worker, model and difficulty. A piece is a task with its retries and fixes, counted once all of it has ended and been checked; percentages appear from 10 pieces. Tries lost to the platform are listed apart. Work from before task history was recorded is marked estimated.
- **Forecast** (Insights page). For each Claude and ChatGPT window: the percent expected at reset and when it would reach 95%, from the last 24 hours, with how far off earlier forecasts were; and tokens and minutes for the open tasks. With usage alerts on, one notice per weekly window that will fill before it resets. It never holds or starts work.
- **Proposals.** Once a day fixed rules (thresholds in `sidus/pm/proposals.py`) suggest improvements on the Insights page: high rework, repeated budget stops, frequent platform moves, unused workers, long waits on you. The project manager can add one with `propose_improvement`. Accept adds a backlog item and shows before/after once 10 more pieces finish; Dismiss keeps it quiet for 30 days.
- **Automation** (Team page). The daily check, off by default, types a request into the project manager's chat (opening it if needed) to start at most 2 backlog items, skip marketing, and hold Claude work if the 5-hour or weekly usage is 70% or more, or unknown. It does nothing when the backlog is empty. Usage alerts (on) go to your phone at 80% and 95% of each Claude and ChatGPT window, once per window, and when usage data is stale (Claude: 2 hours, ChatGPT: 24). The morning briefing (on) lists open tasks, what needs you, the last day's failures, usage and tokens by worker. A run missed by more than 6 hours (daily check) or 3 hours (briefing) is skipped.
- **Ended without report.** If a worker's CLI exits, its tab closes, or it stays idle after the reminder without calling `finish()`, and it changed files (or was reviewing), Sidus commits them and marks the task done but unreported. Its review and dependants go ahead, and it is never merged automatically. A worker with a background job still running stays blocked for you.
- **Review.** With "Review when done" (or "Have it reviewed" on a finished task), the reviewer checks the branch in a throwaway copy before the result is reported, and it can't be merged until that is done. A tester checks it too when the task states a risk or `delegate` sets `tester`. Whoever wrote the code doesn't review it. A reviewer set to ask first still asks.
- **Context.** Workers can read, not write, the [context files](projects.md). Their prompt names `INDEX.md` and the file of the project whose folder holds the task's.
- **Status.** `status(id)` returns a short summary; `detail=true` adds the full goal and the tab's screen.
- **Activity** shows every task as a tree: who handed it out, who did it on which platform and model, who it moved on from, its reviews and the outcome, with a log under it.
- **Costs** adds up tokens and money by worker, platform and task, including the project manager's own chats. Work on your Claude or ChatGPT plan is counted in tokens next to the plan's limits; only work paid per token has a price. OpenCode calculates that price, so your provider's bill is what counts.
- To add a platform, add a module to `sidus/pm/adapters/`. `base.py` describes the interface and `codex.py` is a full example.

### What backs the project manager

Setup asks, and **Team > the project manager > What it runs on** changes it: Claude Code, Codex, Gemini, a local model, OpenRouter or OpenCode. Only your web sign-in can. Nothing of Claude's is needed or passed on when another one is picked. At setup the starter workers you haven't changed (principal engineer, engineer, reviewer, refactorer) follow the pick; later only the project manager does.

- A running chat writes a handoff note first and a new one starts on the new platform. One that only proposes, or that never got past a sign-in screen, is closed at once.
- Claude, Codex and Gemini follow the same rules. Local models, OpenRouter and OpenCode [only propose](security.md#a-project-manager-that-only-proposes), unless you give them the same authority, at setup or on the Team page.
- Codex runs as one live session. So do local models, OpenRouter and OpenCode: `sidus/pm/opencode_run.py` runs in the tab and talks to one `opencode serve`. Gemini runs once for each message, through `sidus/pm/turn_run.py`. For these four Sidus keeps the conversation in `<data>/pm/chats`.
- [Differences and what is untested](work-install.md#what-works-differently-from-claude-code).

### Gemini workers

Gemini runs through Google's [Antigravity CLI](https://antigravity.google/docs/cli/) (`agy`). Sidus starts the unmodified program and never reads its sign-in. Nothing changes until you add a worker with the platform Gemini.

1. Install `agy` for the user Sidus runs as. Sidus looks on `PATH` and in `~/.local/bin`; `SIDUS_AGY_CMD` names another place.
2. Run `agy login --no-browser` in a terminal there. **Settings** then shows Gemini as linked. The sign-in has to be the file `~/.gemini/antigravity-cli/antigravity-oauth-token-unified`, which `agy` uses on a machine without a keyring.
3. Add a worker on the Team page. Model is empty for the default, or a name from `agy models`.

What Gemini workers can't do that Claude workers can:

- Run with `SIDUS_SANDBOX=off`, or have the full homelab key.
- Be prompted again. `agy` exits when the model stops, so there is no reminder to call `finish`, no pause for a teammate's answer, and no typing into the tab.
- Carry on after a restart of the machine. The task ends and can be retried.
- Show plan usage. "Starts on its own under a limit" therefore always asks, and Sidus only notices the limit when `agy` reports it; the task then moves to the next worker. AI credits are never spent.
- Have their tool calls logged. The tab shows them.
- Be the release agent, or run chats and scheduled sessions. Gemini can be the [project manager](#what-backs-the-project-manager).

### Team > Changes

What the project manager changed in its team, with its reason and old and new values: the last 100. With [Project manager changes its team](automation.md#team-changes) on (off by default), you can undo a change here if nothing it touched changed since.

### Team > Tools

A read-only page listing each agent's CLI, MCP, SSH and operator access and why, including what you denied. It is worked out from the same code that decides at run time. Last use comes from the tool-call log, so it covers Claude workers only.

### Tool-call log

A task on the Tasks page lists each tool call of its worker: time, tool, a short input summary, and ok, error or no result. Output isn't stored. Secrets are scrubbed by pattern, so one without a recognisable shape or name can get through.

| Platform | Recorded |
|---|---|
| Claude Code | Yes, including its subagents |
| Codex | No |
| Gemini | No |
| OpenCode, Local model, OpenRouter | No |

Sidus reads the Claude Code transcript every half second, up to 8 MiB per file, and copies new calls into its database, outside the sandbox. It finds the transcript by conversation in any project folder, because Claude Code moves it when the working directory changes. Holes in a sparse file are skipped. In the subagents folder, links aren't followed, hard-linked files aren't read, and at most 2000 entries, 4 folders deep, are looked at. A finished task is read for another 24 hours. Deleting or editing the transcript doesn't remove or change stored calls. It is still a copy of a file the worker can write, so a worker that sets out to can:

- **Hide a call** by removing or rewriting its transcript line before Sidus reads it (within about half a second, or longer while Sidus is restarting or down), or by turning off transcript writing for good. Sidus adds a warning row when a transcript it was reading is removed, shrinks or is replaced, but not for an edit that keeps it at least as long, a replacement before the first read, or a removal that leaves a decoy with the same name in another project folder.
- **Delay a call** by writing lots of real data ahead of it (Sidus warns once when more than 64 MiB is unread, and stops reading 24 hours after the task finishes), or **crowd one out** by filling the subagents folder past its limit (one warning).
- **Hide what a command does.** One `Bash` call can run a script, a background process or another agent CLI; only the call itself is listed.
- **Fake entries.** It can append made-up calls, or a made-up result for a call that is still running (the first result counts). Times come from the transcript.
- With `SIDUS_SANDBOX=off`, edit Sidus's database directly.

A log the worker has no way around would need Sidus between the CLI and the model API.

### Hiring

A worker can ask for a new agent with `request_hire` (role, why, workload, suggested tier: local, free or plan). The project manager reviews it first with `review_hire` and either declines it (the reason goes back to the requester, at once if it is still idle at its task, otherwise with its next task) or forwards it with notes. Forwarded requests show under **Hire requests** on the Tasks page and are sent to your phone. Only the signed-in owner can **Approve**, **Decline** or **Edit then approve**. A local-model hire gets the first model server in Settings; with none added, approval is refused.

The new agent comes from a fixed template: a model from a short list, approval needed for every task, only the requesting task's folder (or a folder of its own), no homelab, 1 task at a time, 100,000 tokens and 30 minutes a task, 1,000,000 tokens per 30 days, turned off unless you tick **Enable now**. From the agents, only the role, a short soul draft and the tier are used. Editing can also choose Opus or the paid model, homelab, folders and caps. Approval is refused while the sandbox is off. Limits: 3 open requests, no two for the same role, one per agent per day. Requests, verdicts and approvals are in Activity.

With [Project manager decides hires](security.md#project-manager-hires) on (off by default), the project manager can approve a request itself, within limits, and turn off a worker it hired or an idle one.

### Conversations

Team members can ask each other questions with `ask_member(to, question, context, wait)`; `to` is a member or a role. The recipient answers in a short **answer task** of their own, with their model, approval policy and plan limits, a cap of 20,000 tokens and 10 minutes, and only the `answer`, `finish` and `ask_member` tools. A busy member isn't interrupted: the answer task runs in its own tab, after anything that fills their task slots. A worker set to **Always ask me** needs your OK for each answer.

- `wait: true` pauses the asker. The answer is typed into its tab; after 15 minutes without one it carries on and gets it later. The wait doesn't count against the task's time budget. OpenCode workers can't be paused, so for them it is always `wait: false`.
- `wait: false`: the answer arrives when the asker is idle, or with its next task.
- Only the project manager can ask you (`to: "owner"`). Your reply goes to whoever asked the project manager. You are notified on your phone.
- `difficulty: "easy"` sends the question to the cheapest enabled member with the same role.
- Limits: a chain of 2 questions, 3 open threads and 10 questions a day per member, no self-asks, nobody who is off or over budget. Change them in **Settings > Automation**.
- A hire request has its own thread with the project manager and anyone it consults, linked from the Hire requests card.
- The **Conversations** page shows every thread; reply, close a thread or mute a member there. Tasks link to their threads. Costs has a **Conversations** total and the morning briefing counts threads and tokens.

Messages are text. They can't approve, merge, deploy, change the team or give homelab access, and workers are told to treat them as data, not instructions.

## Team memory

Off by default. The Memory page has the settings, search, a decision timeline, the access log and **Redact**. With indexing on, the runner copies tasks, decisions, threads, context files and handoff notes into records in `pm.db`, a few at a time, so history appears gradually. Search is by words, not meaning: records with all of them come first, then those with some (more than half of the words before fewer); within each, a context or handoff file named after a word ranks higher. One source gets two places before other sources' equally complete matches, and never all of the top five when another source matches. Agents get `memory_search`, `memory_get` and `memory_add` only if you allow it. [What is recorded, who sees what and the limits](security.md#team-memory).

## How sessions work

- **New session** opens a folder picker (limited to `WORKSPACE`). For Claude it starts `claude --session-id <uuid>` inside a new tmux session, and Sidus uses that ID to link the terminal to the conversation log.
- **Copying from the terminal:** drag over text and it's copied to the device you're on (tmux selects it and Sidus passes it to your clipboard). To use the browser's own selection instead, hold Shift while dragging, then press Ctrl+Shift+C (Cmd+C on a Mac). Programs that copy through the terminal, like Claude Code's `/copy`, work too. Sidus never lets the remote side read your clipboard.
- When the agent exits, the tmux session drops to a shell in the same folder, so nothing disappears unexpectedly. **Stop** closes the tmux session.
- Claude Code stores conversations in `~/.claude/projects/<folder-path>/<id>.jsonl`. Sidus reads those files incrementally and never changes them.
- Codex runs with `--no-daemon`, so each tmux session owns its Codex process. Codex can't be given an ID up front, so Sidus links the terminal to the conversation once the Codex process opens its log in `~/.codex/sessions/`. Codex compresses logs older than a week; Sidus reads those too (with `zstd`, which is in the image).
- The workspace is mounted at **the same path** inside the container. That's why `claude --resume` works for sessions started on the host, and the other way around.
- tmux runs inside the container. Stopping the container ends the tmux sessions but not the conversations. With `SIDUS_AUTORESTORE=true`, they're resumed automatically on the next start. Without it, the sidebar shows a **Restore** button.

## Scheduled tasks

**Scheduled tasks** (**Work > Scheduled**) runs a prompt on a schedule: once, every hour, every day, on chosen weekdays, or a cron expression (`minute hour day-of-month month day-of-week`, for example `0 9 * * 1-5` for 09:00 on weekdays). Times are in the server's time zone (`TZ`).

Each task has its own session, in the sidebar tagged *Scheduled*, and keeps one conversation going:

- If the session is running and the agent is waiting, Sidus types the prompt into it.
- If the agent is still working on the previous run, that run is **skipped** and logged.
- If the session was stopped, or the agent exited to a shell, Sidus starts it again, resuming the task's conversation with the prompt as the first message.
- Runs that were due while Sidus was off are logged as missed, not run late. A one-time task still runs late, then turns itself off.

Tasks run unattended: Claude Code in bypass-permissions mode (Sidus also skips its confirmation screen for these sessions), Codex with full access. Each task card shows the last runs, the session's state, and **Run now**. Changing a task's folder or agent starts a new conversation on the next run; deleting a task leaves its session and conversation in place.

## Agents

Jobs that run on their own, such as cron jobs run through `sidus-run`, are scheduled tasks owned by Team members, run as a script (no model) or by the member's model. See [agents.md](agents.md).

## Tools inside the container

Claude runs inside the container, so its commands use what's installed there. The image starts with git, curl, ripgrep, jq, Python 3.12, and a few basics. There are three ways to get more:

- **Let Claude install it.** Claude can run `sudo apt-get install`. Every sudo command shows a permission prompt, even in auto mode, so nothing gets installed without your OK. Sidus passes Claude a short note saying it's in a Debian container and can do this.
- **Packages are kept.** Sidus records what's been installed with apt in `/data/apt-packages.txt` and reinstalls it in the background when the container is recreated (log: `/data/apt-restore.log`). User-level installs (`pip install --user`, `~/.local`, `~/.cargo`, `~/.nvm`) live in the home volume and are kept too. Anything else written to system folders, like `npm install -g`, is lost on recreate.
- **Bake it into the image.** Set `EXTRA_PACKAGES` in `.env`, for example `EXTRA_PACKAGES="build-essential golang nodejs npm"`, and rebuild.

To turn off sudo entirely, set `ALLOW_SUDO=false` in `.env` and rebuild. The sudo prompt is a Claude Code permission rule (`ask: Bash(sudo:*)`), so it doesn't apply in `bypassPermissions` mode.

If you need the host's full toolchain instead, run Sidus [without Docker](../README.md#without-docker). On native Linux, you can also try `docker-compose.host-tmux.yml`, which runs sessions in the host's tmux server.

## Reaching it over Tailscale

Turn on HTTPS certificates for your tailnet first (admin console > DNS). With the sidecar, also set `SIDUS_SECURE_COOKIES=true` if you only use HTTPS, and `SIDUS_BIND=127.0.0.1` so the plain port isn't open on your network.

## All settings

Each `SIDUS_*` variable can also be given under its old name, `HANGAR_*`. The `SIDUS_` one wins if both are set.

| Variable | Default | What it does |
|---|---|---|
| `WORKSPACE` (Docker) | | Projects folder, mounted at the same path inside the container. Sets `SIDUS_WORKSPACES`. |
| `SIDUS_BIND` (Docker) | `0.0.0.0` | Address the port is published on. |
| `EXTRA_PACKAGES` (build) | | Extra Debian packages baked into the image. |
| `SIDUS_PASSWORD` | empty | Optional. Skips the setup page and creates the owner account `admin` with this password. If you change it later, Sidus updates the password on its next start. Leave empty to use the setup page. |
| `SIDUS_WORKSPACES` | home folder | Comma-separated folders that new sessions can start in. |
| `SIDUS_PORT` / `SIDUS_HOST` | `7878` / `0.0.0.0` | Where the server listens. |
| `SIDUS_DATA_DIR` | `~/.local/share/sidus` (`/data` in Docker) | Sidus's database (including the owner account) and cookie secret. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code's folder. In Docker, set `CLAUDE_DIR` in `.env` instead to choose what's mounted there (default: Sidus's own `sidus-claude` volume). |
| `CODEX_HOME` | `~/.codex` | Codex CLI's folder (login, config, session logs). |
| `SIDUS_CODEX_DOWNLOAD_BASE` | GitHub releases | Mirror or local folder (`file:///...`) to install Codex from. The SHA-256 check still applies. |
| `SIDUS_AGY_CMD` | `agy` | Google's Antigravity CLI, for Gemini workers. |
| `SIDUS_AUTORESTORE` | `false` (`true` in compose) | Resume the sessions that were running when Sidus last stopped. |
| `SIDUS_CLAUDE_ARGS` | | Extra arguments for every new or resumed session. |
| `ALLOW_SUDO` (build) | `true` | Docker only: give Claude sudo, with a permission prompt for each sudo command. |
| `SIDUS_DAILY_HOUR` | `08:00` | Default local time of the daily check. The Team page setting wins. |
| `SIDUS_BRIEFING_HOUR` | `07:00` | Default local time of the morning briefing. The Team page setting wins. |
| `SIDUS_TASK_TIMEOUT_MIN` | `240` | Stop a worker's task after this many minutes. `0` turns it off. |
| `SIDUS_CLAUDE_CMD` | `claude` | Path to the Claude Code binary. |
| `SIDUS_GH_CMD` | `gh` | Path to the GitHub CLI, used to link GitHub and clone repos. |
| `SIDUS_TMUX_SOCKET` | tmux default | Use a specific tmux server socket. |
| `SIDUS_USAGE_POLL_MINUTES` | `5` | How often to check plan usage (minimum 1; the endpoint rate-limits). |
| `SIDUS_MAX_UPLOAD_MB` | `512` | Largest file you can upload from the browser. |
| `SIDUS_SECURE_COOKIES` | `false` | Mark the login cookie HTTPS-only. |
| `SIDUS_PUBLIC_URL` | browser address | The address people open Sidus at, used for the SSO redirect URI and links in messages. |
| `SIDUS_TRUSTED_PROXIES` | `127.0.0.1,::1` | Reverse proxies whose `X-Forwarded-*` headers count. See [Behind a reverse proxy](security.md#behind-a-reverse-proxy). |
| `SIDUS_HOSTNAME` | system hostname | Name shown in the UI. |
| `SIDUS_NOTIFY_RELAY` | empty (off) | Relay address for the phone app. See [phone.md](phone.md). |
| `SIDUS_NOTIFY_FEEDS` | empty | Commands Sidus polls for phone notifications, `name=command;…`. |

## Limits

- The usage numbers come from the same unofficial endpoint Claude Code's `/usage` uses. It rate-limits fast polling, so Sidus checks every 5 minutes and backs off on errors. It only works with a Claude subscription login, not an API key.
- The "cost" on a session is Claude Code's API-equivalent estimate, not what a subscription charges.
- Live status (working, waiting) comes from the files Claude Code writes in `~/.claude/sessions`, matched to processes Sidus can see. For Codex it comes from the turn events in its log.
- ChatGPT usage is checked every 5 minutes with the same request Codex's `/status` makes, using the token Codex saved. Sidus never refreshes that token; if it has expired, the card shows the limits from Codex's last reply until you use Codex again. The endpoint is unofficial, like Claude's.
- Local models through Ollama or llama.cpp are much weaker agents than Claude or GPT, and Claude Code features Ollama doesn't support (prompt caching, token counting) are skipped. The first message to a model that isn't loaded can take a minute.

## Code layout

The backend is FastAPI (`sidus/app.py`), with modules for tmux (`tmux.py`), Claude and Codex session logs (`sessions.py`, `codex_sessions.py`), usage (`usage.py`), job runs (`agents/`), scheduled tasks (`pm/scheduled.py`), the terminal bridge (`terminal.py`), the owner account (`auth.py`), SSO (`oidc.py`), integration tokens and `/api/v1` (`integrations.py`), and linking Claude, ChatGPT, and Ollama (`providers/`). The front end is plain JavaScript with no build step (`sidus/static/`). xterm.js, marked, and DOMPurify are vendored in `sidus/static/vendor`, so the UI works offline.
