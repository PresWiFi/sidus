# Auto-merge and auto-deploy

A merge waits for Sidus's [test](#test-runs) of the merge result. With the [project manager sandbox](security.md#project-manager-sandbox) on, you click **Merge** and **Deploy**; the settings below can do either for you.

**Settings > Automation**, both off by default. Only the owner's web sign-in can read or change them (`/api/pm/policy`, `/api/pm/rollback`); the project manager and workers have no tool for it and still can't merge or deploy. The project manager can [ask for a deploy](#deploy-requests), or start one if you turned on [deploys without a click](#deploy-without-a-click).

## Test runs

Set a test command per repository under Settings > Automation (or one for all others). Only the owner's web sign-in can set it; no MCP tool or file in a repository can. When a code task ends with changes, Sidus runs the command on the merge result (what merging the task's branch into its base branch gives) and shows its result (passed, failed, timed out, not checked) next to the worker's on the Tasks page, in `collect()` and in the report to the project manager, which waits for it. It runs in the worker sandbox, without SSH keys, AI logins or Sidus tokens, on a throwaway copy, for at most 30 minutes; only the end of its output is kept. While Sidus is paused no run starts, and "Stop all" ends the one in progress; it runs again after you resume. The network is shared, as for workers. With no command or with `SIDUS_SANDBOX=off` nothing runs. Files git ignores (such as `.venv`) aren't in the copy, so the command has to set up what it needs.

- A branch that doesn't merge shows as failed.
- The result is stored with the two commits it was run on. When either branch moves, or the command changes, it is void: a proposed merge is then tested again, whether or not something holds it.
- **Merge** is refused while the result is missing, running or void. A failed result for the current commits doesn't stop your click. Without a command or the sandbox there is nothing to wait for.
- Each merge moves the base branch, so other proposed merges into it are tested again, one at a time. **Merge all proposed** stops there.

### Guard tests

For the [Sidus repository](#the-sidus-repository), each of these runs starts with the tests in `tests/guards/`. They check Sidus's security rules: every route needs a sign-in, workers' and managers' tokens can't merge or change the policy, a worker's sandbox holds no SSH keys (apart from the homelab rules) and none of Sidus's data, and the settings need the web sign-in.

- The copy that runs is the live branch's (the checkout's current commit if no live branch is set for it), so a branch that edits or deletes them is still held to the live ones. Its `conftest.py` files, pytest settings and plugins are ignored.
- `requirements.txt` comes from the merge result and `requirements-dev.txt` from the live branch. They are installed in the sandbox with `uv`, or `venv` and `pip`, on each run, so this needs the network.
- Your test command only starts if the guards pass. Each has its own 30 minutes.
- They need a test command to be set: without one Sidus runs nothing.

A branch that changes a rule on purpose, such as a new public route or a new system path in the worker sandbox, fails until you merge the updated guard: click Merge yourself. The branch's own code runs in the same process as the guards, so they catch a check that was removed, not code written to fool them.

## Auto-merge

A proposed task is merged the same way the Merge button does it, if all of these hold:

