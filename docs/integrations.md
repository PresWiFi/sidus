# Integration API

Read-only access to a summary of Sidus for another app, such as a self-hosted dashboard, and [incoming](#incoming-webhooks) and [outgoing webhooks](#outgoing-webhooks).

## Tokens

Create one in **Settings > Integrations**. It's shown once; Sidus keeps only a SHA-256 hash. **Revoke** takes effect on the next request. Tokens don't expire, and changing your password doesn't revoke them.

Send it from the app's server, not from a browser page (Sidus sends no CORS headers, and a page would expose the token):

```bash
curl -H "Authorization: Bearer sidus_int_..." https://sidus.example/api/v1/sessions
```

For n8n, see [n8n.md](n8n.md).

A token has the `read` scope: `GET` on the four routes below. Every other route, method and WebSocket refuses it. An [incoming webhook](#incoming-webhooks) has its own token, with the `hook` scope: `POST /api/v1/hook` and nothing else.

| Status | Meaning |
|---|---|
| 401 | Unknown or revoked token, or none sent. |
| 403 | The token is valid, but not for this route or method. |

## Routes

Times are Unix seconds. Any field can be `null`. New fields and new values may be added to `v1`; removing or changing one needs a `v2`.

### `GET /api/v1/sessions`

`?limit=` 1 to 1000, default 200. Open sessions first, then the latest closed ones.

`{"sessions": [{id, title, agent, state, folder, started, updated, archived}]}`

- `state`: `working`, `waiting` (needs you), `idle`, `starting`, `exited` (a shell is left in the tab) or `stopped` (no tab).
- `title` is `null` for a session nobody named, because Sidus would otherwise use its first prompt.
- `folder` is the folder's name, not its path.

### `GET /api/v1/attention`

What is waiting for the owner, newest first.

`{"attention": [{kind, id, title, since, link}]}`

| `kind` | `id` is | Waiting for |
|---|---|---|
| `session` | session | An answer or a permission |
| `task_approval` | task | Your OK to start |
| `task_blocked` | task | An answer |
| `merge` | task | Your decision on a proposed merge |
| `hire` | hire request | Your decision |
| `question` | conversation | An answer to a Team member |
| `job` | event | A look at what a scheduled task reported |
| `job_failing` | run | A look at a scheduled task whose last run failed |

`link` goes after Sidus's address, for example `https://sidus.example/#/tasks/12`. Opening it needs the owner's sign-in.

### `GET /api/v1/machines`

`{"machines": [{id, name, sidus_version, open_sessions, working, waiting}]}`

Sidus manages sessions only on the machine it runs on, so there is one entry, with the id `local`.

### `GET /api/v1/tasks`

`?status=` `open` or one status; `?limit=` 1 to 1000, default 200. Newest first, without script runs.

`{"tasks": [{id, title, status, kind, agent, agent_name, agent_role, after, merge, verdict, review_of, retry_of, session_id, created, started, finished, tokens, cost_usd}]}`

`status` is `waiting`, `needs_ok`, `queued`, `running`, `needs_you`, `done`, `failed` or `cancelled`.

## What is left out

Prompts, transcripts, task briefs and results, question texts, commands, full paths and tmux names are never returned. A waiting question and an answer task get a fixed title. Titles and names are free text, so anything in them that looks like a credential is replaced with `[hidden]`. That is a pattern match; don't put secrets in titles.

## Incoming webhooks

Off by default (`hooks_in`). Under **Settings > Integrations > Incoming webhooks** you can let another system either

- **record** a delivery, which you find in the Inbox on a project's Board (needs Planning), or
- **run** one scheduled task you picked, which has to be a read-only agent task.

That is all a webhook can do. It can't approve, merge, deploy, change a setting or read anything.

Each webhook has its own token, shown once and stored as a SHA-256 hash. Only your web sign-in can create, change or revoke one. To change the fields, the action or the task, make a new one. Revoking a webhook, switching it off or turning `hooks_in` off also cancels its runs that haven't started (waiting for approval, queued or waiting); a run already started carries on.

```bash
curl -X POST https://sidus.example/api/v1/hook \
  -H "Authorization: Bearer sidus_int_..." -H "X-Sidus: 1" -H "Idempotency-Key: backup-2027-01-31" \
  -H "Content-Type: application/json" -d '{"result": "failed", "size_gb": 12.5, "message": "Disk full"}'
```

The answer is `202 {"delivery": 12, "repeated": false}`: it is stored, not yet acted on. `Idempotency-Key` is 1 to 200 characters without spaces, and unique per webhook for 30 days. A repeat gets the first delivery's number with `"repeated": true` and does nothing, whatever its body.

### Fields

The body is flat JSON with only fields you declared, at most 10. Any of them can be left out. Anything else is a 422.

| Type | Accepts |
|---|---|
| `number` | A number from -10^15 to 10^15 |
| `bool` | `true` or `false` |
| `date` | `"2027-01-31"` |
| `choice` | One of the options you listed |
| `id` | 1 to 40 of `A-Z a-z 0-9 . _ -` |
| `text` | Any text. Only you see it. |

An agent gets the values as JSON labelled as data, without the `text` fields. Activity and phone messages name only the webhook and the delivery number. **Add to backlog** leaves `text` out of its suggestion too, because agents read the backlog; what you add yourself does reach them.

### Limits

| Limit | Over it |
|---|---|
| Body of 16 KB, sent within 5 seconds | 413, 408 |
| 4 requests at once, all webhooks together | 503 |
| 10 requests a minute and 60 an hour per token, invalid and repeated ones included | 429 with `Retry-After` |
| 20 bad payloads in a row (413 or 422) | The webhook is switched off and you are notified. Then 403 |
| Runs in 24 hours: 6 per webhook (1 to 24, you choose), 20 in total | The delivery waits |
| 10 minutes between runs of a webhook, one open run per scheduled task | The delivery waits |

A 401 is an unknown or revoked token. A 403 means incoming webhooks or this one are off, or `X-Sidus: 1` is missing.

A delivery that has waited for an hour is skipped. So is one whose scheduled task was paused, removed or changed into a script or code task, or belongs to the project manager, an operator or the full-access homelab worker. Settings shows why.

Payloads are deleted after 30 days; the delivery's number, time and outcome stay. Values already in an agent's transcript stay there.

### What a run can do

It is an ordinary run of the scheduled task: the approval rule of its worker, the usage hold, budgets and **Stop everything** apply. Stop everything also skips the deliveries that wait. The worker has no homelab access, changes no code and can't ask teammates or request a hire, also after a retry, an answer from you or a move to another worker. Its Sidus tools are `finish`, `report` and `replies`. Runs need the [sandbox](security.md#sandbox-settings), so with `SIDUS_SANDBOX=off` (Docker Compose) only recording works.

## Outgoing webhooks

Off by default. **Settings > Integrations > Outgoing webhooks** sends a signed POST to one URL when something happens. Only your web sign-in can read or change this; no agent tool or integration token can. [n8n.md](n8n.md) has a workflow that receives and checks them.

| Event | When | Body, besides `id` and `event` |
|---|---|---|
| `task.status` | A task is made or changes status | `task: {id, title}`, `from`, `to` |
| `task.merge` | A merge is proposed, done or discarded | `task: {id, title}`, `from`, `to` |
| `milestone.done` | A milestone is set to done | `milestone: {id, title}` |
| `milestone.overdue` | A milestone's due date has passed, once per date | `milestone: {id, title}` |
| `attention.added` | Something new waits for you | `attention: {kind, id}`, and `title` for tasks |

- The milestone events need `planning` on. Runs of script schedules send nothing.
- `attention.added` has the kinds `task_approval`, `task_blocked`, `merge` (`id` is the task), `hire`, `deploy` (the request) and `question` (the message). Sessions, and schedules' reports and questions, aren't included.
- `id` goes up with each event; deliveries can arrive out of order. Titles are scrubbed as described above. Briefs, results and question texts are never sent.

### Checking a delivery

| Header | |
|---|---|
| `X-Sidus-Delivery` | Unique per event and the same on every retry. Ignore one you already handled. |
| `X-Sidus-Timestamp` | Unix seconds when this try was sent. |
| `X-Sidus-Signature` | Hex HMAC-SHA256 of `timestamp.body`, keyed with the secret as shown (as text, not hex-decoded). |

Compare the signature against the raw body, and refuse a timestamp more than 5 minutes old:

```python
want = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(want, signature) and abs(time.time() - int(timestamp)) <= 300
```

The secret is shown once, when it is made. Unlike tokens it is stored readable in `pm.db`, because Sidus signs with it. Agents that run outside the sandbox (`SIDUS_SANDBOX=off`, the operator, the project manager without its sandbox) could read it, and the URL, and forge deliveries. Don't let a webhook trigger anything you wouldn't let them do.

### Delivery

- Any 2xx is a success; the rest of the answer is ignored. Redirects aren't followed. A try takes at most 5 seconds, plus the DNS lookup.
- At most 60 tries a minute. A failed delivery is retried after 1 minute, 5 minutes, 30 minutes, 2 hours and 6.5 hours, then dropped. The queue survives a restart.
- If nothing has been delivered for 24 hours since the first failure, the next failure switches webhooks off and sends you a notice. Switching off, or changing the URL, drops what is queued. Events that happen while it's off are never sent.
- LAN addresses are allowed. Loopback, link-local, unspecified, multicast and reserved addresses, every address of the machine Sidus runs on, and the host in `SIDUS_PUBLIC_URL` are refused, also when a DNS name leads there. This is checked on every try, and Sidus connects to the address it checked. In Docker, Sidus doesn't know the host's own addresses.
- `https` needs a certificate the machine trusts. With `http`, others on the network can read the titles.

[Back to the README](../README.md)
