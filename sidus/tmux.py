"""tmux control. Every Claude or Codex session Sidus starts lives in its own tmux session, so it keeps
running when the browser closes and any device can attach to it.

tmux user options link a tmux session to its conversation: @sidus_claude holds the conversation ID (for
Codex too, once Sidus has seen which log the Codex process writes), @sidus_agent names the CLI,
and @sidus_launch holds how it was started (Codex mode, Ollama server and model) so resume can repeat it.

How each CLI starts and how to see what it is doing is in pm/adapters.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shlex
import subprocess
import time
import threading
import uuid
from pathlib import Path

import psutil

from . import asks, context, store
from .pm import adapters
from .pm.db import printable
from .config import settings
from .store import kv_get, kv_set

CONF = Path(__file__).with_name("tmux.conf")
SEP = "|~|"  # tmux escapes control characters in format output, so use printable text


class TmuxError(Exception):
    pass


def base_cmd() -> list[str]:
    cmd = ["tmux"]
    if settings.tmux_socket:
        cmd += ["-S", settings.tmux_socket]
    return cmd + ["-f", str(CONF)]


def run(*args: str, input: str | None = None, check: bool = True) -> str:
    try:
        r = subprocess.run(base_cmd() + list(args), capture_output=True, text=True, input=input, timeout=10)
    except FileNotFoundError:
        raise TmuxError("tmux is not installed")
    if check and r.returncode != 0:
        err = r.stderr.strip()
        if "no server running" in err or "error connecting" in err:
            return ""
        raise TmuxError(err or f"tmux {args[0]} failed")
    return r.stdout


def valid_name(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", name or ""))


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return s[:28] or "session"


def _unique_name(base: str) -> str:
    existing = {s["name"] for s in list_sessions(with_live=False)}
    name, i = base, 2
    while name in existing:
        name, i = f"{base}-{i}", i + 1
    return name


def _opt(name: str) -> str:
    """A @sidus_<name> option, or @hangar_<name> on sessions started before the rename."""
    return f"#{{?@sidus_{name},#{{@sidus_{name}}},#{{@hangar_{name}}}}}"


class _Listing:
    """One listing at a time. Callers that arrive during one share the next, which starts after they asked."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = 0
        self.last: tuple[int, list[dict]] = (0, [])


_listings = {True: _Listing(), False: _Listing()}


def list_sessions(with_live: bool = True) -> list[dict]:
    shared = _listings[with_live]
    asked = shared.started
    with shared.lock:
        number, result = shared.last
        if number <= asked:   # none that started after this call has finished
            shared.started = number = shared.started + 1
            result = _list_sessions(with_live)
            shared.last = (number, result)
        return copy.deepcopy(result)   # callers change what they get


def _list_sessions(with_live: bool) -> list[dict]:
    fmt = SEP.join(["#{session_name}", "#{session_created}", "#{session_attached}", "#{session_activity}",
                    _opt("claude"), _opt("label"), "#{session_path}", _opt("agent"), _opt("launch"),
                    "#{@sidus_exit}", "#{@sidus_project}",
                    "#{@sidus_input}"])
    out = run("list-sessions", "-F", fmt, check=False)
    sessions = {}
    for line in out.splitlines():
        parts = line.split(SEP)
        if len(parts) < 9:
            continue
        name, created, attached, activity, claude_id, label, path, agent, launch = parts[:9]
        code = parts[9] if len(parts) > 9 else ""
        project = parts[10] if len(parts) > 10 else ""
        project = int(project) if project.isdigit() else None
        if project and claude_id:
            store.inherit_project(claude_id, project)
        typed = parts[11] if len(parts) > 11 else ""
        sessions[name] = {
            "name": name, "created": int(created or 0), "attached": int(attached or 0),
            "activity": max(int(activity or 0), int(typed) if typed.isdigit() else 0), "claude_id": claude_id or None, "label": label or None,
            "cwd": path, "project_id": project, "sidus": bool(claude_id or label), "claude": None, "command": None,
            "agent": agent or ("claude" if claude_id else None), "launch": _launch(launch),
            "exit": int(code) if code.isdigit() else None,   # the agent's exit code, once it has ended
        }
    if not sessions or not with_live:
        _remember_open(list(sessions.values()))
        return list(sessions.values())

    panes = run("list-panes", "-a", "-F", SEP.join(["#{session_name}", "#{pane_pid}", "#{pane_current_command}",
                                                    "#{pane_current_path}"]), check=False)
    scan: dict = {}
    for line in panes.splitlines():
        parts = line.split(SEP)
        if len(parts) < 4 or parts[0] not in sessions:
            continue
        s = sessions[parts[0]]
        s["command"] = s["command"] or parts[2]
        s["cwd"] = parts[3] or s["cwd"]
        # A plain shell counts as Claude's: someone may have started it there.
        adapter = adapters.for_cli(s["agent"] or "claude")
        if adapter and parts[1].isdigit():
            adapter.live(s, int(parts[1]), scan)
    _remember_open(list(sessions.values()))
    return list(sessions.values())


