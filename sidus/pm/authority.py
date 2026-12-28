"""What the project manager may do on the platform it runs on.

On Claude, Codex and Gemini the owner's settings decide, as before. On a local model, OpenRouter or OpenCode it only
proposes: every task it hands out waits for the owner, its merges are never automatic, and the tools that decide
something are gone. The owner's pm_same_authority setting lifts that. Only the web sign-in reaches it, and picking
another platform or model turns it off again. mcp.Server, the runner and policy.py enforce this; prompts only repeat it.
Standard library only, like db.py. A task or merge keeps the mark `proposed`, so a later switch doesn't start it."""
from __future__ import annotations

from . import adapters

# Tools of the project manager that change something without the owner.
DECIDES = frozenset(("cancel", "backlog_remove", "goal_save", "milestone_save", "disable_worker", "add_worker", "retire_worker",
                     "restore_worker", "change_role", "move_task", "undo_team_change", "apply_preset", "undo_preset",
                     "tailor_worker", "undo_tailoring"))
REFUSED = ("On this platform the project manager only proposes, so it can't do this. The owner can do it in Sidus, or allow it "
           "on the project manager's Team page.")
PROMPT = """## You only propose

The owner decides everything on this platform, and Sidus enforces it:
- Every task you hand out waits for the owner's OK, and so does every merge and deploy.
- You can't cancel tasks, close goals, change the team or decide hire requests: forward those with your advice.
- ask_member only reaches the owner.
Say plainly what you propose and why, so that the owner can decide."""


def same(d) -> bool:
    """Whether the owner gave it the same authority as on Claude. Read here too, so that db.py's users need no policy."""
    return (d.get_meta("policy") or {}).get("pm_same_authority") is True


def limited(d) -> bool:
    """Whether the picked project manager only proposes."""
    pm = d.pm()
    return bool(pm) and adapters.get(pm["adapter"]).pm_proposes and not same(d)
