"""Every tool call of a Claude Code worker, copied out of its transcript into Sidus's database while it runs.

The worker can write its own transcript, so Sidus reads it often and only ever adds: a stored call is never changed
or removed, and only a missing result is filled in. The database is outside the sandbox. What this can't catch is in
docs/how-it-works.md (Tool-call log)."""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import threading
import time
import uuid
import weakref
from datetime import datetime
from pathlib import Path

from ..config import settings
from ..notify.telegram import scrub
from . import connections

CHUNK = 8 << 20       # read from one file in one pass
LINE_MAX = 32 << 20   # a longer line is dropped, with a note
BEHIND = 64 << 20     # this much still unread after a pass gets a warning
WALK_MAX = 2000       # entries looked at in one subagents folder
WALK_DEPTH = 4        # folders below it
SUMMARY = 200
FIELDS = ("command", "file_path", "notebook_path", "pattern", "path", "url", "query")

KEEP = 24 * 3600      # a finished task's transcript is still read this long

# Per database: {(task, path): [inode, offset, unfinished line, last problem]} and {(task, conversation): state} for
# the conversation as a whole. Lost on restart, which only means reading the files again; stored calls are skipped.
_files: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_lock = threading.Lock()


def watch(d, task: dict, conversation: str | None, home: str | None) -> None:
    """Follow a conversation's transcript for a task. Every one a task ever had stays followed, so pointing Sidus at
    another conversation doesn't stop it reading the first. `home` is the sandboxed worker's home folder."""
    if conversation and re.fullmatch(r"[\w-]+", conversation):
        d.x("INSERT OR IGNORE INTO call_sources (task, conversation, home) VALUES (?,?,?)",
            (task["id"], conversation, home or ""))


def record(d) -> None:
    """Copy what is new in every followed transcript."""
    with _lock:
        files = _files.setdefault(d, {})
        for s in d.q("SELECT s.* FROM call_sources s LEFT JOIN tasks t ON t.id=s.task "
                     "WHERE t.finished IS NULL OR t.finished > ?", (time.time() - KEEP,)):
            _follow(d, s["task"], s["conversation"], s["home"], files)
        # Forget a path that is gone, so a transcript moving back to it isn't taken for a replacement.
        for key in [k for k in files if os.sep in k[1] and not os.path.lexists(k[1])]:
            del files[key]


def _follow(d, task: int, conversation: str, home: str, files: dict) -> None:
    # Claude Code moves a transcript to another project folder when its working directory changes, and only the
    # task's first folder is shared with the sandbox: the others are in the worker's home. So look in all of them.
    roots = [(settings.claude_dir / "projects", settings.claude_dir / "projects")]
    if home:
        roots.append((Path(home) / ".claude" / "projects", Path(home)))   # the worker can replace all below its home
    seen = files.setdefault((task, conversation), [False, 0, b"", None])
    found = False
    for projects, root in roots:
        for path in projects.glob(f"*/{conversation}.jsonl"):
            found = True
            real = os.path.realpath(root)
            _read(d, task, path, real, files)
            _subagents(d, task, path, real, files)
    if found:
        seen[0], seen[3] = True, None
    elif seen[0]:
        _problem(d, task, seen, "was removed")


def _subagents(d, task: int, path: Path, root: str, files: dict) -> None:
    """Subagents write their own files, next to the conversation's. The worker can put a link anywhere in there, so
    nothing outside the conversation's own folder is listed or read, and the listing is bounded."""
    top = path.with_suffix("") / "subagents"
    if not os.path.lexists(top):
        return
    own = os.path.join(os.path.realpath(path.parent), path.stem, "subagents")
    if not own.startswith(root + os.sep) or os.path.realpath(top) != own:
        _once(d, task, "The subagents folder is a link or leads elsewhere, so it isn't read. Calls may be missing.")
        return
    todo, seen, cut = [(own, 0)], 0, False
    while todo and seen <= WALK_MAX:
        folder, depth = todo.pop()
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    seen += 1
                    if seen > WALK_MAX:
                        break
                    if e.is_dir(follow_symlinks=False):
                        if depth < WALK_DEPTH:
                            todo.append((e.path, depth + 1))
                        else:
                            cut = True
                    elif e.name.endswith(".jsonl"):
                        _read(d, task, Path(e.path), own, files)
        except OSError:
            continue
    if cut or seen > WALK_MAX:
        _once(d, task, "The subagents folder is too big or deep to read in full. Calls may be missing.")


def calls(d, task_id: int, limit: int = 5000) -> dict:
    total = d.q("SELECT COUNT(*) n FROM tool_calls WHERE task=?", (task_id,))[0]["n"]
    rows = d.q("SELECT ts, tool, summary, ok FROM tool_calls WHERE task=? ORDER BY id LIMIT ?", (task_id, limit))
    return {"calls": rows, "total": total}


