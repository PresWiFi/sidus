# Sidus

Sidus (formerly Hangar) is a self-hosted web UI for [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) and OpenAI's [Codex CLI](https://github.com/openai/codex). Every session runs in tmux, so it keeps going when you close the browser, and you can reopen it from your laptop, phone, or tablet. It works with your Claude or ChatGPT plan (no API keys) or local models through Ollama or llama.cpp.

> **The new interface is still under development.** Some pages are not finished.

![Studio dashboard in demo mode](docs/studio.png)

**Start here:** [Install with Docker](#docker) · [Use it from your phone](#reach-it-from-other-devices) · [How it works](docs/how-it-works.md)

If Sidus is useful to you, [star the repository](https://github.com/PresWiFi/sidus) to help other developers discover it. Found a setup problem? [Open an issue](https://github.com/PresWiFi/sidus/issues/new) with your OS, install method, and the error, with credentials removed.

## Features

- **Chats.** Message the project manager, who answers or hands work to other agents, or start a direct chat with Claude. Questions, permission requests and plans show up as cards you answer in the chat. Underneath, each chat is the real `claude` CLI in tmux, and its live terminal is one tab away.
- **Pick what backs the project manager**: Claude Code, Codex, Gemini, a local model, OpenRouter or OpenCode. A local model's project manager is a live chat like Claude's, and only proposes unless you allow more. See [Install at work](docs/work-install.md).
- **Industry presets**: setup asks what kind of work you do and can apply a team for systems administration, cybersecurity, managed IT services, a marketing agency or a local service business. See [Templates](docs/templates.md).
- **Per-agent connections**: give one worker its own SSH key, account and API token for another system. Needs both sandboxes (Linux). See [Connections](docs/security.md#connections).
- **Every session in a sidebar**, titled automatically and searchable. Send a message to a stopped one to continue it.
- **Resume or fork** any past Claude Code or Codex conversation. Running sessions come back after a restart.
- **Inbox**: what waits on you (approvals, merges, questions, blocked tasks) and what is running, in one list. The other pages are **Chats**, **Work** (projects, tasks, scheduled), **Team**, **Insights** and **Settings**.
- **Studio dashboard** (Insights > Overview): a live 3D office showing who is working, blocked or waiting on you (a status list on phones), with your Claude and ChatGPT plan limits, when they reset, and daily token activity. `#/dashboard?demo` shows it with made-up data.
- **Works on phones**, with a key bar (Esc, Shift+Tab, arrows, Ctrl+C) and a compose box.
- **Scheduled work**: give cron jobs and recurring briefs to Team members: each run's result and output, what was reported, and what needs you. Script runs use no tokens. See [docs/agents.md](docs/agents.md).
- **Phone**: notifications on your phone when a session is waiting for you, an agent needs you, or a script says so. Reply from the phone. Through the phone app (end-to-end encrypted over a relay) or a Telegram bot; Sidus stays off the internet. See [docs/phone.md](docs/phone.md).
- **Scheduled tasks**: send a prompt to a session every hour, day, week, or on a cron schedule.
- **GitHub without SSH keys**: sign in once, then clone, pull, and push from any session.
- **File uploads and downloads** for each session's folder.
- **File viewer**: file paths the agents mention in transcripts open in Sidus. Markdown is formatted, HTML pages run in a sandbox, and images, PDFs, CSV tables and code are shown as they are.
- **One owner account**, with optional SSO (Authentik, Microsoft, Google, Keycloak, Duo, or any OpenID Connect provider).

| Inbox | Project board (planning on) | Team |
|---|---|---|
| ![Inbox](docs/inbox.png) | ![Board](docs/work.png) | ![Team](docs/team.png) |

| Session terminal | Chat | Phone |
|---|---|---|
| ![Terminal](docs/terminal.png) | ![Transcript](docs/transcript.png) | ![Phone](docs/phone.png) |

## Install

### Docker

```bash
git clone https://github.com/PresWiFi/sidus.git && cd sidus
cp .env.example .env            # set WORKSPACE to your projects folder
docker compose up -d --build
docker compose logs sidus      # shows the one-time setup code
```

Open `http://<this-machine>:7878`, enter the setup code, and create your account.

On **Windows**, run these commands in WSL (not PowerShell), with Docker Desktop's WSL integration turned on for your distro, and use a WSL path for `WORKSPACE`, such as `/mnt/c/Users/you/code`.

On **Apple Silicon Macs**, use Docker Desktop with the arm64 image and set your macOS user and group IDs in `.env` (check with `id -u` and `id -g`; the usual values are):

```dotenv
WORKSPACE=/Users/yourname/code
UID=501
GID=20
```

Replace `yourname` with your macOS account name and make sure the folder exists. The workspace is mounted at the same path in the container.

### Proxmox VE

Run this in the Proxmox host's shell:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/PresWiFi/sidus/main/proxmox/ct/sidus.sh)"
```

It creates a Debian 13 LXC container with Sidus, Claude Code, and the GitHub CLI installed directly (no Docker). Open `http://<container-ip>:7878` and get the setup code with `journalctl -u sidus`. Run `update` in the container to upgrade. Projects go in `/root/claude`.

### Without Docker

Needs Linux, macOS, or WSL, with Python 3.10+, tmux, and Claude Code (plus `gh` for GitHub and `zstd` for Codex).

```bash
python3 -m venv ~/.local/share/sidus-venv
~/.local/share/sidus-venv/bin/pip install -r requirements.txt
SIDUS_WORKSPACES=~/code ~/.local/share/sidus-venv/bin/python -m sidus   # prints the setup code
```

Sessions then run in your own tmux server, with all your tools.

### Upgrading from Hangar

Sidus was called Hangar until November 2026. Existing installs keep their data, sign-in, and running sessions, and `HANGAR_*` settings still work.

- **Docker:** keep the volumes Hangar created, then replace the old container:
  ```bash
  git pull
  echo 'COMPOSE_FILE=docker-compose.yml:docker-compose.from-hangar.yml' >> .env   # add docker-compose.tailscale.yml if you use it
  docker compose down --remove-orphans
  docker compose up -d --build
  ```
  If your clone isn't in a folder named `hangar`, also set `HANGAR_PROJECT=<folder name>` in `.env` (see `docker volume ls`).
- **Proxmox:** run `update` in the container. It moves `/opt/hangar` to `/opt/sidus` and the `hangar` service to `sidus`.
- **Without Docker:** the old data folder (`~/.local/share/hangar`) is used if there's no `~/.local/share/sidus`. Start it with `python -m sidus`.

## Connect your accounts

Sidus asks after setup; you can also do it later in **Settings**. Link only what you use. Setup then asks what backs the project manager; Claude isn't required. For Codex or a local model without Claude, see [Install at work](docs/work-install.md).

**Not tested against the real services** as project manager: Codex (with a ChatGPT account), Gemini (`agy` with a Google account), local models (Ollama or llama.cpp servers) and OpenRouter. They were tested with stand-ins; the OpenCode program itself was real. See [what was not run](docs/work-install.md#what-was-not-run).

- **Claude**: click **Sign in with Claude** and paste back the code claude.ai shows. Uses your Pro or Max plan.
- **ChatGPT**: Sidus downloads Codex for you, then shows a device code to enter. First turn on **device code sign-in** in ChatGPT under **Settings > Security**.
- **Gemini**: install Google's Antigravity CLI and run `agy login --no-browser`. [Details](docs/how-it-works.md#gemini-workers).
- **Local models**: Ollama and llama.cpp servers on this machine are found automatically. For another machine, pick the type and enter its address. Ollama must listen with `OLLAMA_HOST=0.0.0.0`; start `llama-server` with `--host 0.0.0.0` and at least 32k context (`-c 65536`).
- **GitHub**: click **Sign in with GitHub** and enter the code on GitHub, or paste a token with the `repo`, `read:org`, and `workflow` scopes. To clone a repo, open **Direct chat with Claude**, then **More options > Clone from GitHub**.

## Reach it from other devices

- **Home network**: `http://<machine-ip>:7878`.
- **Tailscale**: `http://<tailscale-ip>:7878` if the machine is on your tailnet. For HTTPS and its own name (`https://sidus.<tailnet>.ts.net`), set `TS_AUTHKEY` in `.env` and run:
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.tailscale.yml up -d --build
  ```

Don't expose port 7878 to the internet: Sidus gives whoever signs in a shell on your machine.

## Everyday commands

| Task | Command |
|---|---|
| Stop / start | `docker compose down` / `docker compose up -d` |
| Update Claude Code in the image | `docker compose build --no-cache && docker compose up -d` |
| Reset the password | `docker exec -it sidus python -m sidus reset-password` |

Conversations are kept when Sidus stops and can be resumed later.

## Configuration

Set these in `.env`. The common ones:

| Variable | Default | What it does |
|---|---|---|
| `WORKSPACE` | | Your projects folder. New sessions start inside it. |
| `SIDUS_PASSWORD` | empty | Skip the setup page and create the account `admin` with this password. |
| `CLAUDE_DIR` | Sidus's own volume | Mount your host's `~/.claude` to share its login and history. |
| `SIDUS_BIND` | `0.0.0.0` | `127.0.0.1` keeps the port off your network (e.g. Tailscale only). |
| `SIDUS_AUTORESTORE` | `true` | Reopen the sessions that were running when Sidus stopped. |
| `EXTRA_PACKAGES` | | Extra Debian packages to build into the image. |
| `ALLOW_SUDO` | `true` | Let Claude install packages with sudo (it asks you first, every time). |
| `SIDUS_PUBLIC_URL` | browser address | The address you open Sidus at, for SSO and links in messages. |
| `SIDUS_TRUSTED_PROXIES` | `127.0.0.1,::1` | Reverse proxies whose `X-Forwarded-*` headers count. See [Behind a reverse proxy](docs/security.md#behind-a-reverse-proxy). |
| `SIDUS_SECURE_COOKIES` | `false` | Set `true` when you only use HTTPS. |

The full list is in [`.env.example`](.env.example) and [docs/how-it-works.md](docs/how-it-works.md#all-settings).

## Agent skills

Two skills from Sidus work in Claude Code, Codex, Cursor, and other agents without Sidus installed:

- [`session-finder`](skills/session-finder/SKILL.md): search past Claude Code and Codex sessions across projects, read their transcripts, and get the command to resume or fork one. Reads local logs only.
- [`sidus-setup`](skills/sidus-setup/SKILL.md): walks your agent through installing and configuring Sidus.

Install both in Claude Code:

```
/plugin install sidus --marketplace PresWiFi/sidus
```

For other agents, copy a folder from [`skills/`](skills) into the agent's skills folder.

## More

- [How it works](docs/how-it-works.md): sessions, scheduled tasks, Codex and local models, tools in the container, all settings, limits.
- [Scheduled tasks](docs/agents.md): track cron jobs and what they report.
- [Phone](docs/phone.md): notifications and replies on your phone.
- [Sign in with SSO](docs/sso.md)
- [Auto-merge and auto-deploy](docs/automation.md): off by default.
- [Integration API](docs/integrations.md): read-only access for a dashboard or another app, and incoming and outgoing webhooks.
- [Security](docs/security.md)

## Development

FastAPI backend in `sidus/`, plain JavaScript front end in `sidus/static/` (no build step).

```bash
pip install -r requirements.txt -r requirements-dev.txt
SIDUS_PASSWORD=dev-password SIDUS_PORT=7979 python -m sidus   # sign in as admin
python -m pytest -q
```

**Releasing:** set `__version__` in `sidus/__init__.py`, merge to `main`, then `git tag vX.Y.Z && git push origin vX.Y.Z`. The Release workflow checks the version, runs the tests, and publishes the GitHub release that the Proxmox script installs from.

## Credits

[xterm.js](https://xtermjs.org/) (MIT), [marked](https://marked.js.org/) (MIT), and [DOMPurify](https://github.com/cure53/DOMPurify) (Apache-2.0 / MPL-2.0) are vendored. The usage dashboard is adapted from UsageMeter by the same author.

Sidus is an independent project, not made by or affiliated with Anthropic, OpenAI, or Ollama. Claude and Claude Code are trademarks of Anthropic; ChatGPT and Codex are trademarks of OpenAI.

## License

MIT
