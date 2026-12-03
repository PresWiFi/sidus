# Agents

The **Agents** page shows jobs that run on their own, usually from cron: what ran and when, whether it worked, its output, and what each job says it did. Items that need you are listed at the top, and the sidebar link shows how many there are.

Agents uses no tokens and runs nothing in the background. Jobs write to a small SQLite database (`<data>/agents.db`). Sidus reads that database and the crontab only while the page is open (every 10 seconds), plus two small counts for the sidebar badge.

## Add a job

**New job** on the Agents page asks for a name, a folder, a command and a schedule (every few minutes, hourly, daily, weekly, or a cron expression). It adds a line to your crontab that runs the command in that folder through `sidus-run`, inside `flock` so a run is skipped while the previous one is still going.

On an agent's page, **Edit** changes its schedule or command, and **Remove from crontab** stops it running. Its run history stays until you **Forget** it.

Under **Other cron jobs**, **Track** puts an existing line of your crontab under `sidus-run` with a name you choose. A line made of several commands (`a || b`, `{ ...; }`) is wrapped in `/bin/sh -c '...'` so all of it is tracked.

Sidus edits only the crontab of the user it runs as. `/etc/crontab` and `/etc/cron.d` are shown but not changed. Before each change, the current crontab is saved in `<data>/agents/crontab-backups` (the last 20 are kept). If the crontab changed since the page loaded, the change is refused; reload and try again.

## Track a job by hand

Run the job through `sidus-run` and give it a short name (a-z, 0-9, `.`, `_`, `-`):

```
# before
*/15 * * * * cd /root/shop && flock -n data/p.lock .venv/bin/python personalizer.py >> data/p.log 2>&1
# after
*/15 * * * * cd /root/shop && flock -n data/p.lock /usr/local/bin/sidus-run personalizer -- .venv/bin/python personalizer.py >> data/p.log 2>&1
```

`sidus-run` runs the command and records the start time, end time, exit code and output. The output is also passed through, so an existing log file keeps filling, and the job's exit code is passed back to cron. Put `sidus-run` inside `flock`. That way, a run skipped because the previous one is still going isn't recorded as a failure.

The page lists the other jobs in your crontab under **Other cron jobs**, each with a suggested line you can copy.

`sidus-run` is a small script that Sidus writes to `<data>/bin/sidus-run` each time it starts. The Proxmox install links it to `/usr/local/bin/sidus-run`. On other installs, run `python -m sidus install-sidus-run` once as root, or use `<data>/bin/sidus-run`.

Write the full path in crontab lines. Cron runs user crontabs with `PATH=/usr/bin:/bin`, so a bare `sidus-run` isn't found. **Run now** uses the same PATH, so a line that works from Run now also works on schedule.

## Report what a job did

From a shell:

```
sidus-run event "Created 3 draft listings"
sidus-run event --level done --link https://example.com/order/3712 "Order 3712 delivered"
sidus-run event --level attention "Order 3715: couldn't read the personalization. Message the buyer."
```

From Python, copy [`sidus/agents/report.py`](../sidus/agents/report.py) into the project:

```python
from report import report
report("Order 3715 needs a reply", level="attention", link="https://www.etsy.com/your/orders/3715")
```

Inside a `sidus-run` job, events are tied to the current run. Outside one, `report()` does nothing, so the script still works when you run it by hand. `sidus-run event --agent NAME` reports for an agent from anywhere.

Levels:

- `info` (default)
- `done`
- `attention`: shown under **Needs you** until you dismiss it
- `error`: shown under **Needs you** until you dismiss it

`reply=True` (or `--reply`) makes an `attention` event that you can answer. See below.

## Ask a question and read the answer

An agent can ask you something and wait for your answer, typed on the Agents page:

```python
from report import report, replies
report("GTM draft ready. Approve, or say what to change.", reply=True, link="/path/to/gtm.md")
...
for r in replies():   # what you typed since the last call, oldest first; marked read
    print(r["text"], r["question"])
```

From a shell: `sidus-run event --reply "Which niche?"` and `sidus-run replies` (one JSON object per line).

- A question (`reply=True`) shows under **Needs you** with a reply box. Ctrl+Enter or **Send** stores your answer and clears the question.
- If the agent isn't running, Sidus starts it (the same as **Run now**) so it can read the answer. If it's running, it reads the answer on its next `replies()` call.
- Once an agent has asked a question, its page also has a **Message** box, so you can tell it something without waiting to be asked.
- Your replies show in **Activity**, marked "not read yet" until the agent reads them.
- Sidus only stores and delivers the text. The agent decides what to do with it.

## What the page shows

- **Needs you**: undismissed `attention` and `error` events, and agents whose last run failed. A failing agent leaves the list after its next successful run.
- **Agents**, grouped by project folder. Each row shows:
  - its status (OK, running, failing, paused)
  - its schedule and next run
  - its last run, and how many runs and failures it had today
  - the last thing it reported
- **Activity**: events from all agents and failed runs, newest first.
- **Scheduled tasks**: Sidus's own tasks (a prompt sent to an agent session on a schedule) with their last result. A task whose last run failed is listed under **Needs you** until a run succeeds. They're managed on the Scheduled tasks page.
- **An agent's page**:
  - its runs, with output, events, and any Claude Code or Codex sessions that started in its folder during the run (for example `claude -p`), with their token counts
  - Quiet runs (finished OK with no output and no events) are hidden until you tick **Show quiet runs**.

## Run now and Pause

- **Run now** starts the job's crontab line with `/bin/sh` the way cron would: a clean environment, not Sidus's own. An agent that isn't in the crontab runs its last command again in its last folder.
- **Pause** makes `sidus-run` skip scheduled runs (exit 0) until you resume it, and counts the skipped runs. The crontab isn't changed. Run now still works while an agent is paused.

## Limits

- Sidus reads the crontab of the user it runs as, plus `/etc/crontab` and `/etc/cron.d`. In Docker that's the container's cron, not the host's, so Agents is most useful with the Proxmox or native install.
- Runs and events are kept for 30 days. A run's saved output is cut to its first 32 KB and last 224 KB.
- A run whose `sidus-run` process disappears (killed, or the machine restarted) is shown as **Lost**.
