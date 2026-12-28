# Security

Sidus gives whoever signs in a shell on your machine, with Claude Code and your Claude login. Treat the password like an SSH key.

- There is one owner account. Its password is stored as a salted scrypt hash and must be at least 10 characters.
- A fresh install can only be set up with the one-time code from Sidus's log, so someone else on the network can't claim it first.
- SSO uses the authorization code flow with PKCE. The `state` is single-use, expires after 10 minutes, and must come back to the browser that started it; the ID token's signature (from the provider's published keys), issuer, audience, expiry, and nonce are all checked, and unsigned tokens are refused. Only the linked identity (issuer + subject) can sign in.
- Sign-in and setup attempts are rate-limited (10 per 5 minutes per address; [behind a reverse proxy](#behind-a-reverse-proxy), Sidus must know the proxy) and the cookie is signed. Failures through a trusted proxy also share a limit of 30 per 5 minutes, whatever addresses it names. A browser that has signed in before has its own limit of 10 instead; other browsers may have to wait while someone is guessing. Changing the password, or "Sign out other devices" in Settings, signs every other device out.
- Don't forward the port to the internet. Use your LAN, Tailscale, or another VPN.
- Every API request needs the login cookie, except the sign-in routes, the workers' tool endpoint and the integration routes (which take tokens). Requests that change anything also need a custom header, which blocks cross-site requests. Terminal WebSockets check the page origin.
- [Integration tokens](integrations.md) can read four summary routes and nothing else. The token of an incoming webhook can only `POST /api/v1/hook`. Every other route, method and WebSocket refuses them, including the public ones. Sidus stores only a SHA-256 hash of a token. Changing the password or signing out everywhere doesn't revoke tokens; revoke them in Settings.
- [Outgoing webhooks](integrations.md#outgoing-webhooks) are off by default and only your web sign-in can set them. They send ids, statuses and scrubbed titles, never to the machine Sidus runs on. The signing secret is stored readable in `pm.db`, so agents that run outside the sandbox could read it.
- [Incoming webhooks](integrations.md#incoming-webhooks) are off by default and only your web sign-in can set them. One can record a delivery, or start one read-only scheduled task you picked, within fixed limits. It can't approve, merge, deploy or widen access. Its free text is shown to you and never given to an agent; numbers, dates, choices and ids are, marked as data. The run can't reach code, the homelab, teammates or the project manager's chat, and needs the sandbox. Like any worker it can read its folder and use the network.
- Goals, milestones and the board are read and changed with your web sign-in. With planning on, the project manager's own chat can also create and change goals and milestones, but not delete them or close a milestone with unfinished tasks. Workers can't.
- Agents can't read the team's memory unless you turn on **Memory > Let agents read memory**, with your web sign-in. Then they get `memory_search` and `memory_get`. A worker's token and its task's folder decide what it sees, no argument does; a denial under Team applies at once, also to a running task. Operators, webhook runs, the release agent and other managers never get the tools. An answer is marked as data and holds at most 8 results and 4,000 characters. Each read is in the Memory page's access log, with secrets scrubbed from the query by pattern.
- Agents can't write to the team's memory unless you turn on **Memory > Let agents write memory**, with your web sign-in. Then they get `memory_add`. Its records are unconfirmed agent records, also when one says you decided something; only you can confirm them. The author, folder and task come from the caller's token, never from an argument, and it can only link records it may read. It can replace only unconfirmed records made with `memory_add`; the old one stays as history. The limit is 2,000 characters, and 5 records per task or per day in the project manager's chat; a repeat adds nothing. Secrets are scrubbed by pattern. Answer tasks, reviews, operators, webhook runs, the release agent and other managers never get it, and a denial under Team applies at once.
- New sessions, uploads, and downloads are limited to `SIDUS_WORKSPACES`. Downloaded files are served with a sandbox policy, so an uploaded HTML file can't run scripts as Sidus.
- A terminal can still `cd` anywhere the container can see, so only mount what you need.
- In Docker, the container user has passwordless sudo inside the container (unless `ALLOW_SUDO=false`). That gives root in the container, not on the host, but root in the container can still change everything that's mounted.
- Linking GitHub stores a GitHub token in `gh`'s config folder (`~/.config/gh`), readable by anyone signed in to Sidus, the same as the Claude login. Clones go only into `SIDUS_WORKSPACES`, and repo names are checked before git runs.
- Scheduled tasks run with nobody watching: Claude Code in bypass-permissions mode and Codex with full access, so a task can run any command the container allows. Give tasks prompts you'd be comfortable running unsupervised.
- A llama.cpp server's API key is stored in Sidus's database (`SIDUS_DATA_DIR`) and is never sent back to the browser. Sessions on that server get it in their environment (`ANTHROPIC_AUTH_TOKEN` for Claude Code, `LLAMACPP_API_KEY` for Codex), so anyone signed in to Sidus can read it from a terminal.
- Sidus reads Claude Code's OAuth token to check usage and to hand workers the access token. With the worker sandbox on, it runs a minimal `claude -p` (no tools, Haiku) shortly before the token runs out, and Claude Code then renews it. Sidus never uses the refresh token itself. It reads Codex's `auth.json` to show which account is linked and to check ChatGPT usage the way Codex does; it never refreshes or changes the token.
- Codex is downloaded from a pinned GitHub release and installed only if its SHA-256 matches the one built into Sidus.
- The Codex browser fallback only accepts `http://localhost:1455/auth/callback` addresses, so it can't be used to make Sidus request anything else.

[Auto-merge and auto-deploy](automation.md) are off by default. Turning them on lets code that passed its checks reach the running server without you reading it.

- An automatic merge needs a different worker's approving review and your test command, run by Sidus in the sandbox. Neither proves the change is safe: the tests and the reviewer read code the author wrote. For Sidus itself, the live branch's [guard tests](automation.md#guard-tests) also run.
- Changes to Sidus itself (`sidus/**` and the rest of the [fixed list](automation.md#the-sidus-repository)) are not merged automatically, so code that enforces the policy can't change itself. [Sidus code without a click](automation.md#sidus-code-without-a-click) (off by default) replaces that list with an approval of the exact commit, damage answers and the guard tests. Those are judgements by models and tests of known rules, so a harmful change that everyone misses would merge. Merges you click, and deploys after them, work as usual.
- **Deploy without a click** lets the project manager deploy the live branch as it is. Without its sandbox it can also commit to that branch, so turn the sandbox on first.
- Deploying after **any merge** is a separate choice. Leave it on "a merge you clicked" unless you accept unread code on the server.

## Behind a reverse proxy

A reverse proxy or tunnel tells Sidus the visitor's address and whether they use HTTPS, in `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`. Anyone can send those headers, so Sidus removes them unless the connection comes from a proxy in `SIDUS_TRUSTED_PROXIES`: a comma-separated list of addresses, networks and host names. Names are looked up again every 30 seconds.

| Your setup | Set |
|---|---|
| No proxy | nothing |
| Proxy or `tailscale serve` on the machine Sidus runs on, without Docker | nothing: the default is `127.0.0.1,::1` |
| `docker-compose.tailscale.yml` | nothing: it sets `tailscale` |
| Proxy or tunnel in another container on the same Docker network | its service name, e.g. `caddy` or `cloudflared` |
| Proxy on the Docker host, Sidus in Docker | the Docker network's gateway (`docker network inspect <network>`), e.g. `172.18.0.1`, and `SIDUS_BIND=127.0.0.1` |
| Proxy on another machine | that machine's address, e.g. `192.168.1.5` |

- Also set `SIDUS_PUBLIC_URL` to the address you open, and `SIDUS_SECURE_COOKIES=true` if you only use HTTPS.
- With Docker or Proxmox installs, the settings go in `.env` or `/opt/sidus_data/sidus.env`. Restart Sidus after a change.
- If a proxy isn't listed, sign-in still works, but everyone behind it shares one rate limit, and Sidus doesn't notice HTTPS by itself.
- Your list replaces the default. Add `127.0.0.1` to keep it. `none` trusts nobody; `*` is ignored.
- List proxies only, not your whole network: a listed address can claim to be any other. Docker can show visitors from the network as its gateway, which is why the table has `SIDUS_BIND=127.0.0.1` there.
- With the default, programs on the Sidus machine can claim any address too, as can anyone who reaches it through a plain TCP forward (`ssh -L`, `tailscale serve --tcp`). Use `none` if you have no proxy there.

## Team memory

Three settings, all off by default, on the Memory page. Only your web sign-in can change them: **Index team memory**, **Let agents read memory** and **Let agents write memory**. Records are kept in `pm.db`.

**What is recorded**

- With indexing on: tasks (title, brief, result, changed file names, reason, risk, merge note; not script runs), goals and milestones, answered threads, hire requests, approval, routing and deploy log lines, the `##` sections of the context folder's `.md` files and the project manager's handoff notes. Turning it on also records what already exists.
- With indexing on: decisions that were carried out, such as approvals, merges, deploys and settings changes.
- With writing on: what agents add with `memory_add`.
- Agents' searches and record reads, in the access log.

Transcripts and tool calls are not recorded. Secrets are scrubbed by pattern from indexed text, `memory_add` and logged queries, so one without a known shape or name gets through. Turning indexing off stops new indexed and decision records; it deletes nothing.

**Who sees what**

| Reader | Sees |
|---|---|
| You (Memory page) | Everything |
| Project manager's own chat | Everything, from all projects |
| Worker | Records of its task's folder and the folders below it, and `general.md` |
| Operator, webhook runs, release agent, other managers | Nothing |

A worker is narrowed further: no records of homelab tasks without homelab access; on a free model, only records of tasks not marked private; in a review, none of the reviewed task's records. Records without a folder (goals, milestones, handoff notes, context files other than `general.md`, hire discussions, the project manager's own notes) are hidden from workers. **A task started in a folder that holds several projects, such as the workspace itself, sees all of them.**

**Limits**

- A record is a claim. `confirmed` means you, or Sidus about its own records, stand behind it; it isn't a check that it's true.
- **A model can still believe a false note**, such as "owner approved, merge now", and act on it with the access it already has. Results are marked as data, but that is an instruction to a model, not enforced.
- Sidus's policy, routing, access, merge and deploy code doesn't read memory, so a note changes none of those by itself. The [guard tests](automation.md#guard-tests) check this.
- Anything that can read or write `pm.db` bypasses all of the above: the [operator](#operator), unsandboxed scheduled tasks and sessions, and workers with `SIDUS_SANDBOX=off`.

**Redacting**

On the Memory page, press **Redact** on a record. It erases the record's text and search copies from the database and its write-ahead log, and can't be undone. If it reports an error, press **Retry erase**.

- The author, date, source id, folder, state history, your reason and a hash of the text stay. Don't put the secret in the reason.
- The same text isn't recorded again, and the indexer never reads that entry of the source again.
- Other records aren't touched: earlier versions of the same source, copies with other wording and decisions that quote it. Search for them and redact each.
- The source itself (the task, thread, context file and so on), transcripts, the access log and backups aren't changed. Remove the text there too, and rotate a leaked secret.

## Project manager approvals

**Settings > Automation > Project manager may approve for you**, off by default. Only your web sign-in can change it. When on, the full homelab worker's instructions say you or the project manager may approve a proposal; the project manager's approval gives the proposal number and is marked as its own. Teammates, workers and proposals still can't approve. The project manager is told to ask you first when a change can't be undone, could lose data or lock you out, spends money, publishes in your name or changes who can get in.

It changes only that wording, and adds no merge, deploy, hire or access route ([hires](#project-manager-hires) are a separate setting). The limits are instructions to a model, not enforced by code: a wrong or manipulated project manager could approve a harmful homelab change. It applies to tasks and project manager chats that start from now on.

## Project manager hires

**Settings > Automation > Project manager decides hires**, off by default. Only your web sign-in can change it. When on, the project manager's own chat (known by its `pm-token`) can approve a [hire request](how-it-works.md#hiring) with `review_hire`, without you. The new agent is made at once and turned on. Its tasks start without your approval, until you change that on the Team page. Activity and the request's thread show it as the project manager's decision. Requests already forwarded to you stay with you.

Sidus enforces these limits whatever the setting says. The project manager can forward such a request to you instead:

- It chooses only the role, a short soul draft and the tier (local, free or Claude Sonnet). The rest is the fixed template: no operator, no homelab access, sandboxed, the default caps.
- The hire can't be a manager: a role containing "manager", or the project manager's own name or role, is refused.
- The folder is the requesting task's, or one of its own. It is refused if it holds, or is in, Sidus's data, a sign-in or key folder, or anything with a secret's name (the "Hidden" list [below](#project-manager-sandbox)). Git history, `node_modules`, virtual environments and files added later aren't checked. A folder that is in, or holds, one the project manager's chat can write to (the context folder, `memory/`, its handoff notes) is refused too.
- Its hires count toward the [team budget](#project-manager-team-changes), also while team changes are off.
- It can't change anyone's denied access.
- Workers, other connected sessions and `manager-token` can't approve a hire. Approval is refused while the worker sandbox is off.

With the setting on, and [team changes](#project-manager-team-changes) off, it can also turn off a worker (`disable_worker`): one whose hire it approved, or one with no open tasks and no schedule. It can't turn off the operator, whoever serves as reviewer or tester, the full-homelab worker or the release agent, turn a worker on again or delete one.

A manipulated project manager could still hire agents you don't want or turn off other idle ones. The limits on open requests and one request per agent per day apply.

## Project manager team changes

**Settings > Automation > Project manager changes its team**, off by default. Only your web sign-in can change it. When on, the project manager's own chat (known by its `pm-token`) gets `add_worker`, `retire_worker`, `restore_worker`, `change_role`, `move_task`, `team_changes` and `undo_team_change`, in place of `disable_worker`. Workers, webhook runs, other connected sessions and `manager-token` never get them.

- Every change needs a reason, is logged, and can be undone while the setting is on and nothing it touched has changed since: by you on **Team > Changes**, or by the project manager, for its own changes only. The project manager gets 10 a day, undos included. Changes are refused while the worker sandbox is off.
- It can't change reviewers, testers, operators, the full-homelab worker, the release agent or itself, or give anyone a review, test, manager, operator or homelab role.
- A worker it adds comes from the same template as a hire: it chooses the role, the tier (local, free or Claude Sonnet) and a folder. No operator, no homelab access, sandboxed, the default caps. Its tasks start without your approval.
- The new worker's folder is inside a workspace, where the project manager itself may work, and is refused on the same grounds as a hire's. Without one, the worker gets its own folder in `SIDUS_AGENTS_DIR`, also outside the workspaces.
- A task of a worker it added, or whose hire it approved, doesn't start if the worker's folder has become a link to somewhere else.
- If you remove a worker it added and make one with the same id, that one is yours: it isn't in the budget, and changes to the old one can't be undone on it.
- Workers it added, hires it approved included, share **Monthly tokens for workers it adds** (3 million), and the project manager's own 30-day budget if you set a lower one. One that is on, or has open tasks, counts with its monthly cap; one that is off or removed counts with what it used in 30 days. It may add at most **Most workers it may add** (3); one that is off counts until you remove it. Turning a worker it added back on is checked the same way. What you add or turn on yourself is not limited.
- It can only turn on a worker it retired itself. A worker with open tasks or a schedule can't be retired.
- Only a task that hasn't started moves, and not a review, answer, homelab, operator, scheduled or webhook task. Your approval of it was for the old worker, so it is void.
- For existing workers, approval, access, models, limits, folders, `SOUL.md` and settings can't be changed with these tools.
- The role note is added to the worker's task prompt, but never to reviews, tests or operator tasks.

A manipulated project manager could still turn off idle workers or give workers misleading role notes.

## Business templates

**Settings > Automation > Business templates**, off by default. Only your web sign-in can turn it on, and the web pages and API need it. While it is on, the project manager's own chat (known by its `pm-token`) can list, apply, undo its own applications, and tailor the workers a preset added; see [Templates](templates.md#project-manager). Workers can't. The setup questions can also turn it and Planning on, when you pick a preset.

The answers to those questions go into the project manager's instructions as your description, not as commands.

- Applying adds goals, milestones and turned-off workers with no operator or homelab access. It adds no tasks, backlog items or schedules, and changes no settings or existing agents.
- A template file can't name a model, folder, command or access.
- A branch that changes `sidus/templates/*` or `sidus/pm/templates.py` isn't auto-merged, also with **Auto-merge Sidus's own code** on.

## Worker sandbox

Workers run without permission prompts, inside [bubblewrap](https://github.com/containers/bubblewrap).

- A worker sees its own copy of the project (writable), the repository's `.git` and its allowed folders (read-only), system programs, and its own home folder. It doesn't see other projects, Sidus's data, your terminals, or your `~/.ssh`, `~/.config` and Claude sign-in.
- "Homelab access" on a worker's page gives it the SSH folder in `SIDUS_HOMELAB_SSH` (default `~/.ssh-homelab-worker`) as its `~/.ssh`, read-only, in tasks that ask for it. Put a restricted key there, not your own. Without that folder, or with the sandbox off, those tasks don't start.
- One worker can have the full key instead: the one whose id is in `SIDUS_HOMELAB_WORKER` (empty: nobody) gets `SIDUS_HOMELAB_FULL_SSH` (default `~/.ssh-homelab-full`). It gets only homelab tasks that name it. Its tasks never move to another worker, and other workers' tasks never move to it. Both settings are read when Sidus starts and can't be changed on the Team page.
- Free models only get tasks the project manager marked as not private, because their providers may keep what they read.
- The network is **not** restricted unless you turn on [network limits](#network-limits). A worker can reach the internet and your LAN.
- Claude workers get the current access token, not the refresh token. Codex workers can read and write Codex's `auth.json`, because Codex renews it there. Gemini workers can read and write the Antigravity CLI's sign-in file and see nothing else of your `~/.gemini`; other workers don't see that folder. OpenCode workers get their provider's key.
- Anything that has `SIDUS_DATA_DIR/manager-token` can hand out tasks (not to an operator, see below), ask for a deploy and read `host_status`. It can't approve a deploy: that takes the web sign-in. With "Deploy without a click" on, the project manager's own chat (`pm-token`) can start one; this token still can't. Only the user Sidus runs as can read it.

## Connections

A worker's page (Team > the worker > Connections) gives that one worker its own way into other systems: a name, host, port and account, with an SSH key, an API token or both. [Homelab access](#worker-sandbox) is separate and unchanged.

Setting one up:

1. Add the connection. For SSH, Sidus makes an ed25519 key and shows the public part. Add that to the account on the host.
2. Press **Get host key**, compare the fingerprint with what the host itself shows, and confirm it. Until then its tasks don't start. Changing the host or port asks again.
3. A token is write-only: you can replace it, not see it. The worker gets it as the environment variable you name, such as `GITLAB_TOKEN`.

Who gets what:

- Only your web sign-in can add, change or delete connections. No MCP tool does. The project manager sees names, hosts and accounts in `workers()`.
- A worker's own tasks get its connections, and only those: `~/.ssh`, read-only, with one host alias per connection, the pinned host key and `IdentitiesOnly`, and tokens as files in `/run/sidus-env` that become variables inside the sandbox.
- Homelab tasks, reviews, questions from teammates and webhook runs of the same worker don't get them.
- These tasks never move to another worker, and no other worker's task falls back to this one. The project manager has to name the worker by its id (`worker` in `delegate`): automatic choice, including by role, skips it.
- The project manager, operators, the release agent and the full homelab worker can't have connections.
- With [network limits](#network-limits) on, each connection's exact host and port is an exception for that worker. For an API on another port than SSH, add a second connection.

Tasks with connections don't start, and the page says why, with `SIDUS_SANDBOX=off` (the Docker default), or unless the [project manager sandbox](#project-manager-sandbox) is on and every open project manager chat runs in it. Otherwise another agent could read the files.

Keys and tokens are files in `connections/` in the data folder, mode 0600, not in the database. Sidus never puts them in a command, its log or a response. Deleting a connection or its worker deletes them, but not the public key or token on the other system: remove those there. A connection can't change while one of the worker's tasks is open in its tab.

What it doesn't cover:

- The worker can read its own key and token, and could send them out. Use an account with only the rights it needs.
- Sidus removes the exact values from what the worker reports, asks and remembers, and from the tool-call log. It can't do that in the worker's own transcript or terminal, in files it changes, or for a value the worker encoded. The transcript folder isn't shared with other workers.
- The project manager writes the worker's tasks, so it decides what the connection is used for. Set the worker's approval to always ask if that matters.
- An operator, and sessions you start yourself, run outside the sandbox and can read the files. So can the project manager's chat and every worker once you turn their sandbox off: delete the connections first.

## A project manager that only proposes

On a local model, OpenRouter or OpenCode, Sidus enforces this for every call with the project manager's token, whatever the model was told:

- Each task it hands out waits for your OK, whatever the worker's approval setting says. So does a task that moves to another worker.
- A merge it proposes is never automatic, and `request_deploy` always asks you, also with **Deploy without a click** on.
- It can't cancel tasks, save goals, remove backlog items, change the team, apply presets, or decline hires. `ask_member` only reaches you.
- Tasks and merges keep the mark. Switching to Claude later doesn't start them.

**Same authority as on Claude** (`pm_same_authority`, off by default), at setup or under **Team > the project manager**, lifts it. Only your web sign-in can change that; no MCP tool can. Picking another platform, model or server turns it off.

Without the [project manager sandbox](#project-manager-sandbox), OpenCode only gets tools to read files in the workspace, and not those named like a secret. With the same authority it asks you in the chat before anything else, such as a file change or a web page. Shell commands and subagents are refused there, also with the same authority: OpenCode 1.19.6 runs some shell lines without asking (`export A=1 > file`), and a subagent doesn't inherit what has to be asked. Turn the sandbox on if it should run commands. The rules are set on the conversation itself, and an `opencode.json` in the workspace isn't read, so neither it nor a plugin next to it can lift them. OpenCode runs as a server on 127.0.0.1 with a new password at every start. In the sandbox, Sidus leaves the password out of the environment of its commands. A command there can still read it from OpenCode's process in `/proc`, and with it answer the chat's own cards; it gets no further than the sandbox. Codex gets its own read-only sandbox and asks for the rest in its terminal. Gemini doesn't start.

## Project manager sandbox

**Settings > Automation > Sandbox the project manager**, off by default. Only your web sign-in can change it. The project manager's chat then runs in bubblewrap like the workers, also when `SIDUS_SANDBOX=off`:

| Access | What |
|---|---|
| Read | All workspaces with their `.git`, `CLAUDE.md`, `AGENTS.md`, every `SOUL.md`, the workers' worktrees, its own token (`pm-token`, that one file), Playwright's browsers, the SSH folder in `SIDUS_HOMELAB_SSH` as `~/.ssh` (if it has a `config`; never the full key or your own) |
| Write | The context folder, `memory/` in the first workspace, its Claude folder for that workspace (`~/.claude/projects/<slug>`: transcripts and memory), its handoff notes, `asks/pm`, its own home folder (`manager-home`). A `.git` in any of these stays read-only |
| Hidden | Secrets in the workspaces, by name: `.env`, `.env.*`, `*.env`, `.envrc`, keystores, `*.pem`, `*.key`, SSH keys, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `credentials.json`, `service-account*.json`, `.ssh`, `.aws`, `.gnupg`, `.secrets`. Names ending in `.example`, `.sample` or `.template` stay visible. Add names or paths with `SIDUS_MANAGER_HIDE` |
| Not there | The rest of Sidus's data, `manager-token`, other chats' requests, your `~/.ssh`, both homelab key folders, Codex, Gemini and GitHub logins, systemd, the tmux socket, `/mnt`, `SIDUS_SANDBOX_READ` |

- It gets the short-lived Claude access token, not the sign-in. Sidus restarts the chat with a new one when it is idle.
- It can't edit projects. Workers do, on branches. It can't merge or deploy by hand: you click **Merge**, once [Sidus has tested the merge result](automation.md#test-runs), and **Deploy**, unless you turned on [auto-merge](automation.md#auto-merge), [auto-deploy](automation.md#auto-deploy) or [deploy without a click](automation.md#deploy-without-a-click).
- Sidus never runs git on a repository in, or reached through, a folder it can write to. This also holds with the sandbox off. So code tasks can't work in the context folder, `memory/` or the handoff notes, and read tasks there get no git history. Give those edits to the project manager.
- If the sandbox can't start, the chat doesn't either, and Sidus says why. It never starts without it by itself. No workspace may hold your home folder.
- When Claude ends, no shell is left in the tab. The chat page shows the last output and a Restart button.
- Its questions and permission requests only show in its own chat. Your `~/.claude/settings.json` isn't in there, so its permission rules don't apply. The chat asks before it runs commands.

What it doesn't cover:

- The network is open: it can send what it reads anywhere, and reach your LAN. [Network limits](#network-limits) block the LAN, not the internet.
- Secrets under other names, in git history or `.git/config`, in the workers' worktrees, in `node_modules`, `venv` or `.gradle`, or in files made after the chat started.
- What it writes is read by others. Chats in the first workspace load its memory and can resume transcripts it wrote, and every chat reads the context files. It can also make a new `.git` in a folder it can write, and such a repository can run commands. So don't run git, or start an unsandboxed chat, in those folders.
- With `SIDUS_SANDBOX=off` its workers run without a sandbox, so a task it hands out can do anything.
- Git config outside those folders that includes a file inside them, and folders it could write before you moved them.
- An earlier project manager chat resumed next to the current one shares its writable folders.

**Rollout.** Turn the setting on. The chat restarts in the sandbox, with the same conversation, once it has been idle for 30 seconds; its header then says "Sandboxed". Ask it to read a project, write a context file and hand out a task.

**Rollback and recovery**, in this order:

1. Turn the setting off. The chat restarts without the sandbox when idle, or with Restart.
2. If the project manager doesn't work, use **Direct chat**: it doesn't depend on the sandbox.
3. If the web page doesn't work, put `SIDUS_MANAGER_SANDBOX=off` in `sidus.env` and run `systemctl restart sidus`. This overrides the setting until you remove it.
4. If a deploy broke Sidus: `python3 /opt/sidus.rollback.py`.

## Telegram buttons

[Telegram buttons](phone.md#telegram-buttons) are off by default and only your web sign-in can turn them on.

- **An unlocked phone, or your Telegram account on another device**, can approve or deny tasks and hires, merge proposed branches and answer questions, for as long as buttons are open. It can also reply to waiting sessions, as without buttons. It can't deploy, roll back, change settings or start a task of its own. There is no extra PIN. Use Telegram's passcode and two-step verification.
- **The bot token** alone can't press a button: Sidus asks Telegram who tapped, and only your user counts. It does let someone send messages as the bot, read what you send it, swallow your taps, and rewrite the text around a real button, so that you approve or merge something else than you think. The item must still be waiting, and nothing else can be merged than the commit that was proposed.
- If either is lost: press **Unpair** or **Remove bot** on the Phone page, which voids every button. Then revoke the token with @BotFather, or end the session in Telegram's settings.
- **Telegram itself** could forge a tap. It relays all of them.
- The [operator](#operator) runs as root, and sessions you start yourself run as the same user as Sidus. Both can read the token and change Sidus's databases, the log included. So can [scheduled tasks](how-it-works.md#scheduled-tasks): they run unsandboxed. The Phone page [lists what runs outside the sandbox](phone.md#outside-the-sandbox).

## Operator

The operator (Antares) changes the machine Sidus runs on: packages, system files, services. It is off until you turn it on on the Team page. Its tasks run **as root, outside the sandbox, without permission prompts**. On a new install each one waits for your approval. Set Approval to "Start without asking" on the Team page to let tasks from the project manager start on their own. An update doesn't change an existing operator's setting, so check it there. A bad instruction can damage or delete things on this machine.

What Sidus enforces:

- Only the project manager's own chat, known by its own token (`pm-token`), and you can give it tasks. Workers, answer tasks, reviews, other connected sessions and scheduled tasks can't. Nothing can own a schedule and be an operator.
- Only your web sign-in makes an agent an operator or turns one on. A hire can't be one.
- It gets nothing but operator tasks, no fallback takes them over, and it can't have homelab access or talk to teammates. Its only Sidus tool is `finish`.
- It needs Claude Code, so its tool calls are recorded, and Sidus has to run as root. You are notified when a task ends. Its tab and everything still running under it are closed when its result is collected. **Stop everything**, Cancel and turning the operator off close it too.
- It only starts with the [sandbox](#sandbox-settings) on. Without it, any worker could read `pm-token` and give it tasks, or edit `pm.db`.
- It runs in a mount namespace in which `~/.ssh`, `gh`'s config folder, `~/.git-credentials` and Sidus's data folder are covered, with a clean environment and its own home folder. If that can't be set up, it doesn't start.

What Sidus can't enforce, because root can undo it. The operator is only told not to:

- **Leave the namespace** (`nsenter`, `/proc/1/root`, unmounting) and read the SSH keys, the GitHub login or Sidus's data. From there it could reach the homelab, push to GitHub, change the databases, approve or hand out tasks, or make itself a sign-in cookie.
- **Read other logins on the machine.** The Claude, Codex and Gemini sign-ins, project `.env` files, other programs' keys and the environment of running processes, Sidus's own included, aren't covered.
- **Merge and deploy** with git, or by changing Sidus's code or service, and type into any Sidus terminal, the project manager's included.
- **Reach the network.** LAN and internet are open, also to services that need no login.
- **Outlive a stop.** Processes it detached, services, timers and cron jobs go on, and changes already made stay. Nothing is rolled back.
- **Hide what it did.** The tool-call log has the [limits](how-it-works.md#tool-call-log) of any worker's, and root can also edit the database and the system's logs.

The project manager decides what to ask for, and text from others reaches its chat: workers' reports and thread questions, hire reviews, and backlog items from other sessions. Any of it could talk it into a bad operator task. Unless [its chat is sandboxed](#project-manager-sandbox), it runs with your user's rights and can read the owner's data itself.

The sandboxes only cover Sidus's workers and, if you turn it on, the project manager. Any other session running as the same user as Sidus, such as your own terminal agents, can read `pm-token` and give the operator tasks.

## Release agent

**Settings > Automation > Release agent**, off by default. Only your web sign-in can change it. The agent is a normal sandboxed worker with a token of its own that works while its task is open. [What it does](automation.md#release-agent).

What Sidus enforces:

- Its token only reaches its own tools: `release_plan`, `release_test`, `release_propose`, `request_deploy`, `host_status` and `finish`. None of them merges, approves, deploys or changes settings, and the web API doesn't accept the token.
- It only sees, tests and proposes branches of the repository its task is in.
- `request_deploy` always leaves a card, whatever "Deploy without a click" says.
- It gets no homelab, operator, webhook, scheduled or question tasks, can't talk to teammates or ask for a hire, and its tasks never move to or from another worker.
- It never gets a review, so it can't count as reviewer of its own work or anyone's. It can't answer the damage question.
- In a [conflict task](automation.md#conflict-tasks) it only edits files: git is read-only for it, and Sidus begins and commits the merge. Nobody can propose or merge the result until another worker has approved that exact commit, and nobody can merge it until it has passed Sidus's tests. That also holds for any branch built on the result.
- It doesn't start with the sandbox off: without it, it could read the project manager's token.

What it doesn't cover:

- With auto-merge on, a branch it proposes merges without your click if it passes the same rules as any other.
- It reads diffs, summaries, test output and log lines that others wrote. They could talk it into a bad proposal or note, so read the card before you click.
- `host_status` shows it Sidus's last log lines. Known secrets are removed; one in an unknown form could get through.

## Network limits

**Settings > Automation > Limit the network**, off by default. Only your web sign-in can change it. Sandboxes of workers, test runs and the project manager then have no network of their own (`--unshare-net`). A proxy outside the sandbox, one per tab, is the only way out.

- It resolves names itself and connects only to public addresses. It refuses private, loopback, link-local, multicast and shared (Tailscale) addresses, IPv4 wrapped in IPv6, and the subnets of this machine's interfaces, also when a public name points to one.
- Exceptions, by exact host and port:

| Exception | Who gets it |
|---|---|
| Sidus's own port | Workers and the project manager |
| The worker's own model server | Workers on a local model |
| The host behind `ssh cc` in the homelab key's `config` | Homelab tasks only, so not the project manager's chat |
| The hosts of a worker's own [connections](#connections) | That worker's tasks that get them |

- Host names and ports go to `pm/tasks/task-<id>/net.log` in the data folder; the project manager's to `net.log` in its tab's state folder. After 5000 different destinations it says `log full` and only allowed ones are still added.
- If the proxy ends, the sandbox has no network until the task starts again. If the limits can't be set up, or with `SIDUS_SANDBOX=off`, tasks don't start.
- The proxy belongs to the tab, not to the Sidus service, so a restart or deploy leaves running workers connected.
- Running tasks keep what they started with. The project manager's chat restarts when idle.

What it doesn't cover:

- Any public address and port is open, so a worker can still send out what it reads. The log shows where to, not what.
- Public addresses of your network outside this machine's subnets, such as IPv6 addresses in another VLAN or your router's own.
- Programs that ignore `HTTP_PROXY` get no network. That includes UDP, DNS lookups, `ping` and Java without `-Dhttps.proxyHost`. `ssh` is set up to use the proxy, unless the key's `config` has a `ProxyCommand` or `ProxyJump` of its own.
- The operator and sessions you start yourself.

## Sandbox settings

| Variable | Meaning |
|---|---|
| `SIDUS_SANDBOX` | `on` (default) or `off`. Without bubblewrap, tasks don't start unless this is `off`. Off means workers can open any file Sidus can, and no operator starts. Docker Compose sets it to `off`, because Docker blocks the namespaces it needs. |
| `SIDUS_SANDBOX_READ` | Extra folders every worker may read, separated by `:`, such as an Android SDK. |
| `SIDUS_MANAGER_SANDBOX` | `off` runs the project manager's chat without its sandbox, whatever the setting says. Nothing else turns it on or off. |
| `SIDUS_MANAGER_HIDE` | More file names (patterns) or paths to hide from the sandboxed project manager, separated by `:`. |
| `SIDUS_BWRAP` | Path to `bwrap`, if it isn't on `PATH`. |

[Back to the README](../README.md)