def _launch(raw: str) -> dict:
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def link(session: dict, conversation: str) -> None:
    """Record which conversation a tab shows."""
    session["claude_id"] = conversation
    run("set-option", "-t", f"={session['name']}:", "@sidus_claude", conversation, check=False)
    if session.get("project_id"):
        store.inherit_project(conversation, session["project_id"])


def set_project(name: str, project_id: int | None) -> None:
    run("set-option", "-t", f"={name}:", "@sidus_project", str(project_id or ""), check=False)


def _one_system_prompt(args: list[str]) -> list[str]:
    """Claude Code takes one --append-system-prompt, so several are joined."""
    flag, rest, prompts, i = "--append-system-prompt", [], [], 0
    while i < len(args):
        if args[i] == flag and i + 1 < len(args):
            prompts.append(args[i + 1])
            i += 2
        elif args[i].startswith(flag + "="):
            prompts.append(args[i].split("=", 1)[1])
            i += 1
        else:
            rest.append(args[i])
            i += 1
    return [*rest, flag, "\n\n".join(prompts)] if prompts else rest


def remember_launch(session_id: str, launch: dict) -> None:
    """How a session was started (agent, Codex mode, Ollama), so Resume and restore can start it the same way."""
    saved = kv_get("session_launch", {}) or {}
    if saved.get(session_id) != launch:
        saved[session_id] = launch
        kv_set("session_launch", saved)


def launch_for(session_id: str) -> dict:
    return (kv_get("session_launch", {}) or {}).get(session_id, {})


def _remember_open(sessions: list[dict]) -> None:
    """Track which Claude sessions are open right now. Sessions that close while Sidus is running drop off."""
    current = sorted(
        ({"claude_id": s["claude_id"], "cwd": s["cwd"], "name": s["name"], "agent": s.get("agent") or "claude"}
         for s in sessions if s["claude_id"]),
        key=lambda s: s["name"])
    if current != kv_get("open_sessions", []):
        kv_set("open_sessions", current)


def snapshot_for_restore() -> None:
    """At startup: whatever was open when Sidus last stopped becomes the list it can restore."""
    previous = kv_get("open_sessions", [])
    if previous:
        kv_set("restore_candidates", previous)


def restore_candidates() -> list[dict]:
    running = {s["claude_id"] for s in list_sessions(with_live=False)}
    return [c for c in kv_get("restore_candidates", []) if c.get("claude_id") and c["claude_id"] not in running]


def dismiss_restore() -> None:
    kv_set("restore_candidates", [])


def _then_shell(command: str, agent: str) -> str:
    """The agent's command, then a shell in its place so the tab stays usable. The exit code goes into the tmux
    option @sidus_exit, where list_sessions finds it."""
    note = f"{agent} exited. This is a shell in the same folder. Type exit to close the session."
    return (f"{command}; tmux set-option -t \"$TMUX_PANE\" @sidus_exit $? 2>/dev/null; "
            f"printf '\\n\\033[2m%s\\033[0m\\n' {shlex.quote(note)}; exec \"${{SHELL:-/bin/bash}}\" -l")


LONG_PROMPT = 4000   # characters; tmux refuses commands over about 16 KB


def _prompt_word(prompt: str) -> str:
    """The opening message as one shell word. A long one goes through a file the shell reads and deletes."""
    if len(prompt) <= LONG_PROMPT:
        return shlex.quote(prompt)
    folder = settings.data_dir / "prompts"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.txt"
    path.write_text(prompt, encoding="utf-8")
    path.chmod(0o600)
    p = shlex.quote(str(path))
    return f'"$(cat {p}; rm -f {p})"'


SECRET_NAME = re.compile("KEY|TOKEN|SECRET|PASSWORD")


def _secrets_file(env: dict) -> Path:
    """Environment variables for a tab, as a file its shell reads and deletes. `tmux -e` would show them in the process
    list, and a tmux server started by that call keeps them in its command line."""
    folder = settings.data_dir / "secrets"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.sh"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.writelines(f"export {k}={shlex.quote(str(v))}\n" for k, v in env.items())
    return path


