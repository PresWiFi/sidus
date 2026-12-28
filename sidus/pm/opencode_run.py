"""The project manager's chat on OpenCode, as one live session: python opencode_run.py FOLDER

It runs in the tab like turn_run.py, but keeps one `opencode serve` running for the whole chat and talks to it over
HTTP on 127.0.0.1, behind a password that only the two know. A message goes in right away, also in the middle of a reply:
OpenCode reads it before its next step. Questions and permission requests go to Sidus through ask_hook.py, the way
Claude Code's do, and can be answered here too. Standard library only; it also runs in the sandbox."""
from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import mimetypes
import os
import queue
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

_spec = importlib.util.spec_from_file_location("turn_run", Path(__file__).with_name("turn_run.py"))
turn_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(turn_run)

HOOK = Path(__file__).resolve().parents[1] / "ask_hook.py"
START_WAIT = 60       # seconds the server gets to come up
SETTLE = 0.3          # an "idle" only counts when nothing follows it for this long
QUIET = 60            # the server sends a heartbeat every 10 seconds; without any for this long it hangs
RETRIES = 5           # OpenCode retries a limit or a dead model server forever
STOPPING = 10         # seconds a message waits for an interrupted reply to end, or the rest of that reply would mix with the new one
RESTARTS = 3          # in 10 minutes, before giving up
FILE_MAX = 20_000_000
MENTION = re.compile(r'(?:^|\s)@(?:"([^"]+)"|(\S+))')
TOOLS = {"bash": "Bash", "edit": "Edit", "webfetch": "WebFetch", "websearch": "WebSearch", "read": "Read"}   # as the chat page calls them
YES_NO = ["Allow once", "Always allow this, until the chat restarts", "No"]


class Failed(Exception):
    def __init__(self, code: int, text: str):
        super().__init__(text)
        self.code = code


