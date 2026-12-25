# Scheduled tasks on the Team (formerly Agents)

Every job that runs on its own is a scheduled task with an owner from the Team. Each member's card and page lists theirs: name, group, schedule, last run, runs today, last event, what needs you (with a reply box), and **Run now**, **Pause** and **Edit**. Jobs with no owner are under **Unassigned** on the Team page. The badge on **Team** counts what needs you and what is failing. `#/agents` addresses redirect to the owner's page.

There are two modes:

- **Script**: a fixed command run through `sidus-run`. No model, no tokens. Each run of an owned task is also listed as a finished task (Tasks and Activity show the latest one per schedule; Costs counts all, with 0 tokens).
- **Agent**: each time it is due, Sidus makes an ordinary task for the owner from the brief. It follows the worker's approval setting, fallbacks and plan limits, and Claude work waits while usage is at 70% or unknown (the daily check's hold). Each run is capped (default 60,000 tokens and 20 minutes). After 3 failures in a row the task pauses itself and sends a notification. The worker has `report` and `replies` tools that work like `sidus-run event` and `sidus-run replies`. A Polaris-owned run starts without approval.

A time that comes while the last run is still going is skipped and logged. A time missed while Sidus was down runs once. Schedules are every N minutes, daily, weekly or a cron expression.

## Existing cron jobs

Jobs already known to Sidus (in `agents.db` or a `sidus-run` crontab line) become script tasks with no owner and a suggested one. Confirm it or leave it unassigned on the Team page. Nothing else changes: crontab lines, `sidus-run`, `flock`, history and output stay as they are, and cron keeps starting them. While a crontab line runs a job, its schedule, command and mode can't be edited in Sidus.

A script task made in Sidus with a schedule is started by Sidus itself (no crontab line is written), with cron's environment.

Jobs write to `<data>/agents.db`; templates are in `<data>/pm.db`.

## Track a job

Run the job through `sidus-run` and give it a short name (a-z, 0-9, `.`, `_`, `-`):

```
# before
*/15 * * * * cd /root/shop && flock -n data/p.lock .venv/bin/python personalizer.py >> data/p.log 2>&1
# after
*/15 * * * * cd /root/shop && flock -n data/p.lock /usr/local/bin/sidus-run personalizer -- .venv/bin/python personalizer.py >> data/p.log 2>&1
```

`sidus-run` runs the command and records the start time, end time, exit code and output. The output is also passed through, so an existing log file keeps filling, and the job's exit code is passed back to cron. Put `sidus-run` inside `flock`. That way, a run skipped because the previous one is still going isn't recorded as a failure.

The Team page lists the other jobs in your crontab under **Other cron jobs**, each with a suggested line you can copy.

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

An agent can ask you something and wait for your answer, typed on the Team page:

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

## A task's page

Click a task's name for its runs, with output, events, and any Claude Code or Codex sessions that started in its folder during the run. Quiet runs (OK, no output, no events) are hidden until you tick **Show quiet runs**. **Delete** removes a task that isn't in the crontab, with its history.

## Run now and Pause

- **Run now** starts the job's crontab line with `/bin/sh` the way cron would: a clean environment, not Sidus's own. An agent that isn't in the crontab runs its last command again in its last folder.
- **Pause** makes `sidus-run` skip scheduled runs (exit 0) until you resume it, and counts the skipped runs. The crontab isn't changed. Run now still works while an agent is paused.

## Limits

- Sidus reads the crontab of the user it runs as, plus `/etc/crontab` and `/etc/cron.d`. In Docker that's the container's cron, not the host's, so this is most useful with the Proxmox or native install.
- Runs and events are kept for 30 days. A run's saved output is cut to its first 32 KB and last 224 KB.
- A run whose `sidus-run` process disappears (killed, or the machine restarted) is shown as **Lost**.