def _in_box(exe: str, args: list[str], box, names) -> str:
    return ((box.limited_prefix(names) if getattr(box, "scope", None) else box.prefix(names)) + " " if box else "") + " ".join(shlex.quote(a) for a in [exe, *args])


def _with_proxy(command: str, box) -> str:
    return box.with_proxy(command) if getattr(box, "net", None) else command


def claude_command(extra: list[str], prompt: str = "", box=None, names=()) -> str:
    args = _one_system_prompt(shlex.split(settings.claude_base_args) + shlex.split(settings.claude_args) + extra)
    if not box:   # the hooks hand questions to the chat through files a worker's sandbox can't reach
        args = asks.with_hooks(args)
    elif box.chat:
        args = asks.with_hooks(args, box.asks)
    claude = _in_box(box.tool(settings.claude_cmd) if box else settings.claude_cmd, args, box, names)
    if prompt:
        claude += f" -- {_prompt_word(prompt)}"  # "--" so options that take several values can't swallow the prompt
    claude = _with_proxy(claude, box)
    return box.run(claude) if box and box.chat else _then_shell(claude, "Claude")


def cli_command(exe: str, args: list[str], name: str, box=None, names=()) -> str:
    """Shell command that runs a CLI and then leaves a shell behind. `box` runs it in a sandbox (pm/sandbox.py), where
    it only gets the environment variables in `names`."""
    command = _with_proxy(_in_box(exe, args, box, names), box)
    return box.run(command) if box and box.chat else _then_shell(command, name)   # no shell outside that box


COMMAND_MAX = 12_000   # bytes; tmux refuses commands over about 16 KB


def _short(command: str) -> str:
    """A long command goes through a file that deletes itself, like _prompt_word()."""
    if len(command.encode()) <= COMMAND_MAX:
        return command
    folder = settings.data_dir / "prompts"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.sh"
    path.touch(mode=0o600)
    path.write_text(f"rm -f {shlex.quote(str(path))}\n{command}\n", encoding="utf-8")
    return f"exec bash {shlex.quote(str(path))}"


_new_lock = threading.Lock()


def new_session(cwd: str, **kw) -> dict:
    """Start an agent or a shell in a new tab (see _new_session). One at a time: two started together in the same
    folder would pick the same free name."""
    with _new_lock:
        return _new_session(cwd, **kw)