class Server:
    """One `opencode serve`. What it says arrives in `events`, and `wake` becomes readable."""

    def __init__(self, conf: dict, wake: int):
        self.events: queue.SimpleQueue = queue.SimpleQueue()
        self.wake, self.port, self.last = wake, 0, ""
        password = secrets.token_hex(16)
        self.auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        self.proc = subprocess.Popen([*conf["argv"], "serve", "--hostname", "127.0.0.1", "--port", "0"], cwd=conf["cwd"],
                                     env={**os.environ, "OPENCODE_SERVER_PASSWORD": password}, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self._output, daemon=True).start()

    def put(self, event) -> None:
        self.events.put(event)
        os.write(self.wake, b".")

    def _output(self) -> None:
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if m := re.search(r"listening on http://127\.0\.0\.1:(\d+)", line):
                self.port = int(m[1])
                threading.Thread(target=self._listen, daemon=True).start()
            self.last = re.sub(r"\x1b\[[0-9;]*m", "", line) or self.last
        self.put(None)

    def _listen(self) -> None:
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=QUIET)
            c.request("GET", "/event", headers={"Authorization": self.auth})
            for raw in c.getresponse():
                if raw.startswith(b"data:"):
                    try:
                        self.put(json.loads(raw[5:]))
                    except ValueError:
                        continue
        except (OSError, http.client.HTTPException):
            pass
        self.put(None)   # it hangs, or ended

    def call(self, method: str, path: str, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            c.request(method, path, None if body is None else json.dumps(body),
                      {"Authorization": self.auth, "Content-Type": "application/json"})
            r = c.getresponse()
            data = r.read()
        except (OSError, http.client.HTTPException) as e:
            raise Failed(0, f"OpenCode doesn't answer: {e}")
        finally:
            c.close()
        try:
            out = json.loads(data) if data else None
        except ValueError:
            out = None
        if r.status >= 400:
            why = (out.get("data") or {}).get("message") if isinstance(out, dict) else None
            raise Failed(r.status, str(why or f"OpenCode answered with HTTP {r.status}"))
        return out


class Ask:
    """An open question or permission request."""

    def __init__(self, kind: str, request: dict, folder: str, conversation: str, cwd: str):
        self.kind, self.id, self.request, self.got = kind, request["id"], request, []
        if kind == "question":
            self.questions = request["questions"]
            data = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": {"questions": [
                {"question": q["question"], "header": q.get("header") or "", "options": q.get("options") or [],
                 "multiSelect": bool(q.get("multiple"))} for q in self.questions]}}
        else:
            what, about = request["permission"], request.get("metadata") or {}
            self.about = {k: v for k, v in (("command", about.get("command")), ("file_path", about.get("filepath")),
                                            ("content", about.get("diff")), ("url", about.get("url"))) if v}
            self.about = self.about or {"for": request.get("patterns") or []}
            self.questions = [{"question": f"Allow {what}: {' '.join(str(v) for v in self.about.values())[:600]}",
                               "options": [{"label": x} for x in YES_NO]}]
            always = [{"toolName": TOOLS.get(what, what), "ruleContent": str(p)} for p in request.get("always") or []]
            data = {"hook_event_name": "PermissionRequest", "tool_name": TOOLS.get(what, what), "tool_input": self.about,
                    "permission_suggestions": [{"type": "addRules", "rules": always, "destination": "session"}] if always else []}
        # Claude Code's own status files, which the hook would look for, have nothing to do with this chat.
        self.hook = subprocess.Popen([sys.executable, "-I", str(HOOK), folder], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env={**os.environ, "CLAUDE_CONFIG_DIR": os.devnull})
        self.hook.stdin.write(json.dumps({**data, "session_id": conversation, "cwd": cwd}).encode())
        self.hook.stdin.close()

    def shown(self) -> str:
        q = self.questions[len(self.got)]
        options = "".join(f"\n  {i}. {o['label']}" for i, o in enumerate(q.get("options") or [], 1))
        return f"\n? {q['question']}{options}\n{'Type a number, or what to do instead' if self.kind == 'permission' else 'Type a number or your own words'}, then press Enter: "

    def typed(self, text: str) -> tuple[str, dict] | None:
        """An answer given in the terminal, with Enter. What to send OpenCode, once every question has one."""
        labels = [o["label"] for o in self.questions[len(self.got)].get("options") or []]
        n = int(text) if re.fullmatch(r"[1-9]", text) and int(text) <= len(labels) else 0
        if self.kind == "permission":
            reply = {1: "once", 2: "always"}.get(n, "reject")
            return f"/permission/{self.id}/reply", {"reply": reply, **({"message": text} if not n else {})}
        self.got.append([labels[n - 1] if n else text])
        return (f"/question/{self.id}/reply", {"answers": self.got}) if len(self.got) == len(self.questions) else None

    def answered(self) -> tuple[str, dict] | None:
        """The answer given in Sidus. None: it was left to the terminal."""
        try:
            out = json.loads(self.hook.stdout.read())["hookSpecificOutput"]
            if self.kind == "question":
                if out["permissionDecision"] != "allow":   # a message instead of the options
                    answers = [[str(out["permissionDecisionReason"])] for _ in self.questions]
                else:
                    answers = [[str(out["updatedInput"]["answers"][q["question"]])] for q in self.questions]
                return f"/question/{self.id}/reply", {"answers": answers}
            d = out["decision"]
            if d["behavior"] != "allow":
                return f"/permission/{self.id}/reply", {"reply": "reject", "message": str(d["message"])}
            return f"/permission/{self.id}/reply", {"reply": "always" if d.get("updatedPermissions") else "once"}
        except (ValueError, KeyError, TypeError):
            return None

    def close(self) -> None:
        self.hook.terminate()   # it removes its files
        self.hook.wait()
        self.hook.stdout.close()


