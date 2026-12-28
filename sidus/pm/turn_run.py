"""The project manager's chat on a CLI that only runs once per message: python turn_run.py FOLDER
opencode_run.py builds on this one for OpenCode, which stays running.

It stays in the tab, takes messages the way a chat program does (typed or pasted, then Enter; Escape interrupts) and runs
the CLI once for each. FOLDER/history.jsonl gets everything said, FOLDER/status.json says busy or idle.
FOLDER/conf/run.json says what to run; the project manager can't write there. Standard library only, and nothing from
Sidus: it runs on its own, also in the sandbox."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

START, END = b"\x1b[200~", b"\x1b[201~"          # around a paste
CSI = re.compile(rb"\x1b[\[O][0-9;?]*[ -/]*[@-~]")   # an arrow key and the like
PART = re.compile(rb"\x1b(\[[0-9;?]*[ -/]*)?|\x1bO")
SEED_MAX = 60_000          # bytes of earlier conversation given to a CLI that doesn't remember it
ARG_MAX = 120_000          # bytes in one argument; Linux takes 128 KiB
RESULT_MAX = 4000
SILENT = 30 * 60           # a CLI that says nothing for this long is stopped
KILL_AFTER = 3             # seconds between asking a CLI to stop and ending it


def clean(text) -> str:
    """Without control characters, which could change the terminal."""
    return "".join(c for c in str(text) if c in "\n\t" or c.isprintable())


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Keys:
    """Turns what the terminal sends into messages."""

    def __init__(self):
        self.buf, self.line, self.pasting = b"", bytearray(), False

    def feed(self, data: bytes, final: bool = False) -> list[tuple[str, str]]:
        """[("send", text) | ("stop", "")]. `final`: nothing followed for a moment, so a lone Escape is one."""
        self.buf += data
        out = []
        while self.buf:
            b = self.buf
            if self.pasting:
                i = b.find(END)
                if i < 0:
                    keep = next((n for n in range(len(END) - 1, 0, -1) if b.endswith(END[:n])), 0)
                    self.line += b[:len(b) - keep]
                    self.buf = b[len(b) - keep:]
                    break
                self.line += b[:i]
                self.buf, self.pasting = b[i + len(END):], False
            elif b[0] == 0x1b:
                if b.startswith(START):
                    self.buf, self.pasting = b[len(START):], True
                elif m := CSI.match(b):
                    self.buf = b[m.end():]
                elif PART.fullmatch(b) and not final:
                    break
                else:
                    out.append(("stop", ""))
                    self.buf = b"" if PART.fullmatch(b) else b[1:]
            else:
                self.buf = b[1:]
                if b[0] in (13, 10):
                    text = self.line.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n").strip()
                    self.line.clear()
                    if text:
                        out.append(("send", text))
                elif b[0] == 3:
                    self.line.clear()
                    out.append(("stop", ""))
                elif b[0] in (8, 127):
                    while self.line and self.line.pop() & 0xC0 == 0x80:
                        pass
                elif b[0] >= 32 or b[0] == 9:
                    self.line.append(b[0])
        return out


class Chat:
    def __init__(self, folder: Path):
        self.folder = folder
        self.conf = json.loads((folder / "conf/run.json").read_text(encoding="utf-8"))
        self.system = (folder / "conf/system.md").read_text(encoding="utf-8")
        self.session = ""         # the CLI's own id for the conversation
        self.said: list[tuple[str, str]] = []
        self.text = ""            # a reply that is still coming in
        self.ok = False
        self.why = ""
        self.counted = 0          # tokens of this turn
        try:
            lines = (folder / "history.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            lines = []
        for raw in lines:
            try:
                x = json.loads(raw)
                if x["role"] == "session":   # OpenCode's
                    self.session = str(x["id"])
                elif x["role"] in ("user", "assistant"):
                    self.said.append((x["role"], str(x["text"])))
            except (ValueError, KeyError, TypeError):
                continue
        self.log = open(folder / "history.jsonl", "a", encoding="utf-8")

    def status(self, status: str) -> None:
        tmp = self.folder / "status.tmp"
        tmp.write_text(json.dumps({"status": status}))
        os.replace(tmp, self.folder / "status.json")

    def show(self, text: str) -> None:
        sys.stdout.write(clean(text))
        sys.stdout.flush()

    def add(self, role: str, **more) -> None:
        self.log.write(json.dumps({"role": role, "ts": now(), **more}) + "\n")
        self.log.flush()
        if role in ("user", "assistant"):
            self.said.append((role, more["text"]))

    def note(self, text: str) -> None:
        text = " ".join(clean(text).split())[:600]
        self.add("note", text=text)
        self.show(f"\n[{text}]\n")

    def flush(self) -> None:
        if self.text.strip():
            self.add("assistant", text=self.text.strip(), model=self.conf.get("model") or None)
        self.text = ""

    def tool(self, name: str, args, result, error: bool) -> None:
        self.flush()
        args = args if isinstance(args, dict) else {}
        line = next((str(args[k]).splitlines()[0][:200] for k in ("title", "command", "filePath", "path", "pattern", "question")
                     if str(args.get(k) or "").strip()), "")
        result = str(result or "")
        self.add("tool", name=name, summary=line, input=json.dumps(args, indent=2)[:RESULT_MAX],
                 result=result[:RESULT_MAX] + ("\n... (truncated)" if len(result) > RESULT_MAX else ""), error=error)
        self.show(f"\n> {name} {line}\n")

    def seed(self, message: str, room: int = SEED_MAX) -> str:
        """The message, after what was said before, newest first until it is too much."""
        parts, size = [], 0
        for role, text in reversed(self.said):
            part = f"{'Owner or Sidus' if role == 'user' else 'You'}: {text}"
            size += len(part.encode())
            if size > min(SEED_MAX, room):
                parts.append("(Earlier messages are left out.)")
                break
            parts.append(part)
        if not parts:
            return message
        return "## The conversation so far\n\n" + "\n\n".join(reversed(parts)) + f"\n\n## The new message, which you answer now\n\n{message}"

    # ---------- the CLI ----------
    def gemini(self, raw: str) -> None:
        e = json.loads(raw)
        body = e.get(e["event"]) or {}
        if e["event"] == "step_update":
            if body.get("text_delta"):
                self.text += body["text_delta"]
                self.show(body["text_delta"])
            if body.get("state") == "DONE":
                self.count(self.new_tokens(body.get("usage")))
                if body.get("step_type") == "tool":
                    info = body.get("tool_info") or {}
                    err = info.get("error")
                    self.tool(body.get("tool_name") or info.get("name") or "tool", info.get("parameters"),
                              (err.get("message") if isinstance(err, dict) else err) or info.get("output") or info.get("result"), bool(err))
        elif e["event"] == "result":
            self.count(self.new_tokens(body.get("usage")) - self.counted)
            if body.get("status") != "SUCCESS":
                self.why = str(body.get("error") or f"status {body.get('status')}")
            elif not self.text.strip() and body.get("response") and not self.replied:
                self.text = str(body["response"])
                self.show(self.text)

    @staticmethod
    def new_tokens(usage) -> int:
        spec = importlib.util.spec_from_file_location("gemini_run", Path(__file__).with_name("gemini_run.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m.new_tokens(usage)

    @property
    def replied(self) -> bool:
        return bool(self.said) and self.said[-1][0] == "assistant"

    def count(self, tokens: int, cost=None) -> None:
        if tokens > 0 or cost:
            self.counted += tokens
            self.add("usage", tokens=max(0, tokens), cost_usd=cost if isinstance(cost, (int, float)) else None)

    # ---------- one message ----------
    def command(self, message: str) -> list[str]:
        c = self.conf
        room = ARG_MAX - len(self.system.encode()) - len(message.encode()) - 500
        if room < 0:
            raise ValueError("The message is too long for one run. Put the text in a file and give its path.")
        return [*c["argv"], "-p", f"{self.system}\n\n---\n\n{self.seed(message, room)}", "--output-format", "stream-json"]


class Screen:
    """The terminal, the queue of messages, and the CLI that runs."""

    def __init__(self, chat: Chat):
        self.chat, self.keys, self.queue, self.stopped = chat, Keys(), deque(), False
        self.open = True

    def read(self, wait: float, *files) -> list:
        """Handle keys for up to `wait` seconds or until one of `files` has something. Returns those that do."""
        try:
            ready = select.select([*([0] if self.open else []), *files], [], [], 0.06 if self.keys.buf else wait)[0]
        except InterruptedError:
            return []
        data = b""
        if 0 in ready:
            ready.remove(0)
            try:
                data = os.read(0, 65536)
            except OSError:
                pass
            if not data:
                self.open = False
        for what, text in self.keys.feed(data, final=not data):
            if what == "send":
                self.queue.append(text)
            else:
                self.stopped = True
        return ready

    def turn(self, message: str) -> None:
        chat = self.chat
        chat.show(f"\n› {message}\n\n")
        try:
            args = chat.command(message)
        except ValueError as e:
            chat.add("user", text=message)
            chat.note(str(e))
            return
        chat.add("user", text=message)
        code, last = self.run(args)
        if self.stopped:
            chat.note("Interrupted")
        elif code or chat.why:
            chat.note(f"{chat.conf['label']} stopped: {chat.why or last or f'exit code {code}'}")
        elif not chat.replied:
            chat.note(f"{chat.conf['label']} ended without a reply.")

    def run(self, args: list[str]) -> tuple[int, str]:
        chat = self.chat
        chat.text, chat.why, chat.counted, self.stopped, last = "", "", 0, False, ""
        try:
            p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 cwd=chat.conf["cwd"], start_new_session=True)
        except OSError as e:
            return 127, str(e)
        self.child = p
        rest = {p.stdout: b"", p.stderr: b""}
        heard, asked = time.monotonic(), 0.0
        while rest:
            for f in self.read(1, *rest):
                data = os.read(f.fileno(), 65536)
                heard = time.monotonic()
                *lines, rest[f] = (rest[f] + data).split(b"\n")
                if not data:
                    lines = [rest.pop(f)]
                for raw in (x.decode("utf-8", "replace") for x in lines if x.strip()):
                    if f is p.stdout:
                        try:
                            chat.gemini(raw)
                            continue
                        except (ValueError, KeyError, TypeError, AttributeError):
                            pass   # not an event: show it as it is
                    last = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip() or last
                    chat.show(clean(last) + "\n")
            t = time.monotonic()
            if not self.stopped and t - heard > SILENT:
                chat.why = f"it said nothing for {SILENT // 60} minutes"
                asked = asked or t
                self.end(signal.SIGTERM)
            if self.stopped and not asked:
                asked = t
                self.end(signal.SIGTERM)
            if asked and t - asked > KILL_AFTER:
                self.end(signal.SIGKILL)
                break
        code = p.wait()
        self.end(signal.SIGKILL)   # what it left running
        self.child = None
        chat.flush()
        return code, last

    child = None

    def loop(self) -> int:
        chat = self.chat
        chat.status("busy" if self.queue else "idle")
        while self.open or self.queue:
            if not self.queue:
                self.read(5)
                self.stopped = False
                continue
            chat.status("busy")
            self.turn(self.queue.popleft())
            if not self.queue:
                chat.status("idle")
        return 0

    def end(self, how: int) -> None:
        if self.child:
            try:
                os.killpg(self.child.pid, how)
            except (ProcessLookupError, PermissionError):
                pass


def main(folder: str, kind: type = Screen) -> int:
    chat = Chat(Path(folder))
    screen = kind(chat)

    def leave(*_):
        screen.end(signal.SIGKILL)
        os._exit(0)

    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, leave)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    before = termios.tcgetattr(0) if os.isatty(0) else None
    if before:
        tty.setcbreak(0, termios.TCSANOW)   # the default drops what was typed already
        raw = termios.tcgetattr(0)
        raw[3] &= ~termios.ISIG
        raw[0] &= ~termios.ICRNL
        termios.tcsetattr(0, termios.TCSANOW, raw)
    sys.stdout.write("\x1b[?2004h")   # tmux only marks a paste for a program that asks for it
    chat.show(f"{chat.conf['title']}\nType a message and press Enter. Escape interrupts.\n")
    first = Path(folder) / "conf/first.txt"
    try:
        given = first.read_text(encoding="utf-8")
    except FileNotFoundError:
        given = ""
    if given and chat.conf.get("first") and chat.conf["first"] != last_first(chat):
        chat.add("first", id=chat.conf["first"])   # once, also when the tab's command runs again
        screen.queue.append(given)
    try:
        return screen.loop()
    finally:
        if before:
            termios.tcsetattr(0, termios.TCSANOW, before)


def last_first(chat: Chat) -> str:
    out = ""
    for raw in (chat.folder / "history.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            x = json.loads(raw)
            out = x["id"] if x["role"] == "first" else out
        except (ValueError, KeyError, TypeError):
            continue
    return out


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
