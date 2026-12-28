"""The project manager's chat in the same bubblewrap box as the workers, with mounts of its own (docs/security.md).

Off by default. The owner turns it on under Settings > Automation; SIDUS_MANAGER_SANDBOX=off overrides that. With it on,
every way to start the chat goes through make(), which raises instead of returning a chat without the box."""
from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace

from .. import asks, tmux
from ..config import env, settings
from . import adapters, authority, policy, sandbox

STATES = asks.MANAGER_STATES   # <data>/pm/<this>/<tab>: what Sidus keeps per tab
RENEW_BEFORE = 10 * 60         # take over a renewed sign-in when the old one has less than this left
# Names that hold secrets in project folders. The owner adds names or paths with SIDUS_MANAGER_HIDE (separated by ":").
SECRETS = (".env", ".env.*", "*.env", ".envrc", "*.jks", "*.keystore", "keystore.properties", "key.properties",
           "signing.properties", "*.p12", "*.pfx", "*.pem", "*.key", "id_rsa", "id_ecdsa", "id_ed25519", ".netrc", ".npmrc",
           ".pypirc", ".git-credentials", "credentials.json", "service-account*.json", ".ssh", ".aws", ".gnupg", ".secrets")
NOT_SECRET = (".example", ".sample", ".template")
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".gradle"}   # not searched for secrets
NOTICE = "Hidden from the project manager by Sidus.\n"
PROMPT = """## Your sandbox

You run in a sandbox. You can read every project, its git history and the workers' copies, but write only in {rw} and your \
own home folder. Files with secrets (.env, keystores, private keys) are hidden. Don't try to edit a project, merge or deploy \
by hand: even a small project edit goes to a worker. To merge, call propose_merge: Sidus tests the merge result, then the \
owner taps Merge. To deploy Sidus, call request_deploy: the owner taps Deploy. Only the owner's auto-merge, auto-deploy \
and deploy without a click settings skip a tap. Never put a secret in a file."""


def wanted(d) -> bool:
    if (env("MANAGER_SANDBOX") or "").strip().lower() in ("off", "0", "no", "false"):
        return False
    return policy.get_settings(d)["manager_sandbox"]


@dataclass
class ManagerBox(sandbox.Box):
    chat = True               # a person talks to it: questions go through `asks`, and it gets the context files' paths
    asks: Path | None = None

    def extra_read(self) -> list[str]:
        return []             # SIDUS_SANDBOX_READ is for workers

    def run(self, command: str) -> str:
        """What the tab runs. It goes through a file because tmux refuses long commands, and no shell follows it: that
        one would be outside the box."""
        script = self.state / "start.sh"
        script.write_text(
            "# Written by Sidus at every start.\n"
            "trap : INT QUIT TSTP\n"
            f"{command}\n"
            "code=$?\n"
            'tmux set-option -t "$TMUX_PANE" @sidus_exit "$code" 2>/dev/null\n'
            "printf '\\n%s\\n' \"The project manager's sandbox ended with code $code. If it never started, the reason is "
            'above. Restart it on the chat page, or press Enter to close this tab."\n'
            "read -r _\n", encoding="utf-8")
        script.chmod(0o600)
        return f"exec bash {shlex.quote(str(script))}"


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def _spaces() -> list[str]:
    return list(dict.fromkeys(os.path.realpath(w) for w in settings.workspaces if os.path.isdir(w)))


def _writable(d, base: Path) -> list[str]:
    """context/, memory/ and the handoff notes. Anything the box can write to also belongs in
    worktrees.manager_folders(), so that Sidus never runs git on it."""
    from .runner import handoff_dir
    notes = handoff_dir(base, d.pm())
    notes.mkdir(parents=True, exist_ok=True)
    found = [settings.context_dir, os.path.join(settings.workspaces[0], "memory"), str(notes)]
    return [os.path.realpath(p) for p in found if os.path.isdir(p)]


def check(d, base: Path) -> None:
    """Raise ValueError if the box can't start, apart from the platform's sign-in."""
    from .runner import restricted_key
    if why := sandbox.broken():
        raise ValueError(f"The project manager's sandbox can't start. {why}")
    home, data = os.path.realpath(Path.home()), str(Path(d.path).resolve().parent)
    spaces = _spaces()
    if not spaces or not os.path.isdir(settings.workspaces[0]):
        raise ValueError("The project manager's sandbox can't start: the first workspace (SIDUS_WORKSPACES) isn't a folder.")
    for w in spaces:
        if _inside(home, w):
            raise ValueError(f"The project manager's sandbox can't start: the workspace {w} holds your home folder with its "
                             "logins. Set SIDUS_WORKSPACES to your project folders.")
    for p in _writable(d, base):
        if any(_inside(x, p) for x in (home, data, *spaces)):
            raise ValueError(f"The project manager's sandbox can't start: it would make all of {p} writable.")
    restricted_key()


