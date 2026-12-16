# Phone notifications

Sidus can send notifications to the Sidus phone app (Android) and take your replies. Use it for:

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