def _new_session(cwd: str, *, label: str = "", resume: str | None = None, fork: bool = False,
                 model: str = "", permission_mode: str = "", shell_only: bool = False, prompt: str = "",
                 agent: str = "claude", codex_mode: str = "ask", ollama: dict | None = None,
                 name: str | None = None, task: str | None = None, unattended: bool = False,
                 extra_args: list[str] | None = None, extra_env: dict | None = None, box=None,
                 project_id: int | None = None, pm=None) -> dict:
    """Start Claude, Codex, or a plain shell in a new tmux session. `prompt` is sent as the opening message.
    `ollama` is {"server": id, "url": base url, "model": name, "kind": "ollama" | "llamacpp", "api_key": ""}
    to run the agent on a local model server's model.
    `name` gives the tmux session a fixed name, `task` marks it as a scheduled task's session, and `unattended`
    skips Claude Code's bypass-permissions confirmation (scheduled tasks run with nobody watching).
    `extra_args` go on the agent's command line, `extra_env` into its environment (PM tasks use both).
    agent="opencode" runs OpenCode with `model` as provider/model and its config in extra_env OPENCODE_CONFIG;
    it can't be resumed. `agent` is any CLI that has an adapter in pm/adapters.
    `project_id` puts the chat in a project; a resumed or forked chat stays in its own. Only Claude Code and the project
    manager get the project's instructions and the context files' paths.
    `pm` is the project manager's chat on another platform than Claude Code (adapters.PMChat)."""
    cwd = os.path.realpath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd):
        raise TmuxError(f"Folder not found: {cwd}")
    adapter = adapters.for_cli(agent)
    if not adapter or adapter.stub or adapter.cli != agent:
        raise TmuxError(f"Unknown agent: {agent}")
    if name is not None:
        if not valid_name(name) or name in {s["name"] for s in list_sessions(with_live=False)}:
            raise TmuxError(f"Session {name} already exists")
    else:
        name = _unique_name("hg-" + _slug(label or Path(cwd).name))
    env = {"TERM": "xterm-256color", "COLORTERM": "truecolor", "CODEX_HOME": str(settings.codex_home)}
    launch: dict = {"agent": agent}
    if task:
        launch["task"] = task
    if pm:
        launch["pm"] = pm.agent["adapter"]
    local_kind = (ollama or {}).get("kind") or "ollama"
    if ollama:
        # Never the API key: launch info is stored with the session.
        launch["ollama"] = {"server": ollama.get("server"), "model": ollama["model"]}
        if local_kind != "ollama":
            launch["ollama"]["kind"] = local_kind
        model = ollama["model"]
    claude_id = ""
    if project_id is None and resume:
        project_id = store.project_of(resume)
    project = store.project(project_id)
    extra_args = list(extra_args or [])
    told = []   # for the system prompt
    if project and project["instructions"] and (agent == "claude" or pm):
        told.append(f"Instructions for the project \"{project['name']}\":\n{project['instructions']}")
    # Chats only: scheduled and worker tasks (unattended, sandboxed) get what their own prompt says.
    if (agent == "claude" or pm) and not (shell_only or unattended or box and not box.chat):
        told += [lines] if (lines := context.prompt_lines(project)) else []
    if pm:
        pm.system = "\n\n".join([pm.system, *told])
    else:
        extra_args += [x for text in told for x in ("--append-system-prompt", text)]

    if shell_only:
        command = 'exec "${SHELL:-/bin/bash}" -l'
        launch = {}
    else:
        started = adapter.command(adapters.Launch(
            cwd=cwd, prompt=prompt, label=label, model=model, resume=resume, fork=fork, permission_mode=permission_mode,
            codex_mode=codex_mode, ollama=ollama, unattended=unattended, extra_args=extra_args,
            extra_env=dict(extra_env or {}), box=box, pm=pm))
        command, claude_id = started.command, started.conversation
        env.update(started.env)
        launch.update(started.remember)

    command = _short(command)
    env.update(extra_env or {})
    secret = {k: env.pop(k) for k in list(env) if SECRET_NAME.search(k)}
    path = _secrets_file(secret) if secret else None
    if path:
        command = f". {shlex.quote(str(path))}; rm -f {shlex.quote(str(path))}; {command}"
    env_args = [a for k, v in env.items() for a in ("-e", f"{k}={v}")]
    try:
        run("new-session", "-d", "-s", name, "-c", cwd, "-x", "200", "-y", "50", *env_args, "bash", "-lc", command)
    except Exception:
        if path:
            path.unlink(missing_ok=True)
        raise
    target = f"={name}:"  # set-option takes a pane target; "=" means exact name match
    if project:
        set_project(name, project["id"])
        if claude_id:
            # A fork starts under the original's ID; its own one inherits from the tab.
            store.inherit_project(claude_id, project["id"])
    if claude_id:
        run("set-option", "-t", target, "@sidus_claude", claude_id, check=False)
        if agent == "claude" and not fork:
            remember_launch(claude_id, launch)
    if not shell_only:
        run("set-option", "-t", target, "@sidus_agent", agent, check=False)
        shown = {k: v for k, v in launch.items() if k != "agent"}
        if box:
            shown["box"] = str(box.state)   # only for this tab: resumed as a plain chat, it has no sandbox
        run("set-option", "-t", target, "@sidus_launch", json.dumps(shown), check=False)
    run("set-option", "-t", target, "@sidus_label", label or Path(cwd).name, check=False)
    # Sidus draws its own header, so hide tmux's status bar in sessions it owns.
    run("set-option", "-t", target, "status", "off", check=False)
    list_sessions(with_live=False)  # record it as open right away, for restore after a restart
    return {"name": name, "claude_id": claude_id or None, "agent": None if shell_only else agent}


def find_by_claude(claude_id: str) -> dict | None:
    return next((s for s in list_sessions() if s["claude_id"] == claude_id), None)


def kill(name: str) -> None:
    run("kill-session", "-t", f"={name}")


def stop(name: str, wait: float = 3) -> None:
    """Close a tab and everything it started. Closing the tab alone can leave an agent's commands running."""
    procs: list[psutil.Process] = []
    for pid in run("list-panes", "-s", "-t", f"={name}", "-F", "#{pane_pid}", check=False).split():
        try:
            p = psutil.Process(int(pid))
            procs += [p, *p.children(recursive=True)]
        except (psutil.Error, ValueError):
            continue
    kill(name)
    _, left = psutil.wait_procs(procs, timeout=wait)
    for p in left:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _, left = psutil.wait_procs(left, timeout=wait)
    for p in left:
        try:
            p.kill()
        except psutil.Error:
            pass