def secret_name(name: str) -> bool:
    """Whether a file or folder's name says it holds secrets."""
    more = [x for x in (env("MANAGER_HIDE") or "").split(os.pathsep) if x and "/" not in x]
    name = name.lower()
    return not name.endswith(NOT_SECRET) and any(fnmatch(name, x.lower()) for x in (*SECRETS, *more))


def private_paths(d) -> list[str]:
    """Sidus's data, sign-ins and keys, as real paths."""
    home = Path.home()
    paths = [Path(d.path).resolve().parent, settings.data_dir, settings.claude_dir, settings.codex_home, settings.gemini_home, home / ".ssh",
             home / ".config", os.environ.get("GH_CONFIG_DIR"), home / ".git-credentials", settings.homelab_ssh,
             settings.homelab_full_ssh, settings.tmux_socket, f"/tmp/tmux-{os.getuid()}"]
    return list(dict.fromkeys(os.path.realpath(p) for p in paths if p and os.path.exists(p)))


def holds_private(d, folder: str) -> bool:
    """Whether a folder holds, or is in, Sidus's data or something named like a secret."""
    folder, private = os.path.realpath(folder), private_paths(d)
    named = [os.path.realpath(x) for x in (env("MANAGER_HIDE") or "").split(os.pathsep) if "/" in x]
    return (any(_inside(p, folder) or _inside(folder, p) for p in private) or any(_inside(folder, p) for p in named)
            or any(secret_name(x) for x in Path(folder).parts) or bool(secrets(folder, private)))


def writable_near(d, base: Path, folder: str) -> str | None:
    """A place the project manager's chat can write to that holds `folder` or is in it. A worker mustn't get such a folder
    from the manager, which could later put a link to somewhere else in its place."""
    folder = os.path.realpath(folder)
    return next((p for p in _writable(d, base) if _inside(folder, p) or _inside(p, folder)), None)


def secrets(folder: str, skip: list[str]) -> list[str]:
    """The files and folders in `folder` whose names say they hold secrets, as real paths. `skip` is hidden already."""
    more = [x for x in (env("MANAGER_HIDE") or "").split(os.pathsep) if x]
    out = [os.path.realpath(x) for x in more if "/" in x and os.path.exists(x) and _inside(os.path.realpath(x), folder)]

    for at, dirs, files in os.walk(folder):
        found = [n for n in (*dirs, *files) if secret_name(n)]
        out += [os.path.realpath(os.path.join(at, n)) for n in found]
        dirs[:] = [n for n in dirs if n not in SKIP and n not in found and os.path.join(at, n) not in skip]
    return [p for p in dict.fromkeys(out) if os.path.exists(p)]


def _git_dirs(folder: str) -> list[str]:
    out = []
    for at, dirs, files in os.walk(folder):
        if ".git" in (*dirs, *files) and not os.path.islink(os.path.join(at, ".git")):
            out.append(os.path.join(at, ".git"))
        dirs[:] = [n for n in dirs if n != ".git"]
    return out


def _no_links(home: Path, paths: list[str]) -> None:
    """The manager writes in its home folder: remove links it left where something gets mounted."""
    for p in paths:
        at = home
        for part in Path(p).parts:
            at = at / part
            if at.is_symlink():
                at.unlink()


