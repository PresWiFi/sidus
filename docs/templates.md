# Business templates and industry presets

A preset adds goals with milestones and a team of turned-off workers, each with an "About this role" text in its SOUL.md.

| Preset | For |
| --- | --- |
| Systems administration | helpdesk, endpoints (Intune, Windows, macOS, Linux), identity and M365, servers, network, backups, documentation |
| Cybersecurity | findings, hardening, incident readiness |
| Managed IT services | tickets, standard setups and reports for several clients |
| Marketing agency | campaigns, content and client reports |
| Local service business | enquiries, quotes, listings and repeat work |
| Software project, Content publishing, Small online shop | smaller starting teams |

## Setup questions

First-run setup asks what kind of work this is, plus optional questions: what the business does, team size, main tools and what to help with first. It can be skipped, and works without a linked AI platform.

Picking a preset turns on **Business templates** and **Planning** and applies it as you. "Something else" only saves the answers. Run it again from **Team > Templates**, or open `#/welcome/work`; an applied preset isn't applied twice.

The project manager gets the answers in the instructions of each new chat, marked as your description. They change no permission.

## Use

1. Turn on **Settings > Automation > Business templates**, and **Planning** (needed to apply).
2. Open **Team > Templates**. **What Apply adds** shows every goal, milestone and worker.
3. Click **Apply**. The workers are turned off; turn on the ones you want.

A preset can be applied once until you undo it. A worker whose name is taken gets a number.

## Project manager

While **Business templates** is on, the project manager's own chat can:

- `list_presets`, `preview_preset`
- `apply_preset`, and `undo_preset` for what it applied itself
- `tailor_worker`: change the role, nick, strengths or "About this role" text of a worker a preset added
- `tailor_worker` with `turn_on`: only with **Project manager decides hires** on, within the hire budget and worker limit
- `undo_tailoring`

It can't overwrite what you changed, or turn on a worker you turned off or whose model, folder or limits you changed. Changes are logged as its own, listed in **Team > Changes** where you can undo them, and count toward its 10 team changes a day. Its mutating tools need the sandbox. Workers don't get these tools.

## Undo

**Undo** removes what nobody has changed or used since. Kept items are listed with the reason, for example a worker that was turned on, edited or tailored (also if that was undone), or a milestone with a task. Kept items stay yours; applying again adds new ones.

## Files

Presets are JSON files in `sidus/templates/`. `parse()` in `sidus/pm/templates.py` checks the format: no other keys are allowed, so a file can't set a model, folder, command or access. Changes to these files aren't auto-merged.