def capture(name: str, lines: int = 60) -> str:
    return run("capture-pane", "-p", "-J", "-t", f"={name}:", "-S", f"-{lines}", check=False)


def _used(name: str) -> None:
    """Note when input was sent: send-keys and paste-buffer don't move tmux's session_activity."""
    run("set-option", "-t", f"={name}:", "@sidus_input", str(int(time.time())), check=False)


def send_text(name: str, text: str, enter: bool = True) -> None:
    """Paste text into the session as one bracketed paste (multi-line safe), then press Enter."""
    text = printable(text)
    if text:
        run("load-buffer", "-b", "sidus-send", "-", input=text)
        run("paste-buffer", "-p", "-d", "-b", "sidus-send", "-t", f"={name}:")
    if enter:
        run("send-keys", "-t", f"={name}:", "Enter")
    _used(name)


PASTE_LINES, PASTE_CHARS = 3, 400   # Claude Code takes a paste up to about this size as typed text
BURST = 150                         # characters per keystroke burst; a big burst counts as a paste too


def send_message(name: str, text: str) -> None:
    """Send a message as the person's own words. Claude Code marks longer pastes as pasted material, which it
    doesn't treat as instructions, so those are typed instead, with Ctrl+J for line breaks."""
    text = printable(text)
    agent = run("display-message", "-p", "-t", f"={name}:", _opt("agent"), check=False).strip()
    if agent != "claude" or (text.count("\n") < PASTE_LINES and len(text) <= PASTE_CHARS):
        return send_text(name, text)
    target = f"={name}:"
    for i, line in enumerate(text.replace("\r\n", "\n").replace("\t", "    ").split("\n")):
        if i:
            run("send-keys", "-t", target, "C-j")
        for n in range(0, len(line), BURST):
            part = line[n:n + BURST]
            if part.endswith(";"):
                part = part[:-1] + "\\;"   # tmux takes a bare ; at the end of an argument as its own separator
            run("send-keys", "-t", target, "-l", "--", part)
    if text.split()[-1].startswith("@"):
        run("send-keys", "-t", target, "Space")   # closes the file suggestions, which would take the Enter
    run("send-keys", "-t", target, "Enter")
    _used(name)


def send_key(name: str, key: str) -> None:
    allowed = {"Escape", "Tab", "BTab", "Up", "Down", "Left", "Right", "Enter", "C-c", "C-d", "C-l", "C-o",
               "C-r", "C-t", "C-b", "PageUp", "PageDown", "Space", "y", "n", *"123456789"}
    if key not in allowed:
        raise TmuxError(f"Key not allowed: {key}")
    keys = [key]
    if key.isdigit():
        agent, launch = run("display-message", "-p", "-t", f"={name}:", f"{_opt('agent')}\t{_opt('launch')}", check=False).rstrip("\n").partition("\t")[::2]
        if agent == "opencode" and _launch(launch).get("pm"):
            keys.append("Enter")   # opencode_run.py takes a digit alone for the start of a message
    run("send-keys", "-t", f"={name}:", *keys)
    _used(name)


def attach_argv(name: str) -> list[str]:
    return base_cmd() + ["attach-session", "-t", f"={name}"]


def restore(resumable=None, options=None) -> list[str]:
    """Resume the Claude sessions that were open when Sidus last stopped and aren't running now.
    `resumable` filters out sessions without a conversation log (they have nothing to resume). `options(item)` may return new_session arguments for a tab that
    needs more than a plain resume, or False to leave it closed."""
    started = []
    for item in restore_candidates():
        cid, cwd = item["claude_id"], item.get("cwd")
        if resumable and not resumable(cid):
            continue
        special = options(item) if options else None
        if special:
            cwd = special.pop("cwd", cwd)
        if special is False or not cwd or not os.path.isdir(cwd):
            continue
        try:
            new_session(cwd, **(special or {"label": item.get("name", "").removeprefix("hg-"), "resume": cid,
                                            **resume_options(cid, item.get("agent") or "claude")}))
            started.append(cid)
        except TmuxError:
            continue
    dismiss_restore()
    return started


def resume_options(session_id: str, agent: str) -> dict:
    """new_session arguments that start a session the way it was started before."""
    launch = launch_for(session_id)
    opts: dict = {"agent": launch.get("agent") or agent}
    if opts["agent"] == "codex":
        opts["codex_mode"] = launch.get("codex_mode") or "ask"
    o = launch.get("ollama")
    if o and o.get("model"):
        from .providers import ollama
        server = ollama.get(o.get("server") or "")
        if server:
            opts["ollama"] = ollama.launch_info(server, o["model"])
    return opts