def make(d, base: Path, tab: str = "pm", mcp: dict | None = None) -> tuple[ManagerBox, dict]:
    """The box for one tab, and the environment for it. Raises ValueError if it can't start. mcp: the sidus MCP server,
    for a CLI that reads it from a file."""
    from .runner import pm_token_file, restricted_key, sidus_url
    check(d, base)
    data, spaces = Path(d.path).resolve().parent, _spaces()
    cwd = os.path.realpath(settings.workspaces[0])
    box = ManagerBox(home=data / "manager-home", cwd=cwd, state=data / "pm" / STATES / tab, asks=asks.boxed_folder())
    for p in (box.home, box.state, box.asks, data / "worktrees"):
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
    notice = box.state / "hidden"
    notice.write_text(NOTICE)

    def cover(path: str) -> None:
        box.mounts.append(("hide", "", path)) if os.path.isdir(path) else box.ro(notice, path)

    for w in spaces:
        box.ro(w)
    if not any(_inside(os.path.realpath(base), w) for w in spaces):
        box.ro(os.path.realpath(base))
    home = Path.home()
    private = [p for p in private_paths(d) if any(_inside(p, w) for w in spaces)]
    for p in private:
        cover(p)

    writable = _writable(d, base)
    for p in writable:
        box.rw(p)
        for g in _git_dirs(p):
            box.ro(g)
    rules = [Path(cwd) / "CLAUDE.md", Path(cwd) / "AGENTS.md", settings.claude_dir / "CLAUDE.md", *base.glob("*/SOUL.md")]
    for p in {os.path.realpath(p) for p in rules if p.is_file()}:
        if any(_inside(p, w) for w in writable):
            box.ro(p)   # reached through a link, or kept in there
    for w in spaces:
        for p in secrets(w, private):
            if any(_inside(p, x) for x in spaces) and not any(_inside(p, x) for x in private):
                cover(p)

    box.ro(data / "worktrees")
    box.ro(pm_token_file(data))
    box.rw(box.asks)
    if key := restricted_key():
        box.ro(key, home / ".ssh")
    browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(home / ".cache" / "ms-playwright")
    if os.path.isdir(browsers):
        box.ro(os.path.realpath(browsers), browsers)
        box.env["PLAYWRIGHT_BROWSERS_PATH"] = browsers

    pm = d.pm()
    adapter = adapters.get(pm["adapter"])
    _no_links(box.home, list(adapter.pm_homes))
    login = adapter.pm_box(SimpleNamespace(box=box, cwd=cwd, agent=pm, mcp=mcp or {}))
    for mode, src, inside in [m for m in box.mounts if m[0] == "rw" and _inside(m[2], f"{box.inner_home}/.claude/projects")]:
        for g in _git_dirs(src):
            box.ro(g, inside + g[len(src):])
    _no_links(box.home, [os.path.relpath(m[2], box.inner_home) for m in box.mounts if _inside(m[2], box.inner_home)])
    for f in (box.state / "claude-sessions").glob("*.json"):
        with suppress(OSError):   # the box can leave a folder there
            f.unlink()            # the status of the chat that ran before
    if policy.get_settings(d)["network_limits"]:
        sandbox.limit_network(box, sidus_url(), adapter.servers(pm))
    (box.state / "started.json").write_text(json.dumps({"code": _code(), "net": bool(box.net), "login_until": adapter.login_until()}))
    return box, login


def _code() -> list[int]:
    """Changes when a deploy or rollback swaps the package. The box holds on to the old folder."""
    s = os.stat(sandbox.SIDUS_ROOT / "sidus")
    return [s.st_dev, s.st_ino]


def boxed(tab: dict | None) -> bool:
    return asks.is_manager_box(((tab or {}).get("launch") or {}).get("box"))


def unboxed(d, list_sessions) -> str | None:
    """Why a chat of the project manager could be outside its sandbox, or None."""
    if not wanted(d):
        return "Turn on Settings > Automation > Sandbox the project manager."
    try:
        tabs = list_sessions()
    except (tmux.TmuxError, ValueError, OSError):
        return "Sidus can't check that the chat runs in its sandbox."
    if any(not boxed(x) for x in tabs if x["name"] == "pm" or x.get("claude_id") and d.chat(x["claude_id"])):
        return "A project manager chat still runs without its sandbox. Restart or close it."
    return None


def ended(tab: dict | None) -> bool:
    """Its box is gone and only the note about it is left in the tab, or its CLI is and a shell is left."""
    return (boxed(tab) or bool(((tab or {}).get("launch") or {}).get("pm"))) and tab.get("exit") is not None


def _started(tab: dict) -> dict:
    try:
        return json.loads((Path(tab["launch"]["box"]) / "started.json").read_text())
    except (OSError, ValueError):
        return {}


def login_until(tab: dict) -> float | None:
    """When the sign-in the running chat got runs out."""
    return _started(tab).get("login_until") if boxed(tab) else None


def stale(d, tab: dict, now: float) -> str | None:
    """Why the running chat has to be started again, or None."""
    on, inside = wanted(d), boxed(tab)
    if on != inside:
        return "its sandbox was turned " + ("on" if on else "off")
    if (tab.get("launch") or {}).get("limited") not in (None, authority.limited(d)):
        return "what it may decide was changed"
    if not inside:
        return None
    was = _started(tab)
    if was.get("code") != _code():
        return "Sidus was updated"
    if bool(was.get("net")) != (limits := policy.get_settings(d)["network_limits"]):
        return "its network limits were turned " + ("on" if limits else "off")
    until = adapters.get(adapters.tab_platform(tab)).pm_signed_in_until()
    if (was.get("login_until") or 0) - now < RENEW_BEFORE and until > max(now + 60, was.get("login_until") or 0):
        return "its sign-in was renewed"
    return None


def extra_tab() -> str:
    """The state folder's name for an earlier chat opened next to the current one."""
    return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
