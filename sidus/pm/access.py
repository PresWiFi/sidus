"""Effective per-agent grants. Denials can only remove existing access."""

KEYS = frozenset(("code", "homelab", "ask_member", "request_hire", "memory_read", "memory_write"))
# What the release agent is never given: a key, root, outsiders' or teammates' words, or a say in a review.
RELEASE_NEVER = {"homelab": "homelab", "operator": "operator", "hook": "webhook", "thread": "question", "review_of": "review",
                 "scheduled": "scheduled"}


def release_refuses(agent: dict, task: dict) -> str | None:
    """Why this task isn't one for the release agent; None for any other agent."""
    kind = next((name for key, name in RELEASE_NEVER.items() if task.get(key)), None) if agent.get("release") else None
    return f"is the release agent and takes no {kind} tasks" if kind else None


def grants(agent: dict, task: dict | None) -> dict[str, bool]:
    task = task or {}
    if task.get("hook"):
        return dict.fromkeys(KEYS, False)   # started by a webhook: it reads its folder and reports to the owner
    # Operators run outside the sandbox and keep their existing machine access.
    operator = bool(agent.get("operator"))
    baseline = {
        "code": operator or task.get("kind", "read") == "code",
        "homelab": bool(agent.get("homelab") and task.get("homelab")),
        "ask_member": not operator,
        "request_hire": not operator and (not task or not task.get("thread")),
        # What it may read or write is narrowed further in memory.py; without these it's nothing.
        "memory_read": not operator,
        "memory_write": not operator and not task.get("thread") and not task.get("review_of"),
    }
    if operator:
        return baseline
    if agent.get("release"):
        baseline.update(homelab=False, ask_member=False, request_hire=False, memory_read=False,
                        memory_write=False)
    for key in agent.get("denied", ()):
        if key in KEYS:
            baseline[key] = False
    return baseline
