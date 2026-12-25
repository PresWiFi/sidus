# Business templates

A template adds a goal with milestones and two or three workers. The shipped ones: software project, content publishing and small online shop.

## Use

1. Turn on **Settings > Automation > Business templates**, and **Planning** (needed to apply).
2. Open **Team > Templates**. **What Apply adds** shows every goal, milestone and worker.
3. Click **Apply**. The workers are turned off; turn on the ones you want.

A template can be applied once until you undo it. A worker whose name is taken gets a number.

## Undo

**Undo** removes what nobody has changed or used since. Kept items are listed with the reason, for example a worker that was turned on or has had a task, or a milestone with a task. Kept items stay yours; applying again adds new ones.

## Files

Templates are JSON files in `sidus/templates/`. `parse()` in `sidus/pm/templates.py` checks the format: no other keys are allowed. Changes to these files aren't auto-merged.