class Live(turn_run.Screen):
    server: Server | None = None

    def __init__(self, chat):
        super().__init__(chat)
        self.woken, self.wake = os.pipe()
        self.asks: list[Ask] = []
        self.waiting_on: list = []     # the asks' hooks that still wait for Sidus
        self.busy = self.interrupted = False
        self.begun = False             # whether this server got as far as a reply
        self.stopped_at = 0.0          # when it was interrupted
        self.idle_at = 0.0             # when OpenCode said it was done
        self.heard = 0.0               # when it last did something
        self.restarts: list[float] = []
        self.mine, self.done, self.open_parts = set(), set(), {}   # ids of its messages; finished parts; texts still coming
        self.told = ""

    # ---------- the server ----------
    def begin(self) -> bool:
        """Start the server. False if it can't."""
        try:
            self.server = Server(self.chat.conf, self.wake)
        except OSError as e:
            self.chat.note(f"OpenCode can't start: {e}")
            return False
        self.child, self.begun = self.server.proc, False
        end = time.monotonic() + START_WAIT
        while time.monotonic() < end and self.server.proc.poll() is None:
            if not self.server.port:
                self.read(0.2)
                continue
            try:
                if self.chat.session:
                    # Its rules win from every config file, and may have changed since it was made. This also looks whether
                    # OpenCode still knows it.
                    self.server.call("PATCH", f"/session/{self.chat.session}", {"permission": self.chat.conf["rules"]})
                return True
            except Failed as e:
                if e.code == 404:   # its own log of the chat is gone, for example since the sandbox was turned on
                    self.chat.session = ""
                    return True
                self.read(0.2)
        self.chat.note(f"OpenCode didn't start: {self.server.last or 'it said nothing'}")
        return False

    def again(self) -> bool:
        """The server ended or hangs: start another, which goes on with the conversation."""
        self.end(signal.SIGKILL)
        self.server.proc.wait()
        self.drop(self.asks)
        t = time.monotonic()
        self.restarts = [x for x in self.restarts if t - x < 600] + [t]
        if len(self.restarts) > RESTARTS:
            self.chat.note(f"OpenCode keeps stopping: {self.server.last}")
            return False
        self.chat.flush()
        self.chat.note("OpenCode stopped and was started again." + (" Its reply was lost: send the message again." if self.busy else ""))
        self.busy, self.interrupted, self.idle_at = False, False, 0.0
        return self.begin()

    def unreachable(self) -> str | None:
        """OpenCode waits long for a model server that is off, so look first."""
        u = urlsplit(self.chat.conf.get("server") or "")
        if not u.hostname:
            return None
        try:
            socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout=5).close()
        except OSError as e:
            return f"Can't reach the model server at {self.chat.conf['server']}: {e.strerror or e}. Start it and send the message again."
        return None

    # ---------- to OpenCode ----------
    def files(self, text: str) -> list[dict]:
        """The files attached in Sidus, which the message mentions as @path. Other paths are left to the model: a worker's
        report could name any file, and this reads it without asking."""
        out, root = [], os.path.join(os.path.realpath(self.chat.conf["uploads"]), "")
        for m in MENTION.finditer(text):
            path = os.path.realpath(os.path.join(self.chat.conf["cwd"], m[1] or m[2]))
            if path.startswith(root) and os.path.isfile(path) and os.path.getsize(path) <= FILE_MAX:
                kind = mimetypes.guess_type(path)[0] or ""
                kind = kind if kind == "application/pdf" or kind.startswith("image/") and "svg" not in kind else "text/plain"
                if kind == "text/plain":
                    with open(path, "rb") as f:
                        if b"\0" in f.read(8000):
                            continue   # an archive or the like: the message has its path
                out.append({"type": "file", "mime": kind, "filename": os.path.basename(path), "url": Path(path).as_uri()})
        return out

    def turn(self, message: str) -> None:
        if self.interrupted:   # OpenCode didn't say in time that it stopped
            self.chat.flush()
            self.outcome()
        chat, seen = self.chat, len(self.chat.said)
        chat.show(f"\n› {message}\n\n")
        why = self.unreachable()
        for _ in range(0 if why else 2):
            try:
                text = message
                if not chat.session:
                    earlier, chat.said = chat.said, chat.said[:seen]
                    text, chat.said = chat.seed(message), earlier
                    chat.session = self.server.call("POST", "/session", {"title": "Sidus project manager",
                                                                              "permission": chat.conf["rules"]})["id"]
                    chat.add("session", id=chat.session)
                body = {"parts": [{"type": "text", "text": text}, *self.files(message)]}
                if "/" in chat.conf.get("use", ""):
                    provider, model = chat.conf["use"].split("/", 1)
                    body["model"] = {"providerID": provider, "modelID": model}
                self.server.call("POST", f"/session/{chat.session}/prompt_async", body)
                why = None
                break
            except Failed as e:
                why = str(e)
                if e.code != 404:
                    break
                chat.session = ""
        chat.flush()
        chat.add("user", text=message)
        if why:
            chat.note(why)
            return
        self.busy, self.idle_at, self.heard, chat.why, self.told = True, 0.0, time.monotonic(), "", ""

    def stop(self) -> None:
        if self.busy:
            self.interrupted, self.stopped_at = True, time.monotonic()
            try:
                self.server.call("POST", f"/session/{self.chat.session}/abort")
            except Failed as e:
                self.chat.note(str(e))

    def reply(self, ask: Ask, answer: tuple[str, dict] | None) -> None:
        if answer is None:
            self.chat.show(ask.shown())
            return
        self.drop([ask])
        try:
            self.server.call("POST", *answer)
        except Failed as e:
            self.chat.note(f"The answer didn't arrive: {e}")

    def drop(self, asks: list[Ask]) -> None:
        for a in list(asks):
            self.asks.remove(a)
            if a in self.waiting_on:
                self.waiting_on.remove(a)
            a.close()

    # ---------- from OpenCode ----------
    def event(self, e: dict) -> None:
        kind, p, chat = e["type"], e.get("properties") or {}, self.chat
        if kind in ("question.asked", "permission.asked"):   # also from its subagents
            a = Ask(kind.split(".")[0], p, chat.conf["asks"], chat.folder.name, chat.conf["cwd"])
            self.asks.append(a)
            self.waiting_on.append(a)
            chat.show(a.shown())
        elif kind in ("question.replied", "question.rejected", "permission.replied"):
            self.drop([a for a in self.asks if a.id == p.get("requestID")])
        part = p.get("part") or {}
        if kind == "message.part.updated" and part.get("type") == "step-finish" and part["id"] not in self.done:
            self.done.add(part["id"])
            t = part.get("tokens") or {}
            chat.count(sum(int(t.get(k) or 0) for k in ("input", "output", "reasoning")) + int((t.get("cache") or {}).get("write") or 0),
                       part.get("cost"))
        if kind != "server.heartbeat":
            self.heard = time.monotonic()
        if p.get("sessionID") != chat.session:
            return
        if kind == "message.updated":
            info = p["info"]
            if info["role"] == "assistant" and not info.get("summary"):   # not its summary of a long chat
                self.mine.add(info["id"])
        elif kind == "message.part.updated" and part.get("messageID") in self.mine and part["id"] not in self.done:
            self.begun = True
            self.part(part)
        elif kind == "message.part.delta" and p.get("field") == "text" and p.get("partID") in self.open_parts:
            self.open_parts[p["partID"]] += p["delta"]
            chat.show(p["delta"])
        elif kind == "session.status":
            s = p["status"]
            self.idle_at = time.monotonic() if s["type"] == "idle" else 0.0
            self.busy = self.busy or s["type"] != "idle"
            if s["type"] == "retry":
                if s["message"] != self.told:
                    self.told = s["message"]
                    chat.note(f"{chat.conf['label']}: {s['message']}. Trying again.")
                if s["attempt"] >= RETRIES and not chat.why:
                    chat.why = s["message"]
                    self.stop()
        elif kind == "session.error":
            x = p.get("error") or {}
            if x.get("name") != "MessageAbortedError":
                chat.why = str((x.get("data") or {}).get("message") or x.get("name") or "it failed").split("\n")[0]   # no stack trace
        elif kind == "session.compacted":
            chat.note("The chat got too long for the model, so OpenCode summarized the earlier part")

    def part(self, part: dict) -> None:
        chat = self.chat
        if part["type"] == "text" and not part.get("synthetic"):
            if not (part.get("time") or {}).get("end"):
                self.open_parts.setdefault(part["id"], "")
                return
            shown = self.open_parts.pop(part["id"], "")
            chat.show((part["text"][len(shown):] if part["text"].startswith(shown) else "") + "\n")
            chat.text = part["text"]
            chat.flush()
        elif part["type"] == "tool" and part["state"]["status"] in ("completed", "error"):
            s = part["state"]
            if part["tool"] == "question":   # shown like Claude Code's: the questions with their answers
                answers = (s.get("metadata") or {}).get("answers") or []
                qs = (s.get("input") or {}).get("questions") or []
                chat.add("tool", name="AskUserQuestion", summary="", input="", result="", error=False,
                         answers=[{"q": q["question"], "a": ", ".join(a)} for q, a in zip(qs, answers)])
            else:
                chat.tool(part["tool"], s.get("input"), s.get("error") or s.get("output"), s["status"] == "error")
        else:
            return
        self.done.add(part["id"])

    def outcome(self) -> None:
        """Say how the reply ended, unless it is there."""
        chat = self.chat
        if chat.why:
            chat.note(f"{chat.conf['label']} stopped: {chat.why}")
        elif self.interrupted:
            chat.note("Interrupted")
        elif not chat.replied:
            chat.note(f"{chat.conf['label']} ended without a reply.")
        chat.why, self.interrupted = "", False

    def finish(self) -> bool:
        """OpenCode said it is done. A message could have come in just then, so ask it. False if it can't go on."""
        chat, self.idle_at = self.chat, 0.0
        try:
            if (self.server.call("GET", "/session/status").get(chat.session) or {"type": "idle"})["type"] != "idle":
                return True
        except Failed:
            return True   # it is started again
        self.drop(self.asks)
        self.open_parts.clear()
        broken = self.interrupted and not self.begun
        self.outcome()
        self.busy = False
        if broken:   # interrupted while it still got ready for its first reply, OpenCode aborts every later one too (1.19.6)
            self.end(signal.SIGKILL)
            self.server.proc.wait()
            return self.begin()
        return True

    # ---------- all of it ----------
    def say(self) -> None:
        said = "waiting" if self.asks else "busy" if self.busy or self.queue else "idle"
        if said != self.said:
            self.said = said
            self.chat.status(said)

    said = ""

    def loop(self) -> int:
        if not self.begin():
            return 1
        while self.open or self.queue or self.busy:
            while self.queue and not (self.interrupted and time.monotonic() - self.stopped_at < STOPPING):
                text = self.queue.popleft()
                if self.asks:
                    self.reply(self.asks[0], self.asks[0].typed(text))
                else:
                    self.turn(text)
            self.say()
            for f in self.read(SETTLE if self.idle_at else 5, self.woken, *(a.hook.stdout for a in self.waiting_on)):
                if f == self.woken:
                    os.read(self.woken, 65536)
                    continue
                a = next(a for a in self.waiting_on if a.hook.stdout is f)
                self.waiting_on.remove(a)
                self.reply(a, a.answered())
            if self.stopped:
                self.stopped = False
                self.stop()
            gone = False
            while not self.server.events.empty():
                e = self.server.events.get()
                if e is None:
                    gone = True
                    break
                try:
                    self.event(e)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue   # not as this version of OpenCode sends it
            if gone and not self.again():
                return 1
            t = time.monotonic()
            if self.busy and not self.asks and not self.interrupted and t - self.heard > turn_run.SILENT:
                self.chat.why = f"it said nothing for {turn_run.SILENT // 60} minutes"
                self.stop()
            if self.idle_at and t - self.idle_at >= SETTLE:
                if not self.finish():
                    return 1
        self.end(signal.SIGKILL)
        return 0


if __name__ == "__main__":
    sys.exit(turn_run.main(sys.argv[1], Live))
