"""Index of Claude Code sessions, built from the logs in ~/.claude/projects/<project>/<session>.jsonl.

Logs are append-only, so each file is read once and then only its new bytes are parsed.
Subagent logs in nested folders count toward their parent session's tokens.
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import safe_open
from .config import settings
from .usage import parse_time

SEARCH_TEXT_LIMIT = 20_000
PASTED_RE = re.compile(r'\n*</?pasted_content id="[^"]*">\n?')
COMMAND_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)


# The logs can be written from a sandbox, so anything can be in them, under any name.
LOG_MAX = 256 << 20    # of one file, this much is read
LINE_MAX = 32 << 20    # a longer line is skipped
WALK_DEPTH = 8         # folders below ~/.claude/projects


def _logs(root: Path):
    """The *.jsonl names below `root`. Links to folders aren't followed, and the depth is bounded."""
    top = str(root).rstrip("/").count("/")
    for at, dirs, files in os.walk(root):
        if at.count("/") - top >= WALK_DEPTH:
            dirs.clear()
        yield from (Path(at, n) for n in files if n.endswith(".jsonl"))


def _lines(fh, f: "_File"):
    """The complete lines added since the last read, one at a time."""
    end = min(os.fstat(fh.fileno()).st_size, LOG_MAX)
    fh.seek(f.offset)
    while f.offset < end:
        part = fh.readline(min(end - f.offset, LINE_MAX))
        if not part:
            break
        f.offset += len(part)
        whole = part.endswith(b"\n")
        if not f.skip:
            f.partial += part
            if len(f.partial) > LINE_MAX:
                f.partial, f.skip = b"", True
        if whole:
            line, f.partial, f.skip = f.partial[:-1], b"", False
            if line.strip():
                yield line


