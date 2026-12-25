# Phone notifications

Sidus can send notifications to the Sidus phone app (Android) and take your replies. It can do the same through a [Telegram bot](#telegram); use either or both. Use it for:

- **Sessions waiting for you.** A Claude or Codex session worked for a while (20 s or more), stopped, and has been waiting for 15 s with nobody looking at it. The notification shows its last message. Your reply is typed into that session, as if you had typed it in Sidus. If the session is working again or has closed by then, the reply isn't typed and you're told why.
- **Agents.** "Needs you" events and failed runs from the [Agents](agents.md) page. You can answer an agent's question from the phone.
- **Scripts.** Anything on the Sidus machine can send one with `sidus-notify`.
- **Feeds.** Commands that Sidus runs every minute to pick up notifications from other machines (see below).

Open **Phone** in the sidebar to pair a phone, send a test, see everything that was sent, and answer from the browser.

## How it works

Sidus doesn't need to be reachable from the internet. The phone and Sidus both talk to a **relay**: a small public mailbox that holds messages for an hour. Every message is encrypted with a key that only Sidus and the phone have (AES-256-GCM; the relay sees only ciphertext and a random box id). Pairing shows the key as a QR code. Pair again to switch phones; the old phone stops getting anything.

The relay keeps messages for an hour. Sidus keeps 30 days of history. When the phone comes back after being offline, it asks Sidus for what it missed (up to 7 days).

Each message from the phone has a random id and a timestamp. Sidus ignores repeats and anything older than 15 minutes, so a captured message can't be replayed.

## Set up

1. Run a relay and set `SIDUS_NOTIFY_RELAY` to its HTTPS address. The relay is a single Python file with no dependencies. Its API:
   - `POST /v1/<box>/<kind>` with body `{"blob": "<base64>"}`
   - `GET /v1/<box>/<kind>?after=<seq>&wait=<seconds>` (long poll)
   - kinds `note` (Sidus to phone, up to 32 KB) and `reply` (phone to Sidus)
2. Restart Sidus, open **Phone**, and press **Pair a phone**.
3. In the phone app, scan the QR code or type the code.
4. Press **Send a test**.

## Telegram

1. In Telegram, create a bot with @BotFather.
2. Open **Phone**, paste the bot's token and press **Save token**.
3. Press **Get pairing code** and send the code to the bot in a private chat. It works once, for 10 minutes and 5 guesses.

By default (**Telegram: approvals and waiting only**) Telegram gets only approval requests, questions, sessions and agents waiting on your answer, `sidus-notify --level needs` notes and the test note; the web list and the phone app still get everything. Turn it off to send every notification made after pairing. Silent ones don't sound. Items that wait on you (proposed merges, task approvals, hire requests, blocked tasks, questions) are sent once each with a link, including ones already waiting when you pair; a reply to them does nothing, unless you turn on [buttons](#telegram-buttons). To answer, use Telegram's reply on the notification. Text that isn't a reply goes nowhere, and approvals have to be typed. Without buttons turned on, the only button is **Dismiss**. Messages from other users, groups, edited messages and messages older than 15 minutes are ignored.

Telegram messages are not end-to-end encrypted: Telegram can read them. Sidus hides what looks like a token or key, but that is pattern matching, not a guarantee. The bot token is stored in `<data>/telegram-token` (mode 0600). Sidus only makes outgoing connections to `api.telegram.org`.

### Telegram buttons

**Phone** > **Decide from Telegram**, off by default. Notifications sent after you turn it on then get buttons:

| Item | Buttons |
|---|---|
| A task that needs your OK | Approve, Deny (cancels it) |
| A hire request | Approve (as proposed, turned off), Deny |
| A proposed merge, once Sidus has tested the merge result | Merge, then a second tap within 2 minutes. The message shows the commit, the files, the damage answers and Sidus's own test run |
| A question with fixed answers, from the project manager (`options`) or from Claude Code | One button per answer. Not when several answers may be picked |

Deploys, rollbacks and Claude Code's permission requests have no buttons: tap **Deploy** on the Tasks page. A merge from Telegram never starts a deploy, also with auto-deploy on. There is no merge button when Sidus runs from that checkout, or while a deploy waits or runs.

Claude Code's questions come with the "session waiting" notifications, so with the same rules: that switch is on, the session worked for 20 seconds and nobody has it open.

- Only the paired user in the paired private chat can press a button. Each one holds a random token for one item, one action and one message. It works once and expires after 24 hours.
- A button is refused if the item changed since the message was sent. For a merge that includes the branch's commit, and Sidus merges exactly that commit.
- Every tap and refusal is in the Activity log, which is in Sidus's data folder, out of reach of sandboxed agents.
- It needs the worker sandbox and the [project manager sandbox](security.md#project-manager-sandbox). If either is off, buttons stop working. No agent tool can send or press one.

What this doesn't protect against is in [Security](security.md#telegram-buttons).

## Outside the sandbox

The Phone page lists what runs without a sandbox and so could read the bot token: an operator that is turned on, enabled scheduled prompts, script jobs that aren't paused, and tabs without a sandbox. It only warns; nothing is blocked. It doesn't see processes started outside Sidus.

## sidus-notify

```sh
sidus-notify "Backup failed" "pbs: job 3 exited 1" --level error --source backups
some-report | sidus-notify "Nightly report" - --level update --quiet
```

The levels are `info`, `update` (routine reports), `warn`, `needs` (waiting on you) and `error`. `--quiet` puts the notification in the phone's inbox without a sound. `python -m sidus install-sidus-run` links `sidus-notify` into `/usr/local/bin`. Until then, use `<data>/bin/sidus-notify`.

## Feeds

`SIDUS_NOTIFY_FEEDS` lists commands as `name=command` pairs separated by `;`. For example:

```sh
SIDUS_NOTIFY_FEEDS="cc=ssh cc cc-feed"
```

Every minute, Sidus runs `<command> --after <id>`. The command prints one JSON object per line:

```json
{"id": 1797463532194016, "level": "warn", "title": "Disk 90% on nas", "message": "…", "push": true, "link": "https://…"}
```

`id` must increase. The first time a feed is checked, Sidus only records the newest id, so old entries aren't sent. `"push": false` makes the notification silent. A feed's output is shown as text and is never run.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `SIDUS_NOTIFY_RELAY` | empty (off) | The relay's address, e.g. `https://relay.example.com`. |
| `SIDUS_NOTIFY_FEEDS` | empty | Feed commands, `name=command;name2=command2`. |

The **Phone** page has a switch for the "session waiting" notifications.