def _read(d, task: int, path: Path, root: str, files: dict) -> None:
    """`root` is already resolved: resolving it again would follow a link put there since it was checked."""
    state = files.setdefault((task, str(path)), [None, 0, b"", None])
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)   # nonblock: a FIFO would hang
    except FileNotFoundError:
        return   # moved or removed; _follow() says so if it is nowhere else
    except OSError:
        _problem(d, task, state, "can't be read (replaced by a link?)")
        return
    try:
        st = os.fstat(fd)
        # A folder on the way may be a link to somewhere else.
        real = os.path.realpath(f"/proc/self/fd/{fd}" if os.path.isdir("/proc/self/fd") else path)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or not real.startswith(root + os.sep):
            _problem(d, task, state, "was replaced by something that isn't a log file")
            return
        if state[0] is not None and (st.st_ino != state[0] or st.st_size < state[1]):
            _problem(d, task, state, "was replaced or cut short")
            state[1:3] = 0, b""
        else:
            state[3] = None
        state[0] = st.st_ino
        if st.st_size == state[1]:
            return
        new, offset = _data(fd, state[1], st.st_size)
    except OSError:
        return
    finally:
        os.close(fd)
    *lines, rest = (state[2] + new).split(b"\n")
    _store(d, task, lines)
    if len(rest) > LINE_MAX:
        _note(d, task, "A transcript line was too long to read; its calls are missing.")
        rest = b""
    state[1] = offset
    state[2] = rest
    if st.st_size - offset > BEHIND:
        _once(d, task, "Sidus is far behind on the transcript. Later calls will show up late.")


def _data(fd: int, offset: int, size: int) -> tuple[bytes, int]:
    """Up to CHUNK bytes of what was written from `offset` on, and where to go on from. Holes are skipped: a worker
    can make a transcript terabytes long with `truncate`. A hole ends the line before it."""
    parts, left = [], CHUNK
    while left:
        try:
            start = os.lseek(fd, offset, os.SEEK_DATA)
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise
            if offset < size:   # nothing but a hole to the end
                parts.append(b"\n")
                offset = size
            break
        if start > offset:
            parts.append(b"\n")
        end = os.lseek(fd, start, os.SEEK_HOLE)
        os.lseek(fd, start, os.SEEK_SET)
        part = os.read(fd, min(left, end - start))
        if not part:
            break
        parts.append(part)
        offset = start + len(part)
        left -= len(part)
    return b"".join(parts), offset


def _store(d, task: int, lines: list[bytes]) -> None:
    found = []
    who = d.q("SELECT agent FROM tasks WHERE id=?", (task,)) if any(b'"tool_' in x for x in lines) else []
    hide = connections.hider(d, who[0]["agent"] if who else None)
    for line in lines:
        if b'"tool_' not in line:
            continue
        try:
            o = json.loads(line.lstrip(b"\0"))   # zeros left where a hole starts or ends inside a block
            content = o["message"]["content"]
            ts = _time(o.get("timestamp"))
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "tool_use":
                    found.append(("call", _clean(str(c["id"]))[:200], ts, _clean(scrub(str(c.get("name"))))[:100],
                                  _summary(c.get("input"), hide)))
                elif c.get("type") == "tool_result":
                    found.append(("result", _clean(str(c["tool_use_id"]))[:200], 0 if c.get("is_error") else 1))
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue   # not an entry we know; the worker can write anything here
    if not found:
        return
    with d.lock, d.con:
        for kind, call, *v in found:
            if kind == "call":
                d.con.execute("INSERT OR IGNORE INTO tool_calls (task, call_id, ts, tool, summary) VALUES (?,?,?,?,?)",
                              (task, call, *v))
            else:
                d.con.execute("UPDATE tool_calls SET ok=? WHERE task=? AND call_id=? AND ok IS NULL", (v[0], task, call))


def _summary(args, hide=lambda text: text) -> str:
    if not isinstance(args, dict):
        args = {"input": args}
    text = " ".join(args[k] for k in FIELDS if isinstance(args.get(k), str)) or json.dumps(args, ensure_ascii=False)
    # Scrub before cutting short: half a secret no longer looks like one.
    return " ".join(_clean(scrub(hide(text)[:8000])).split())[:SUMMARY]


def _clean(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")   # lone surrogates can't be stored


def _time(value) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OverflowError):
        return time.time()


def _problem(d, task: int, state: list, what: str) -> None:
    if state[3] != what:
        state[3] = what
        _note(d, task, f"The transcript {what}. Calls may be missing.")


def _once(d, task: int, text: str) -> None:
    """A warning a task gets one time, also across restarts."""
    if not d.q("SELECT 1 FROM tool_calls WHERE task=? AND tool='Sidus warning' AND summary=?", (task, text)):
        _note(d, task, text)


def _note(d, task: int, text: str) -> None:
    d.x("INSERT INTO tool_calls (task, call_id, ts, tool, summary, ok) VALUES (?,?,?,?,?,0)",
        (task, f"note:{uuid.uuid4().hex}", time.time(), "Sidus warning", text))
