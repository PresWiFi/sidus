# Install at work, without Claude

Sidus on a Linux VM or a Mac, with Codex or a local model behind the project manager. No Claude login is needed: Claude Code may be missing, or installed and never signed in. [What was not run](#what-was-not-run) lists what is untested. Read it first.

| You want | Use |
|---|---|
| Everything, with sandboxes | Linux VM |
| Codex or a local model on a Mac | Mac without Docker. No sandboxes, see [below](#mac) |

Before you start, check that your employer allows the service you pick to read your work files. With a local model nothing leaves your network.

## Linux VM

Debian 13 or Ubuntu 24.04, 2 CPUs, 4 GB RAM, 20 GB disk. Give Sidus a VM of its own: this setup runs it as root, like the Proxmox install.

1. Install the packages, as root.

   ```bash
   apt update && apt install -y git tmux bubblewrap zstd ripgrep curl python3-venv
   bwrap --ro-bind / / true && echo "sandbox ok"
   ```

   If the second line fails, the worker sandbox can't run on this VM. Fix that before going on.

2. Get Sidus (0.37.0 or later).

   ```bash
   git clone https://github.com/PresWiFi/sidus.git /opt/sidus
   cd /opt/sidus
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   mkdir -p /opt/sidus_data /root/work
   ```

3. Write the settings.

   ```bash
   cat > /opt/sidus_data/sidus.env <<'EOF'
   SIDUS_WORKSPACES=/root/work
   SIDUS_DATA_DIR=/opt/sidus_data
   SIDUS_AUTORESTORE=true
   # Only this VM can open the page. Use an SSH tunnel, or 0.0.0.0 on a network you trust.
   SIDUS_HOST=127.0.0.1
   EOF
   chmod 600 /opt/sidus_data/sidus.env
   ```

4. Start it as a service.

   ```bash
   cat > /etc/systemd/system/sidus.service <<'EOF'
   [Unit]
   Description=Sidus
   Wants=network-online.target
   After=network-online.target

   [Service]
   WorkingDirectory=/opt/sidus
   EnvironmentFile=/opt/sidus_data/sidus.env
   Environment=IS_SANDBOX=1
   ExecStart=/opt/sidus/.venv/bin/python -m sidus
   Restart=on-failure
   RestartSec=5
   KillMode=process

   [Install]
   WantedBy=multi-user.target
   EOF
   systemctl daemon-reload && systemctl enable --now sidus
   journalctl -u sidus | grep -A2 -i "setup code"
   ```

5. On your computer, run `ssh -L 7878:127.0.0.1:7878 root@VM`, open `http://127.0.0.1:7878` and enter the setup code.
6. Go on with [Codex](#codex) or [a local model](#local-model).
7. Turn on **Settings > Automation > Sandbox the project manager**. Its chat can then write its notes and context files, but not your projects.

## Mac

Needs [Homebrew](https://brew.sh). Sidus's sandboxes need Linux, so here:

- Workers run without a sandbox and can open any file you can. Codex workers run commands without asking.
- The project manager's chat can only read files. On Codex anything else asks in its terminal. On a local model it is refused, or asked in the chat if you gave it the same authority as Claude. Shell commands are always refused there.
- Gemini can't be used.

If that isn't acceptable, make a Linux VM on the Mac and follow the steps above.

```bash
brew install python@3.12 tmux git zstd
git clone https://github.com/PresWiFi/sidus.git ~/sidus && cd ~/sidus
"$(brew --prefix)/bin/python3.12" -m venv .venv && .venv/bin/pip install -r requirements.txt
mkdir -p ~/work
SIDUS_HOST=127.0.0.1 SIDUS_WORKSPACES=~/work SIDUS_SANDBOX=off .venv/bin/python -m sidus
```

The setup code is printed in that terminal. Leave it open: closing it stops Sidus. Then open `http://127.0.0.1:7878`.

## Codex

1. In ChatGPT, turn on **Settings > Security > device code sign-in**. A work account may need its admin for this.
2. Linux: under **Connect AI**, click the ChatGPT button. Sidus downloads Codex and shows a code to enter.
   Mac: Sidus can't download Codex there. Run `brew install codex && codex login` before you start Sidus. The card then shows it as linked.
3. Under **Project manager**, pick **Codex**. Leave the model empty for your plan's default.
4. Answer or skip the questions about your work, and open the chat.

The project manager and the starter team (principal engineer, engineer, reviewer, refactorer) now run on Codex.

## Local model

1. Install OpenCode: `npm install -g opencode-ai` (Node 20 or newer; on a Mac `brew install node` first). The user Sidus runs as must find `opencode` on `PATH`; otherwise put its full path in `SIDUS_OPENCODE_CMD` in the settings and restart Sidus.
2. Have a server that Sidus can reach:
   - **Ollama:** `ollama pull MODEL`. On another machine, start it with `OLLAMA_HOST=0.0.0.0`. The project manager needs a context of at least 32,768 tokens, and Ollama's default can be smaller, so make a copy with 32k: `printf 'FROM MODEL\nPARAMETER num_ctx 32768\n' > Modelfile && ollama create MODEL-32k -f Modelfile`.
   - **llama.cpp:** `llama-server -m FILE --host 0.0.0.0 -c 65536 --jinja`.

   Sidus checks the size and doesn't start the chat with less; the page then says what to do. It can't change the size itself: the API OpenCode uses has no setting for it. Without `num_ctx` in the model, Ollama only tells the size once the model is loaded, so Sidus warns when you pick it and checks again when you send a message. About 12,000 tokens are used before your first message. OpenCode is told the size and summarizes a long chat before it gets too long.
3. Under **Connect AI**, add the server.
4. Under **Project manager**, pick **Local model**, the server and the model's exact name (`ollama list`). The model must be able to call tools.
5. **Same authority as on Claude**, below the model, decides what it may do. Leave it off until you have seen the model work: a small model follows wrong instructions more easily.

**Off, it only proposes.** Every task it hands out waits for your OK, you click every merge and deploy, and it can't cancel tasks or change the team. **On, it follows the same rules as Claude:** your settings decide, and outside its sandbox it asks in the chat before it runs a command or changes a file. The same switch is on **Team > the project manager**. A running chat restarts with the same conversation when you change it. Another platform, model or server turns it off again.

## OpenRouter

Install OpenCode as above, add `SIDUS_OPENROUTER_KEY=...` to `sidus.env`, restart Sidus, and pick **OpenRouter** with a model name such as `deepseek/deepseek-v4.1-flash`. You pay per token, and the model's provider sees what the chat reads. It only proposes, like a local model.

## Gemini

Linux only. Install Google's Antigravity CLI, run `agy login --no-browser` as the user Sidus runs as, then pick **Gemini**. This turns on the project manager's sandbox.

## Check that it works

1. Open the chat and ask "Who is on the team?". The answer should name the workers, which shows that Sidus's tools work.
2. Put a small git repository with one commit in the workspace and ask for a small change to it.
3. Press **New chat**. The next chat should know what the last one was about.

If the chat doesn't start, the page says why. **Terminal** on the chat page shows the CLI itself.

## What works differently from Claude Code

| | Codex | Local, OpenRouter, OpenCode | Gemini |
|---|---|---|---|
| Runs | One live session | One live session | Once for each message |
| Remembers the chat | Codex does | OpenCode does. If it lost the chat, Sidus sends up to 60 KB of it again | Sidus sends up to 60 KB of it each time |
| Questions to you | Inbox, with options | Cards in the chat, like Claude's | Inbox, with options |
| A message while it works | Codex queues it | Read before its next step, like Claude's | Starts after the reply |
| Permission prompts | In the terminal, or as a screen copy in the chat | In its sandbox none. Without it: refused, or with the same authority cards in the chat, like Claude's. Shell commands are refused | None |
| Without its sandbox | Reads files, asks for the rest | Reads the workspace; the rest as above | Doesn't start |
| Sandbox turned on or off | New chat with a handoff note | Same chat | Doesn't apply |
| Authority | Like Claude | Only proposes, or like Claude if you allow it | Like Claude |

- All of them write the handoff note with a Sidus tool, not as a file.
- Workers you hire on a plan, and preset workers, run on what the project manager runs on.
- Claude, Codex, local models, OpenRouter and OpenCode get reports, scheduled work, attachments, the daily new chat with a handoff note, and a restart with the same conversation in the same way.
- The operator needs Claude Code. The release agent needs Claude Code or Codex.
- Claude's usage limits and forecasts stay empty.

What still differs from Claude on a local model, OpenRouter or OpenCode:

- The terminal shows Sidus's own plain chat, not OpenCode's screen. OpenCode runs behind it as a server on 127.0.0.1 with a password. Slash commands don't exist there; Escape interrupts, and a card can be answered with its number and Enter.
- Without its sandbox it runs no shell commands and no subagents, whatever its authority. OpenCode runs some shell lines without asking, so Sidus doesn't offer them.
- "Always allow" on a permission card lasts until the chat restarts and covers everything of that kind, for example every file change in the workspace.
- A chat can't be forked, and it isn't in the Sessions list; it is in the project manager's chat history.
- Leaving a chat that only proposes for another platform, model or server closes it without a handoff note, and the new one starts when you open the chat. With the same authority it writes the note first.
- Outside its sandbox it ignores an `opencode.json` or `.opencode` folder in the workspace. `AGENTS.md`, or else `CLAUDE.md`, is read. Rules files in subfolders aren't.
- In its sandbox, and always for a local model and OpenRouter, OpenCode can't download packages. A provider that needs one of its own doesn't work there.
- An attached picture needs a model that can see; Sidus asks the model server whether it can. A model that OpenCode's catalog of OpenRouter doesn't have can't be used.
- When the model server fails, OpenCode tries 5 times, about 40 seconds, and the chat says why it stopped.
- How well it uses the tools depends on the model.

## What was not run

Tested: the automated tests, with stand-ins for `codex`, `agy` and the Claude CLI, in a real tmux. OpenCode 1.19.6 was the real program with a stand-in for Ollama and llama.cpp: a live chat, messages in the middle of a reply, questions, permission requests, interrupting, attachments, reports, a new chat with a handoff note, a crash and a restart, the context size, and summarizing a long chat.

Not run:

- **Codex as project manager** with the real program or a ChatGPT account. The parts most likely to differ are the instructions (`developer_instructions`), recognising a permission prompt on the screen, and how quickly a new chat takes its first message.
- **Gemini as project manager** with the real `agy` or a Google account.
- **A real local model, a real Ollama or llama.cpp server, or an OpenRouter model.** Whether a given model uses the tools well enough is unknown, and so is how fast it is with a prompt this long.
- **The project manager's sandbox** with any of these platforms. bubblewrap couldn't run where this was built, so a stand-in was used. Try the chat again right after turning it on.
- **Network limits** together with these platforms.
- **These install steps**, on Linux or a Mac. They follow the Proxmox installer and the README.
- **Anything on a Mac**, and Docker with these platforms. The Docker image has no OpenCode, and Codex's own sandbox doesn't work in it.
- **The setup page in a browser.** Its script was only run in Node.
