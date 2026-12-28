"""/api/chat: any session as a conversation. Reads its transcript and live status, types messages into its tmux
tab, starts it again when it has stopped, and answers its questions and permission requests."""
from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import asks, tmux
from .codex_sessions import codex_index, transcript as codex_transcript
from .config import settings
from .notify.telegram import scrub
from .sessions import index, transcript
from .store import all_meta

router = APIRouter(prefix="/api/chat")
MAX_TEXT = 100_000
SHELLS = {"bash", "zsh", "sh", "fish", "dash"}
SETTLE = 3      # seconds to wait for Claude Code to move on after a request was just answered
READY = 15      # seconds a message waits for a chat that is still starting
STARTING = 20   # seconds an agent gets to come up before its tab counts as exited


async def _run(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except KeyError:
        raise HTTPException(404, "Not found")
    except (ValueError, tmux.TmuxError) as e:
        raise HTTPException(400, str(e))


def _find(sid: str):
    return (index.get(sid) or codex_index.get(sid)) if sid else None


def _live(sid: str, name: str) -> dict | None:
    """The running tab, by tmux name or conversation ID."""
    live = tmux.list_sessions()
    return (next((s for s in live if name and s["name"] == name), None)
            or next((s for s in live if sid and s["claude_id"] == sid), None))


def trust_prompt(screen: str) -> bool:
    return "trust this folder" in screen.lower() and "enter to confirm" in screen.lower()


def phase(live: dict | None, screen: str = "") -> str:
    """stopped | starting | trust | exited | busy | waiting | idle"""
    if not live:
        return "stopped"
    agent = live.get("claude")
    if agent:
        return agent.get("status") if agent.get("status") in ("busy", "waiting") else "idle"
    if trust_prompt(screen):
        return "trust"
    return "starting" if time.time() - live["created"] < STARTING else "exited"


def chat(sid: str, name: str, limit: int, rev: str) -> dict:
    live = _live(sid, name)
    sid = (live or {}).get("claude_id") or sid
    s = _find(sid)
    if not live and not s:
        raise KeyError(sid)
    screen = ""
    if live and (not live["claude"] or live["claude"].get("status") == "waiting"):
        screen = tmux.capture(live["name"], 0)
    status = phase(live, screen)
    open_asks = asks.pending().get(sid or "", []) if live else []
    if live and live.get("screen_status") != "waiting":
        # A permission prompt answered in the terminal is over, even if its hook is still closing.
        open_asks = [a for a in open_asks if a["kind"] == "question"]
    show = screen if not open_asks and status in ("waiting", "trust") else ""
    try:
        st = s.path.stat() if s else None
        size = f"{st.st_size}.{st.st_mtime_ns}" if st else "0"
    except OSError:
        size = "0"
    new_rev = "|".join([sid or "", size, status, ",".join(a["id"] for a in open_asks), str(hash(show)), str(limit)])
    out = {"sid": sid, "name": (live or {}).get("name"), "status": status, "rev": new_rev}
    if rev == new_rev:
        return {**out, "unchanged": True}
    fn = codex_transcript if s and s.agent == "codex" else transcript
    items = fn(s, limit + 1) if s else []
    return {**out, "items": items[-limit:], "more": len(items) > limit, "asks": open_asks, "screen": show,
            "agent": (s.agent if s else None) or (live or {}).get("agent") or "claude",
            "cwd": (s.cwd if s else None) or (live or {}).get("cwd") or ""}


@router.get("")
async def get_chat(sid: str = "", name: str = "", limit: int = 300, rev: str = ""):
    return await _run(chat, sid, name, max(20, min(limit, 5000)), rev)


# ---------- sending ----------

def _coming_up(live: dict) -> bool:
    """A new tab whose agent isn't there yet: its login shell may take a moment."""
    return live.get("exit") is None and phase(live, tmux.capture(live["name"], 0)) == "starting"


def deliver(live: dict, text: str) -> bool:
    """Send a message to a running agent: as the answer to an open question (returns True), else typed into its tab.
    Never typed into a tab where the agent isn't running, because there it would be a shell command."""
    if not live.get("claude") and not _coming_up(live):
        raise ValueError("The agent isn't running in this tab. Open the terminal to check on it.")
    begun = time.monotonic()
    while True:
        open_asks = asks.pending().get(live.get("claude_id") or "", [])
        question = next((a for a in open_asks if a["kind"] == "question"), None)
        if question:
            asks.reply(question, text)
            return True
        status, waited = live["claude"].get("status") if live.get("claude") else "starting", time.monotonic() - begun
        if status not in ("waiting", "starting"):
            tmux.send_message(live["name"], text)
            return False
        if status == "starting":   # it would get a longer message in pieces
            if waited > READY:
                raise ValueError("It's still starting. Send this in a moment.")
        elif open_asks or waited > SETTLE:
            raise ValueError("Answer the open request first.")
        time.sleep(0.1)
        live = _live("", live["name"]) or {}
        if not live.get("claude") and not (live and _coming_up(live)):
            raise ValueError("The agent has stopped. Send this again to continue the chat.")


def send(sid: str, name: str, text: str) -> dict:
    text = text.strip()[:MAX_TEXT]
    if not text:
        raise ValueError("Nothing to send")
    live = _live(sid, name)
    if live and live.get("claude"):
        answered = deliver(live, text)
        return {"name": live["name"], "sid": live["claude_id"], "answered": answered}
    sid = (live or {}).get("claude_id") or sid
    if live:
        state = phase(live, tmux.capture(live["name"], 0))
        if state == "trust":
            raise ValueError("Answer the folder trust question first.")
        if state == "starting":
            raise ValueError("It's still starting. Send this in a moment.")
        if live["command"] not in SHELLS:
            raise ValueError(f"The agent has exited and {live['command']} is running in its tab. Open the terminal.")
    s = _find(sid)
    if not s or not s.cwd:
        raise ValueError("This chat has no saved conversation, so it can't be continued.")
    from .pm import api as pm_api
    if live:
        tmux.kill(live["name"])   # only the shell left behind after the agent exited
    if own := pm_api.resume_options(sid):   # one of the project manager's, which has a sandbox
        r = tmux.new_session(settings.workspaces[0], **own, prompt=text)
        return {"name": r["name"], "sid": sid, "resumed": True}
    label = (all_meta().get(sid) or {}).get("name") or s.custom_title or s.ai_title or Path(s.cwd).name
    r = tmux.new_session(s.cwd, label=scrub(label)[:60], resume=sid, prompt=text, **tmux.resume_options(sid, s.agent))
    return {"name": r["name"], "sid": sid, "resumed": True}


class SendIn(BaseModel):
    sid: str = ""
    name: str = ""
    text: str


@router.post("/send")
async def post_send(body: SendIn):
    return await _run(send, body.sid, body.name, body.text)


def _input_box(screen: str) -> str:
    """The text in Claude Code's message box: what follows the last prompt mark, up to the line under the box."""
    box: list[str] = []
    for line in reversed(screen.splitlines()):
        if line.startswith("❯"):
            return " ".join([line[1:].strip(), *reversed(box)]).strip()
        box = [] if re.match(r"\s*[─━]{8,}", line) else [*box, line.strip()]
    return ""


def stop(name: str) -> dict:
    """Interrupt the agent. Stopped before it produced anything, Claude Code un-sends the message and puts it back
    in its own box, where the next message would be added to it. Clear that and return the text instead."""
    live = _live("", name)
    if not live or not live.get("claude"):
        raise ValueError("The agent isn't running.")
    s = _find(live["claude_id"])
    tmux.send_key(name, "Escape")
    if live["agent"] != "claude" or not s:
        return {"unsent": ""}
    squash = lambda t: re.sub(r"\s+", "", t)  # noqa: E731 - the box wraps lines
    end = time.monotonic() + SETTLE
    while time.monotonic() < end:
        time.sleep(0.15)
        items = transcript(s, 50)
        if items and items[-1]["role"] == "note":
            break     # the log says it was interrupted mid-turn
        live = _live("", name)
        if not live or (live.get("claude") or {}).get("status") != "idle":
            continue
        last = next((i["text"] for i in reversed(items) if i["role"] == "user"), "")
        box = squash(_input_box(tmux.capture(name, 0)))
        if last and box and squash(last).startswith(box[:60]):
            tmux.send_key(name, "C-c")   # clears the box
            return {"unsent": last}
    return {"unsent": ""}


class StopIn(BaseModel):
    name: str


@router.post("/stop")
async def post_stop(body: StopIn):
    if not tmux.valid_name(body.name):
        raise HTTPException(400, "Bad session name")
    return await _run(stop, body.name)


# ---------- answers ----------

class AnswerIn(BaseModel):
    answers: dict[str, str] | None = None   # question text -> answer
    allow: bool | None = None               # a permission request
    suggestion: int | None = None           # with allow: the "always" option to apply
    message: str = ""                       # with deny: what to do instead
    terminal: bool = False                  # leave it to the prompt in the terminal


def answer(ask_id: str, body: AnswerIn) -> dict:
    try:
        a = asks.get(ask_id)
    except KeyError:
        raise ValueError("This was already answered.")
    if body.terminal:
        asks.to_terminal(a)
    elif body.answers is not None:
        asks.answer_question(a, body.answers)
    elif body.allow is not None:
        asks.decide(a, body.allow, body.suggestion, body.message)
    else:
        raise ValueError("Nothing to answer with")
    return {"ok": True}


@router.post("/asks/{ask_id}")
async def post_answer(ask_id: str, body: AnswerIn):
    return await _run(answer, ask_id, body)


class TrustIn(BaseModel):
    name: str
    trust: bool


def trust(name: str, yes: bool) -> dict:
    """Answer Claude Code's "Trust this folder?" screen, checking the highlighted line before pressing Enter."""
    for _ in range(40):
        screen = tmux.capture(name, 0)
        if not trust_prompt(screen):
            raise ValueError("The folder trust question isn't open any more.")
        line = next((l for l in screen.splitlines() if "❯" in l and re.search(r"\b(yes|no)\b", l, re.I)), "")
        on_yes = bool(re.search(r"\byes\b", line, re.I))
        if line and on_yes == yes:
            tmux.send_key(name, "Enter")
            return {"ok": True}
        tmux.send_key(name, "Down")
        time.sleep(0.25)
    raise ValueError("Couldn't answer it from here. Use the terminal.")


@router.post("/trust")
async def post_trust(body: TrustIn):
    if not tmux.valid_name(body.name):
        raise HTTPException(400, "Bad session name")
    return await _run(trust, body.name, body.trust)


# ---------- attachments ----------

def uploads_dir() -> str:
    """Today's folder for files attached in a chat: <first workspace>/.sidus/uploads/YYYY-MM-DD."""
    d = Path(settings.workspaces[0]) / ".sidus" / "uploads" / time.strftime("%Y-%m-%d")
    d.mkdir(parents=True, exist_ok=True)
    return os.path.realpath(d)


@router.post("/uploads")
async def uploads():
    return {"dir": await _run(uploads_dir)}
