"""Runs a worker's CLI in bubblewrap. Inside, only these exist: system files (read-only), the folders Sidus mounts for
the task, a home folder of the worker's own, and the login of the CLI it runs. No privileges, its own process list.
The network is shared: CLIs need their APIs, and workers install packages.

SIDUS_SANDBOX=off runs workers without it, for places where bubblewrap can't work, such as Docker."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ..config import env

SIDUS_ROOT = Path(__file__).resolve().parents[2]
# From /etc, only what programs need to run. Not shadow, ssh host keys or anything else a service keeps there.
ETC = ("alternatives", "ca-certificates", "ca-certificates.conf", "debian_version", "fonts", "group", "hosts", "java-21-openjdk",
       "java-17-openjdk", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "mime.types", "nsswitch.conf",
       "os-release", "passwd", "pki", "protocols", "resolv.conf", "services", "ssl", "timezone")
KEEP = ("LANG", "LC_ALL", "TZ", "ANDROID_HOME", "JAVA_HOME")
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_ok = False


def enabled() -> bool:
    return (env("SANDBOX") or "on").strip().lower() not in ("off", "0", "no", "false")


def bwrap() -> str:
    return env("BWRAP") or "bwrap"


def problem() -> str | None:
    """Why workers can't start, or None. A success is remembered; a failure is checked again, so a fix shows up."""
    global _ok
    if _ok or not enabled():
        return None
    if not shutil.which(bwrap()):
        return ("The worker sandbox needs bubblewrap: apt install bubblewrap. "
                "SIDUS_SANDBOX=off runs workers without it, with access to everything Sidus can open.")
    try:
        r = subprocess.run([bwrap(), *NAMESPACES, "--ro-bind", "/", "/", "true"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"The worker sandbox doesn't start: {e}"
    if r.returncode:
        return (f"The worker sandbox doesn't start here: {r.stderr.strip()[:200]}. It needs unprivileged user "
                "namespaces, which Docker and some systems block. See SIDUS_SANDBOX in the docs.")
    _ok = True
    return None


NAMESPACES = ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL", "--die-with-parent"]


@dataclass
class Box:
    """One task's sandbox. Mounts are applied in order, so later ones win."""
    home: Path                                   # the worker's own home folder, outside
    cwd: str
    state: Path                                  # per-task files the CLI writes and Sidus reads
    mounts: list[tuple[str, str, str]] = field(default_factory=list)   # (ro | rw | hide, outside, inside)

    @property
    def inner_home(self) -> str:
        return str(Path.home())

    def ro(self, path, inside=None) -> None:
        self.mounts.append(("ro", str(path), str(inside or path)))

    def rw(self, path, inside=None) -> None:
        self.mounts.append(("rw", str(path), str(inside or path)))

    def hide(self, path) -> None:
        """Cover a path that an earlier mount may have brought in."""
        if any(str(path) == i or str(path).startswith(i.rstrip("/") + "/") for _, _, i in self.mounts):
            self.mounts.append(("hide", "", str(path)))

    def tool(self, exe: str) -> str:
        """Make a program from outside /usr runnable in here; returns the path to run."""
        real = os.path.realpath(shutil.which(exe) or exe)
        if not real.startswith("/usr/"):
            self.ro(real)
        return real

    def prefix(self, names=()) -> str:
        """Shell text to put before the command. `names` are environment variables to pass on; their values come from
        the tab's environment, so keys never show up in the process list."""
        # env -i, not bwrap --clearenv and --setenv, which would leave the values in bwrap's arguments.
        plain = {"HOME": self.inner_home, "USER": os.environ.get("USER") or "root", "SHELL": "/bin/bash", "PATH": PATH,
                 "IS_SANDBOX": "1", **{k: os.environ[k] for k in KEEP if os.environ.get(k)}}
        plain.setdefault("LANG", "C.UTF-8")
        sets = [shlex.quote(f"{k}={v}") for k, v in plain.items()]
        sets += [f'{k}="${k}"' for k in dict.fromkeys(["TERM", "COLORTERM", *names]) if k not in plain]
        return " ".join(["env", "-i", *sets, *(shlex.quote(a) for a in self.args()), "--"])

    def args(self) -> list[str]:
        out = [os.path.realpath(shutil.which(bwrap()) or bwrap()), *NAMESPACES, "--ro-bind", "/usr", "/usr"]
        for d in ("bin", "sbin", "lib", "lib32", "lib64"):
            p = Path("/") / d
            if p.is_symlink():
                out += ["--symlink", os.readlink(p), str(p)]
            elif p.is_dir():
                out += ["--ro-bind", str(p), str(p)]
        for name in ETC:
            p = Path("/etc") / name
            if p.exists():
                out += ["--ro-bind", os.path.realpath(p), str(p)]
        out += ["--ro-bind-try", "/sys", "/sys", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--bind", str(self.home), self.inner_home]
        extra = [("ro", p, p) for p in [str(SIDUS_ROOT / "sidus"), *_python(), *_extra_read()]]
        for mode, src, dst in [*extra, *self.mounts]:
            if mode == "hide":
                out += ["--tmpfs", dst]
                continue
            out += ["--bind" if mode == "rw" else "--ro-bind", src, dst]
        return out + ["--chdir", self.cwd]


def _python() -> list[str]:
    """The Python that runs the sidus MCP server, when it isn't the system's."""
    return [p for p in dict.fromkeys([sys.prefix, sys.base_prefix]) if not p.startswith("/usr")]


def _extra_read() -> list[str]:
    """SIDUS_SANDBOX_READ: more paths every worker may read, such as an SDK in /opt."""
    return [p for p in (env("SANDBOX_READ") or "").split(os.pathsep) if p and os.path.exists(p)]