- it finished as done;
- a review by a different worker than the author approves it, and no review wants changes. A task handed out without review stays proposed until you ask for one on the Tasks page;
- it brings no other task's unmerged work (earlier attempts it retries don't count), and no commits of a discarded task;
- git merges it without conflicts;
- your **test command** passes on the merge result, in the [test run](#test-runs) above. Sidus runs it itself, in the worker sandbox, on a throwaway copy, for at most 30 minutes. What the worker reports about its tests is ignored. With no command set, or with `SIDUS_SANDBOX=off`, nothing is merged automatically. Files git ignores (such as `.venv`) aren't in the copy, so the command has to set up what it needs.

Otherwise it stays proposed, and the Tasks page, Activity and Telegram say why. "Stop all" pauses auto-merge and auto-deploy too. The Merge and Merge all buttons work as before.

### The Sidus repository

A repository that is the deploy checkout, the installed copy, or holds `sidus/__init__.py` has one more rule: no changed path may be protected. These always are:

`sidus/**` `tests/**` `proxmox/**` `docs/security.md` `sidus/integrations.py` (what integration tokens can reach) `.gitattributes` `*.env*` `requirements*.txt` `*.py` `*.pyw` `*.pth`, any symlink or submodule, any `.so`, `.pyd` or `.pyc` file, and any new package.

So changes to Sidus's code are never merged automatically unless you turn on [the setting below](#sidus-code-without-a-click): each one needs your click on Merge. The box in Settings adds patterns; it can't remove these. A pattern without `/` is tried on every part of a path, one with `/` on every leading part, and a `.py` pattern also matches what Python would import instead (`sidus/auth.py` matches `sidus/auth/__init__.py`). Other repositories have no protected files.

### Sidus code without a click

**Auto-merge Sidus's own code** (`merge_sidus`), off by default. It works only with auto-merge on and while the project manager's running chat is [sandboxed](security.md#project-manager-sandbox). Otherwise the list above applies. With it on, these holds replace the list, on top of the auto-merge rules:

- **Approval:** a worker who didn't work on the change approved the exact commit the branch is at, on a plan or paid model (never free or local).
- **Reviewer's damage answer:** any reviewer who answered yes or unsure holds it. That stays after a new commit, a retry or another review.
- **Project manager's damage answer:** yes, unsure, missing, or about another commit holds it. Only you can lift another's hold, by clicking Merge.
- **Tests:** your test command and the [guard tests](#guard-tests) pass on the merge result. A change under `tests/guards/` is held, and so is everything if the live branch has no guard tests.
- **Requirements and packaging files** (such as `requirements*.txt`, `pyproject.toml`, `setup.py`, lock files) are held, because the guard tests install them.
- **Not readable in a diff:** links, submodules, binary and compiled files, `.gitattributes`, `.gitmodules`.
- **Sidus runs straight from that checkout,** so a merge would change it at once.
- **Your own patterns** in Settings.

The message on a held task names who holds it and why.

### What still needs you or a worker

The project manager only calls `propose_merge`; Sidus merges, so this works the same when [its chat is sandboxed](security.md#project-manager-sandbox).

| Held because | Who |
|---|---|
| Protected files in the Sidus repository, or a hold of `merge_sidus` | You: Merge |
| No review, or the worker ended without reporting | You: ask for a review on the Tasks page, or Merge |
| It brings another task's unmerged or discarded work | You: merge that one first, or Merge |
| The review wants changes, the tests fail, or there are conflicts | A worker, in a new task |
| No test command, or `SIDUS_SANDBOX=off` | You: set it |
| The checkout is on another branch, in the middle of a merge, or has uncommitted changes to the same files | You: the sandboxed project manager can't write there |

## Auto-deploy

Set the Sidus checkout to deploy from and its live branch, and choose which merges into it are deployed:

- **a merge you clicked** (default);
- **any merge**, including automatic ones. Sidus code can then reach the server without you seeing it.

1. It waits until no worker is running a task, unless "Deploy even if busy" is on.
2. The branch's committed `sidus/` folder is exported.
3. A separate process (`systemd-run`, unit `sidus-deploy-*`) backs up the install, without `.venv`, to `/opt/sidus.bak-<old version>`, swaps `sidus/` in one step, writes the version to `~/.sidus` and restarts the `sidus` service. tmux sessions keep running (`KillMode=process`). The last 5 backups are kept.
4. Within 90 s, twice in a row: `/api/auth/state` answers, and the project manager's tick reports the deployed version and has advanced since the restart. If not, the backup is restored, the service restarted, and you get a warning.

The virtual environment isn't touched: if a release changes `requirements.txt`, install the packages first, or the deploy rolls back.

**Auto-deploy and deploys without a click turn themselves off** after a rollback (automatic or yours), and after a deploy that was cut off or couldn't be restored.

## Deploy requests

The project manager can ask for a deploy with `request_deploy(note)`. The tool takes only the note: the checkout and live branch are the ones set here (auto-deploy can stay off). Sidus pins the branch's newest commit and shows a card on the Tasks page with the versions, commits and changed files. Only the owner's web sign-in can click **Deploy**; the pinned commit is then deployed as in steps 2 to 4 above, at once, also while workers run. Commits made after the request aren't included. A new request replaces one that waits.

It is refused, both when asked and when clicked, if a deploy is running, Stop all is on, or `requirements.txt` differs from the installed one (`requirements.txt` in the install folder, or if that is missing, the one of the commit that matches the installed code). In that last case install the packages and copy the new file into the install folder first.

### Deploy without a click

Off by default. With it on, `request_deploy` starts the deploy itself, with the same pinned commit, job, health check and rollback, and you get a message. It still takes only a note, and is refused for the same reasons. Only the project manager's own chat can do this; other connected sessions still leave a card. It turns itself off whenever auto-deploy does. Rolling back stays yours.

`host_status()` gives the project manager the service state, the last deploy, the live version and the last 60 log lines. The values of Sidus's environment variables, tokens, setup codes and query strings are removed from the lines; a secret in an unknown form could still get through.

## Release agent

**Release agent** (`release_agent`), off by default. Turning it on adds a worker, Capella (id `release-agent`), for the judgement in a release: merge order, changelog, deploy notes. Sidus still tests, merges and deploys. It needs the worker sandbox and runs on a Claude or ChatGPT plan. The project manager has to name it as worker; Sidus never picks it for other work. Turning the setting off turns the agent off, and a task it is still running keeps only `finish`.

| Tool | What it does |
|---|---|
| `release_plan()` | The finished, unmerged branches of its task's repository, with files, reviews, test results, what they were built on, and the merge order of the proposed ones |
| `release_test(id)` | The [test run](#test-runs) of the merge result. Queues one if there is no result for the current commits |
| `release_propose(id, note)` | Proposes the merge, as `propose_merge` does. You decide, or the [auto-merge](#auto-merge) rules if you turned them on |
| `request_deploy(note)` | Leaves a [deploy request](#deploy-requests). Always a card, also with "Deploy without a click" on |
| `host_status()` | As for the project manager |
| `finish` | Ends its task, as for every worker |

For the changelog it gets a code task: the edit is on its own branch, and is reviewed and merged like any other. For a change to Sidus the project manager still answers the damage question, with `propose_merge`. What it can't do: [Security](security.md#release-agent).

### Conflict tasks

When a proposed merge conflicts, Sidus takes the proposal back and gives the release agent a conflict task. It begins merging the live branch into a copy of the work, the agent edits the files in conflict, and Sidus commits. Then:

- Another worker has to approve the result, and it has to pass Sidus's [test run](#test-runs), before anyone can merge it, you included. Whoever wrote the original work, or work it was built on, doesn't count as another worker.
- The same goes for a task built on the result. It can't be merged until the result, or that task as it is now, is approved, and it has to pass the test run.
- The project manager proposes it like any other merge. Merging it, or a task built on it, also closes the task whose conflicts it resolved.
- Each task gets one conflict task. If that fails or you discard it, Sidus doesn't start another. If it ends without finishing, the merge isn't committed, and Retry begins it again.

It needs a test command for the repository. With the release agent off, conflicts are only reported.

Sidus never commits or merges leftover conflict markers (`<<<<<<<`, `|||||||`, `>>>>>>>` at the start of a line), whoever wrote them and also with the release agent off. `finish` tells the worker which files have them. Lines that were already in the file are fine.

## Team changes

**Project manager changes its team** (`pm_team`), off by default. The project manager's chat can then add workers (`add_worker`), turn them off and on, change their role and move tasks that haven't started. Two settings cap the workers it adds or hires: **Monthly tokens for workers it adds** (`team_month_tokens`, 3,000,000) and **Most workers it may add** (`team_max_added`, 3). Every change is listed on **Team > Changes** (`#/team/changes`), with Undo while the setting is on. Limits: [Security](security.md#project-manager-team-changes).

## Roll back

- The link in Activity and Telegram, or the Automation card.
- On the server: `/opt/sidus/.venv/bin/python -m sidus rollback` (from `/opt/sidus`).
- If Sidus can't start at all: `python3 /opt/sidus.rollback.py`. Each deploy writes it (with `sidus.rollback.json`) next to the install; it uses only the standard library.

All restore the backup of the last deploy, with the same health check. Nothing is reverted in git, so the next deploy ships those commits again.

## A cut-off deploy

If the deployer is killed or the machine reboots mid-deploy, Sidus notices at startup, cleans up, turns auto-deploy off and tells you. The swap is atomic (`renameat2`), so `sidus/` stays in place. On a file system without it, `python3 /opt/sidus.rollback.py repair` puts a missing `sidus/` back; new Proxmox installs run that before each start. On an existing install, add to the unit:

```
ExecStartPre=-/usr/bin/python3 /opt/sidus.rollback.py repair
```

| Variable | Meaning |
|---|---|
| `SIDUS_DEPLOY_TARGET` | Installed copy to replace. Default: the folder Sidus runs from. |
| `SIDUS_DEPLOY_SERVICE` | systemd service to restart. Default `sidus`. |
| `SIDUS_PUBLIC_URL` | Address used in message links, e.g. `https://sidus.example.com`. Default: `http://<this machine's LAN address>:<port>`. Set it in Docker, where Sidus only knows the container's address, and behind a reverse proxy. |

[Back to the README](../README.md)
