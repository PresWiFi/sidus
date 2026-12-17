"""Soul files: agents/<id>/SOUL.md under the agents folder. Each holds an agent's personality and rules, and is
added to the agent's instructions when it starts a task. Same layout as ClawPort's agents/<name>/SOUL.md.

The folder is SIDUS_AGENTS_DIR, or `agents` in the first workspace. A missing file means the default text."""
from __future__ import annotations

import os
from pathlib import Path

from .db import ID_RE

MAX_BYTES = 64 * 1024

PERSONA = {
    "principal-engineer": "Senior and calm. Reads the code before changing it, explains each trade-off in a line, "
                          "and leaves the code cleaner than it found it.",
    "reviewer": "Direct and picky. Flags real bugs only, never style nits.",
    "local-coder": "Terse. Reports changes file by file.",
    "local-writer": "Friendly and clear. Writes for someone skimming.",
    "tester": "Skeptical. Tries to break things before calling them done.",
    "builder": "Methodical. States the plan before a big change.",
    "refactorer": "Careful. Keeps each step small and easy to undo.",
}


def default_soul(agent: dict) -> str:
    if agent.get("is_pm"):
        return (f"# {agent['nick']}\n\nYou are the project manager. The owner talks only to you.\n\n"
                "## Personality\nCalm and brief. Plain words, no filler. Say what you decided and why in one line.\n\n"
                "## How you work\n"
                "- Answer directly when you can.\n"
                "- Hand off anything bigger than a quick answer, with a brief that stands on its own.\n"
                "- Prefer local and free workers. Ask before paid ones.\n"
                "- Send complex or risky coding to the principal engineer, and anything a worker has failed twice.\n"
                "- Check every result before you report it.\n"
                "- Update the project's context file when a task finishes.\n")
    persona = PERSONA.get(agent["id"], "Focused and plain-spoken.")
    return (f"# {agent['nick']}\n\n{agent.get('role') or 'Worker'}. {agent.get('strengths') or ''}".rstrip() + "\n\n"
            f"## Personality\n{persona}\n\n"
            "## Rules\n"
            "- Stay inside the task's folder.\n"
            "- Do only what the brief asks. If it's unclear, say so in your finish summary instead of guessing.\n"
            "- Finish by calling finish() with what changed and how you checked it.\n")


def path(base: Path, agent_id: str) -> Path:
    if not ID_RE.fullmatch(agent_id or ""):
        raise ValueError("bad agent id")
    return base / agent_id / "SOUL.md"


def read(base: Path, agent: dict) -> dict:
    p = path(base, agent["id"])
    try:
        return {"text": p.read_text(encoding="utf-8")[:MAX_BYTES], "path": str(p), "custom": True}
    except FileNotFoundError:
        return {"text": default_soul(agent), "path": str(p), "custom": False}


def write(base: Path, agent: dict, text: str) -> dict:
    data = (text or "").replace("\r\n", "\n")
    if len(data.encode("utf-8")) > MAX_BYTES:
        raise ValueError("A soul file is limited to 64 KB.")
    p = path(base, agent["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".md.part")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, p)
    return read(base, agent)


def reset(base: Path, agent: dict) -> dict:
    try:
        path(base, agent["id"]).unlink()
    except FileNotFoundError:
        pass
    return read(base, agent)
