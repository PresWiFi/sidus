"""Runs `agy` for one task, inside the worker's sandbox: python gemini_run.py AGY [ARGS]

It passes on the prompt, which is too long for a tmux command, shows agy's event stream as readable text in the tab and
writes the tokens used to a file that Sidus reads. Standard library only, and nothing from Sidus: it runs on its own."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

PROMPT, USAGE = "sidus-prompt.md", "sidus-usage.jsonl"   # in ~/.gemini
STOPPED = "agy stopped: "                                # the adapter looks for this in the tab


def clean(text) -> str:
    """Without control characters, which could change the terminal."""
    return "".join(c for c in str(text) if c in "\n\t" or c.isprintable())


def new_tokens(usage) -> int:
    """input_tokens leaves out what was read from cache, and output_tokens includes thinking."""
    usage = usage if isinstance(usage, dict) else {}
    return sum(v for k in ("input_tokens", "output_tokens") if isinstance(v := usage.get(k), int))


class Stream:
    def __init__(self, usage_file, out=sys.stdout):
        self.usage_file, self.out = usage_file, out
        self.counted, self.result = 0, None

    def say(self, text: str) -> None:
        self.out.write(clean(text))
        self.out.flush()

    def count(self, tokens: int) -> None:
        if tokens > 0:
            self.counted += tokens
            self.usage_file.write(json.dumps({"tokens": tokens}) + "\n")
            self.usage_file.flush()

    def line(self, raw: str) -> None:
        try:
            event = json.loads(raw)
            kind = event["event"]
            body = event.get(kind) or {}
            if kind == "step_update":
                self.step(body)
            elif kind == "result":
                self.result = body
                self.count(new_tokens(body.get("usage")) - self.counted)   # its total covers every step
        except (ValueError, KeyError, TypeError, AttributeError):
            self.say(raw)   # not an event: show it as it is

    def step(self, s: dict) -> None:
        if s.get("text_delta"):
            self.say(s["text_delta"])
        if s.get("state") != "DONE":
            return
        self.count(new_tokens(s.get("usage")))
        if s.get("step_type") == "tool":
            info = s.get("tool_info") or {}
            self.say(f"\n> {s.get('tool_name') or info.get('name')} {json.dumps(info.get('parameters') or {})[:300]}\n")
            if error := info.get("error"):
                self.say(f"  failed: {str(error.get('message') if isinstance(error, dict) else error)[:300]}\n")


def main(argv: list[str]) -> int:
    folder = Path.home() / ".gemini"
    prompt = (folder / PROMPT).read_text(encoding="utf-8")
    # A session of its own: without a terminal agy fails when it isn't signed in, instead of asking.
    agy = subprocess.Popen([*argv, "-p", prompt, "--output-format", "stream-json"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                           start_new_session=True)

    def stop(*_):
        try:
            os.killpg(agy.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, stop)
    last = [""]

    def errors() -> None:
        for raw in agy.stderr:
            last[0] = raw.strip() or last[0]
            sys.stdout.write(clean(raw))
            sys.stdout.flush()

    reader = threading.Thread(target=errors, daemon=True)
    reader.start()
    with open(folder / USAGE, "a", encoding="utf-8") as f:
        stream = Stream(f)
        for raw in agy.stdout:
            stream.line(raw)
    code = agy.wait()
    reader.join(2)
    result = stream.result or {}
    if code == 0 and result.get("status") == "SUCCESS":
        return 0
    if code < 0:
        print(f"\nagy killed by signal {-code}", flush=True)
        return 128 - code
    why = result.get("error") or last[0] or (f"status {result['status']}" if result.get("status") else f"exit code {code}")
    print(f"\n{STOPPED}{' '.join(clean(why).split())[:300]}", flush=True)
    return code if code > 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