def _load(raw: bytes) -> dict | None:
    """The entry on a line, with text that can be sent on; None if it isn't one."""
    try:
        o = json.loads(raw.decode("utf-8", "replace"))
        if rb"\ud" in raw.lower():   # half a surrogate pair can't be encoded
            o = json.loads(json.dumps(o, ensure_ascii=False).encode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    return o if isinstance(o, dict) else None


def _str(value) -> str | None:
    return value if isinstance(value, str) else None


def _count(value) -> int:
    return value if type(value) is int and 0 <= value < 10**12 else 0


def _time(value) -> float | None:
    try:
        ts = parse_time(value).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return ts if 0 < ts < 4e9 else None


def short_model(model: str) -> str:
    return re.sub(r"-\d{8}$", "", model).replace("claude-", "")


def _user_text(content) -> str | None:
    """Text the person typed, or None for tool results and injected context."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if not parts or any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = "\n".join(parts)
    else:
        return None
    text = text.strip()
    if not text:
        return None
    if text.startswith("<command-name>"):
        m = COMMAND_RE.search(text)
        return m.group(1).strip() if m else None
    if text.startswith("<") and not text.startswith("<pasted"):
        return None  # system reminders, local command output, task notifications
    return PASTED_RE.sub("\n", text).strip() or None   # Claude Code's marks around pasted text


@dataclass
class Session:
    id: str
    path: Path
    project_dir: str
    cwd: str | None = None
    git_branch: str | None = None
    ai_title: str | None = None
    custom_title: str | None = None
    first_prompt: str | None = None
    last_prompt: str | None = None
    started: float | None = None
    updated: float | None = None
    prompts: int = 0
    replies: int = 0
    cost: float | None = None
    version: str | None = None
    models: dict = field(default_factory=lambda: defaultdict(int))
    tokens: dict = field(default_factory=lambda: {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0})
    search: list = field(default_factory=list)
    search_len: int = 0
    agent: str = "claude"

    @property
    def title(self) -> str:
        t = self.custom_title or self.ai_title or self.first_prompt or "Untitled session"
        return t if len(t) <= 120 else t[:117] + "..."

    def summary(self) -> dict:
        return {
            "id": self.id, "title": self.title, "full_title": self.custom_title or self.ai_title, "named": bool(self.custom_title or self.ai_title), "ai_title": self.ai_title, "first_prompt": (self.first_prompt or "")[:300],
            "last_prompt": (self.last_prompt or "")[:300], "cwd": self.cwd, "project": Path(self.cwd).name if self.cwd else self.project_dir,
            "git_branch": self.git_branch, "started": self.started, "updated": self.updated,
            "prompts": self.prompts, "replies": self.replies, "cost": self.cost, "version": self.version,
            "models": sorted(self.models, key=lambda m: -self.models[m]), "tokens": self.tokens, "agent": self.agent,
        }


@dataclass
class _File:
    offset: int = 0
    mtime: float = 0
    size: int = 0
    partial: bytes = b""
    skip: bool = False    # in the middle of a line that is too long


class Index:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.files: dict[Path, _File] = {}
        # (message id, request id) -> (ts, model, in, out, cache_write, cache_read, project, session)
        self.token_records: dict[tuple, tuple] = {}
        self._lock = threading.Lock()
        self._last_scan = 0.0

    @property
    def root(self) -> Path:
        return settings.claude_dir / "projects"

    def refresh(self, max_age: float = 3.0) -> None:
        if time.time() - self._last_scan < max_age:
            return
        with self._lock:
            if time.time() - self._last_scan < max_age:
                return
            self._scan()
            self._last_scan = time.time()

    def _scan(self) -> None:
        if not self.root.exists():
            return
        seen = set()
        for path in _logs(self.root):
            rel = path.relative_to(self.root).parts
            if len(rel) < 2 or not safe_open.utf8(str(path)):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            f = self.files.get(path)
            if f and (st.st_mtime, st.st_size) == (f.mtime, f.size):
                seen.add(path)
                continue
            try:   # before there is a session: a pipe or a link must not take a real log's place
                fh = safe_open.open_under(self.root, path)
            except OSError:
                continue
            seen.add(path)
            session_id = path.stem if len(rel) == 2 else rel[1]
            sess = self.sessions.get(session_id)
            if sess is None:
                if len(rel) != 2:
                    fh.close()
                    continue  # subagent log whose parent we have not seen yet; picked up next scan
                sess = self.sessions[session_id] = Session(session_id, path, rel[0])
            if f is None and len(rel) == 2 and sess.path != path and not sess.path.exists():
                f = self.files.pop(sess.path, None)   # moved: carry on where the old one was read to
                if f:
                    self.files[path], sess.path, sess.project_dir = f, path, rel[0]
            if f is None or st.st_size < f.offset:
                if f is not None and len(rel) == 2:  # file was rewritten; start this session over
                    sess = self.sessions[session_id] = Session(session_id, path, rel[0])
                f = self.files[path] = _File()
            with fh:
                self._read(fh, f, sess, is_main=len(rel) == 2)
            f.mtime, f.size = st.st_mtime, st.st_size
        for gone in set(self.files) - seen:
            # Moved while the folders were being listed: keep it, the next scan finds it at its new place.
            if gone.parent.parent == self.root and any(self.root.glob(f"*/{glob.escape(gone.name)}")):
                continue
            del self.files[gone]
            if gone.stem in self.sessions and self.sessions[gone.stem].path == gone:
                del self.sessions[gone.stem]

    def _read(self, fh, f: _File, sess: Session, is_main: bool) -> None:
        try:
            for raw in _lines(fh, f):
                if (obj := _load(raw)) is not None:
                    try:
                        self._apply(sess, obj, is_main)
                    except Exception:  # noqa: BLE001 - an entry of an unexpected shape
                        continue
        except OSError:
            return

    def _apply(self, s: Session, o: dict, is_main: bool) -> None:
        t = o.get("type")
        ts = _time(o.get("timestamp"))
        if ts:
            s.updated = max(s.updated or ts, ts)
            if is_main:
                s.started = min(s.started or ts, ts)
        if is_main:
            s.cwd = _str(o.get("cwd")) or s.cwd
            s.git_branch = _str(o.get("gitBranch")) or s.git_branch
            s.version = _str(o.get("version")) or s.version
        if t == "ai-title" and _str(o.get("aiTitle")):
            s.ai_title = o["aiTitle"]
        elif t == "custom-title" and _str(o.get("customTitle")):
            s.custom_title = o["customTitle"]
        elif t == "summary" and _str(o.get("summary")) and not s.ai_title:
            s.ai_title = o["summary"]
        elif t == "cost-state" and is_main and o.get("totalCostUSD") is not None:
            cost = float(o["totalCostUSD"])
            s.cost = cost if math.isfinite(cost) else s.cost
        elif t == "user" and is_main and not o.get("isMeta") and not o.get("isSidechain"):
            text = _user_text((o.get("message") or {}).get("content"))
            if text:
                s.prompts += 1
                s.first_prompt = s.first_prompt or text
                s.last_prompt = text
                if s.search_len < SEARCH_TEXT_LIMIT:
                    s.search.append(text.lower()[:4000])
                    s.search_len += len(s.search[-1])
        elif t == "assistant":
            msg = o.get("message")
            if not isinstance(msg, dict):
                return
            if is_main and not o.get("isSidechain"):
                s.replies += 1
            usage, model = msg.get("usage"), _str(msg.get("model")) or "unknown"
            if isinstance(usage, dict) and not model.startswith("<") and ts:
                key = (str(msg.get("id")), str(o.get("requestId")))
                old = self.token_records.get(key)
                rec = (ts, model, _count(usage.get("input_tokens")), _count(usage.get("output_tokens")),
                       _count(usage.get("cache_creation_input_tokens")), _count(usage.get("cache_read_input_tokens")),
                       Path(o["cwd"]).name if _str(o.get("cwd")) else s.project_dir, s.id)
                # Streamed replies are logged several times; the last copy has the final counts.
                if old:
                    for k, i in (("input", 2), ("output", 3), ("cache_write", 4), ("cache_read", 5)):
                        s.tokens[k] -= old[i]
                    s.models[short_model(old[1])] -= old[2] + old[3]
                self.token_records[key] = rec
                for k, i in (("input", 2), ("output", 3), ("cache_write", 4), ("cache_read", 5)):
                    s.tokens[k] += rec[i]
                s.models[short_model(model)] += rec[2] + rec[3]

    # ---------- queries ----------

    def list(self) -> list[dict]:
        self.refresh()
        out = [s.summary() for s in self.sessions.values() if s.prompts or s.replies]
        out.sort(key=lambda s: -(s["updated"] or 0))
        return out

    def get(self, session_id: str) -> Session | None:
        self.refresh()
        return self.sessions.get(session_id)

    def search(self, query: str) -> set[str]:
        self.refresh()
        q = query.lower().strip()
        return {s.id for s in self.sessions.values()
                if q in s.title.lower() or (s.cwd and q in s.cwd.lower()) or any(q in t for t in s.search)}

    def stats(self, days: int = 14, extra: list[tuple] | None = None) -> dict:
        """Token activity. `extra` adds records in the same shape from other agents (Codex)."""
        self.refresh()
        today = date.today()
        first = today - timedelta(days=days - 1)
        per_day = {first + timedelta(days=i): {"io": 0, "cache": 0, "messages": 0} for i in range(days)}
        tot = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "messages": 0}
        sessions_today, models_today = set(), defaultdict(int)
        projects = defaultdict(lambda: [0, 0])
        hours = [0] * 24
        last = None
        for ts, model, inp, out, cw, cr, project, sid in [*self.token_records.values(), *(extra or [])]:
            day = datetime.fromtimestamp(ts).date()
            if day < first:
                continue
            d = per_day.get(day)
            if d is None:
                continue
            d["io"] += inp + out
            d["cache"] += cw + cr
            d["messages"] += 1
            projects[project][0] += inp + out
            projects[project][1] += 1
            last = max(last or ts, ts)
            if day == today:
                for k, v in (("input", inp), ("output", out), ("cache_write", cw), ("cache_read", cr)):
                    tot[k] += v
                tot["messages"] += 1
                sessions_today.add(sid)
                models_today[short_model(model)] += inp + out
                hours[datetime.fromtimestamp(ts).hour] += inp + out
        tot["sessions"] = len(sessions_today)
        return {
            "today": tot,
            "today_models": sorted(models_today.items(), key=lambda kv: -kv[1]),
            "today_hours": hours,
            "days": [{"date": d.isoformat(), **v} for d, v in sorted(per_day.items())],
            "projects": [{"name": k, "tokens": v[0], "messages": v[1]}
                         for k, v in sorted(projects.items(), key=lambda kv: -kv[1][0])[:10]],
            "last_activity": last,
        }


def _tool_summary(name: str, inp: dict) -> str:
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt", "skill"):
        if isinstance(inp.get(key), str):
            return inp[key].splitlines()[0][:200] if inp[key] else ""
    return ""


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") if b.get("type") == "text" else f"[{b.get('type')}]"
                         for b in content if isinstance(b, dict))
    return ""


def _queued_text(a: dict) -> str | None:
    """A message typed while Claude was working, which it reads mid-turn."""
    if a.get("type") != "queued_command" or a.get("commandMode") not in (None, "prompt"):
        return None
    if (a.get("origin") or {}).get("kind") not in (None, "human"):
        return None
    return _user_text(a.get("prompt"))


class _Transcript:
    """Display items of one log. Remembers how far it has read, so following a long chat only parses what's new."""

    def __init__(self) -> None:
        self.file = _File()
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.tools: dict[str, dict] = {}
        self.seen: set[tuple] = set()

    def read(self, path: Path) -> bool:
        """Parse what was appended. False if the file was rewritten and must be read again from the start."""
        f = self.file
        with safe_open.open_under(path.parent, path) as fh:   # a link may not lead elsewhere
            if os.fstat(fh.fileno()).st_size < f.offset:
                return False
            for raw in _lines(fh, f):
                if not any(t in raw for t in (b'"user"', b'"assistant"', b'queued_command', b'compact_boundary')):
                    continue
                o = _load(raw)
                if o is not None and not o.get("isSidechain"):
                    try:
                        self.apply(o)
                    except Exception:  # noqa: BLE001 - an entry of an unexpected shape
                        continue
        return True

    def apply(self, o: dict) -> None:
        kind, ts = o.get("type"), _str(o.get("timestamp"))
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        if kind == "user":
            self._user(o, msg.get("content"), ts)
        elif kind == "assistant":
            self._assistant(msg, ts)
        elif kind == "attachment":
            text = _queued_text(o.get("attachment") or {})
            if text:
                self.items.append({"role": "user", "text": text, "ts": ts})
        elif kind == "system" and o.get("subtype") == "compact_boundary":
            self.items.append({"role": "note", "text": "Earlier messages were summarized to make room", "ts": ts})

    def _user(self, o: dict, content, ts) -> None:
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in self.tools:
                    text = _result_text(b.get("content"))
                    tool = self.tools[b["tool_use_id"]]
                    tool["result"] = text[:4000] + ("\n... (truncated)" if len(text) > 4000 else "")
                    tool["error"] = bool(b.get("is_error"))
                    res = o.get("toolUseResult")
                    if tool["name"] == "AskUserQuestion" and isinstance(res, dict) and isinstance(res.get("answers"), dict):
                        tool["answers"] = [{"q": str(q), "a": str(v)} for q, v in res["answers"].items()]
        if o.get("isMeta") or o.get("isCompactSummary"):
            return
        text = _user_text(content)
        if text and text.startswith("[Request interrupted by user"):
            self.items.append({"role": "note", "text": "Stopped", "ts": ts})
        elif text:
            self.items.append({"role": "user", "text": text, "ts": ts})

    def _assistant(self, msg: dict, ts) -> None:
        for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip():
                key = (msg.get("id"), b["text"][:200])
                if key not in self.seen:
                    self.seen.add(key)
                    self.items.append({"role": "assistant", "text": b["text"], "ts": ts, "model": _str(msg.get("model"))})
            elif b.get("type") == "tool_use" and b.get("id") not in self.tools:
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                name = _str(b.get("name")) or ""
                tool = {"role": "tool", "name": name, "summary": _tool_summary(name, inp),
                        "input": json.dumps(inp, indent=2)[:4000], "result": None, "ts": ts}
                self.tools[b["id"]] = tool
                self.items.append(tool)


_open_transcripts: dict[Path, _Transcript] = {}   # most recently used last
_open_lock = threading.Lock()
KEEP_OPEN = 12


def transcript(sess: Session, limit: int = 400) -> list[dict]:
    """Conversation as a list of display items: user prompts, assistant text, tool calls with results, and notes
    (compaction, interruptions)."""
    with _open_lock:
        t = _open_transcripts[sess.path] = _open_transcripts.pop(sess.path, None) or _Transcript()
        while len(_open_transcripts) > KEEP_OPEN:
            del _open_transcripts[next(iter(_open_transcripts))]
    with t.lock:
        try:
            if not t.read(sess.path):
                t.file, t.items, t.tools, t.seen = _File(), [], {}, set()
                t.read(sess.path)
        except OSError:
            return []
        return [dict(i) for i in t.items[-limit:]]   # copies: callers add to them


def live_claude_processes() -> dict[int, dict]:
    """Running Claude Code processes visible from here, from ~/.claude/sessions/<pid>.json."""
    out = {}
    folder = settings.claude_dir / "sessions"
    try:
        entries = list(folder.glob("*.json"))
    except OSError:
        return out
    for p in entries:
        try:
            info = json.loads(p.read_text(encoding="utf-8"))
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not _pid_matches(pid, info.get("procStart")):
            continue
        out[pid] = info
    return out


def _pid_matches(pid: int, proc_start) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    if not proc_start:
        return True
    # Field 22 is the start time; skip past the "(comm)" field, which can contain spaces.
    fields = stat[stat.rfind(")") + 2:].split()
    return len(fields) > 19 and fields[19] == str(proc_start)


index = Index()
