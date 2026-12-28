"""Runs a worker's CLI in bubblewrap. Inside, only these exist: system files (read-only), the folders Sidus mounts for
the task, a home folder of the worker's own, and the login of the CLI it runs. No privileges, its own process list.
The network is shared: CLIs need their APIs, and workers install packages. With the owner's network limits on there is
none, and netproxy.py, which runs next to the sandbox in the same tab, leads to public addresses only.

An operator runs outside it, as root: see Host.

SIDUS_SANDBOX=off runs workers without it, for places where bubblewrap can't work, such as Docker."""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..config import env
from . import connections, netproxy

SIDUS_ROOT = Path(__file__).resolve().parents[2]
# From /etc, only what programs need to run. Not shadow, ssh host keys or anything else a service keeps there.
ETC = ("alternatives", "ca-certificates", "ca-certificates.conf", "debian_version", "fonts", "group", "hosts", "java-21-openjdk",
       "java-17-openjdk", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "mime.types", "nsswitch.conf",
       "os-release", "passwd", "pki", "protocols", "resolv.conf", "services", "ssl", "timezone")
KEEP = ("LANG", "LC_ALL", "TZ", "ANDROID_HOME", "JAVA_HOME")
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_ok = _net_ok = False
_limit_warning_shown = False


def warn_limits_unavailable(why: str, d=None) -> None:
    """Tell the owner once, in the service journal and the Activity feed, that task limits cannot be enforced."""
    global _limit_warning_shown
    if not _limit_warning_shown:
        text = f"Worker resource limits unavailable; starting tasks without them: {why}"
        logging.getLogger("sidus.pm.sandbox").warning(text)
        if d is not None:
            d.log("task", text)
            _limit_warning_shown = True


# Without it systemd puts the whole command line, keys and prompt included, in the unit's description and the journal.
DESCRIPTION = "--description=Sidus worker"


def _scope(memory_mb: int, cpu_percent: int) -> list[str]:
    """The systemd-run arguments for a limited scope, the same for the probe and the launch."""
    manager = [] if os.geteuid() == 0 else ["--user"]
    return ["systemd-run", *manager, "--scope", "--quiet", DESCRIPTION, "--property", f"MemoryMax={memory_mb}M",
            "--property", "MemorySwapMax=0", "--property", f"CPUQuota={cpu_percent}%"]


def configure_limits(box, memory_mb: int, cpu_percent: int, d=None) -> str | None:
    """Use a scope from the active manager only when it accepts both limits."""
    exe = shutil.which("systemd-run")
    why = None
    if not exe:
        why = "systemd-run is not installed."
    else:
        base = _scope(memory_mb, cpu_percent)
        # systemd 253+ stops the whole scope when one process in it is OOM-killed, and the exit code then hides why.
        # Older versions refuse the property for scopes and don't do that, so go without it there.
        for scope in ([*base, "--property", "OOMPolicy=continue"], base):
            try:
                r = subprocess.run([exe, *scope[1:], "/bin/true"], capture_output=True, text=True, timeout=10)
                why = (r.stderr.strip() or f"systemd-run exited {r.returncode}")[:240] if r.returncode else None
            except (OSError, subprocess.TimeoutExpired) as e:
                why = str(e)[:240]
            if not why:
                box.scope = scope
                break
    if why:
        warn_limits_unavailable(why, d)
    return why


def enabled() -> bool:
    return (env("SANDBOX") or "on").strip().lower() not in ("off", "0", "no", "false")


def bwrap() -> str:
    return env("BWRAP") or "bwrap"


def problem() -> str | None:
    """Why workers can't start, or None."""
    if not enabled() or not (why := broken()):
        return None
    return f"The worker sandbox can't start. {why} SIDUS_SANDBOX=off runs workers without it, with access to everything Sidus can open."


def broken(net: bool = False) -> str | None:
    """Why no sandbox can start here, or None. A success is remembered; a failure is checked again, so a fix shows up.
    `net`: one without a network of its own."""
    global _ok, _net_ok
    if _net_ok if net else _ok:
        return None
    if not shutil.which(bwrap()):
        return "It needs bubblewrap: apt install bubblewrap."
    try:
        r = subprocess.run([bwrap(), *NAMESPACES, *(NO_NETWORK if net else []), "--ro-bind", "/", "/", "true"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Bubblewrap doesn't start: {e}."
    if r.returncode:
        return (f"Bubblewrap doesn't start here: {r.stderr.strip()[:200]}. It needs unprivileged user namespaces, which "
                "Docker and some systems block.")
    _ok = True
    _net_ok = _net_ok or net
    return None


NAMESPACES = ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL", "--die-with-parent"]
NO_NETWORK = ["--unshare-net"]


@dataclass
class Net:
    """What a box without a network can reach through its proxy, next to public addresses."""
    log: Path                                          # host names, for the owner
    allow: list[str] = field(default_factory=list)     # exceptions, as host:port
    forward: dict[int, str] = field(default_factory=dict)   # port on 127.0.0.1 in the box -> the exception it leads to


def exception(url: str) -> str:
    """The host:port of a server's address."""
    u = urlsplit(url)
    if not u.hostname:
        raise ValueError(f"{url} isn't a server address.")
    return netproxy.host_port(u.hostname, u.port or (443 if u.scheme == "https" else 80))


def limit_network(box: Box, sidus: str = "", servers=(), hosts=(), log: Path | None = None) -> str:
    """Take the box's network away and give it a proxy. Raises ValueError where that can't work. `sidus` and `servers`
    are URLs and `hosts` host:port, all exceptions. Returns the URL of Sidus in there."""
    if why := broken(net=True):
        raise ValueError(f"The network limits can't be applied. {why}")
    net = box.net = Net(log=log or box.state / "net.log")
    net.log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    net.allow = list(dict.fromkeys([*([exception(sidus)] if sidus else []), *map(exception, servers), *hosts]))
    inside = ""
    if sidus:   # on its port in the box, so that the relay needs no proxy settings
        port = netproxy.split(net.allow[0])[1]
        net.forward[port], inside = net.allow[0], f"http://127.0.0.1:{port}"
    for target in map(exception, servers):   # clients don't use a proxy for a server on this machine
        host, port = netproxy.split(target)
        if host == "localhost" or host == "::1" or host.startswith("127."):
            net.forward.setdefault(port, target)
    box.net_script.unlink(missing_ok=True)   # a box that still runs keeps the one it has
    shutil.copyfile(netproxy.__file__, box.net_script)
    command = shlex.join([sys.executable, "-I", netproxy.SCRIPT, "connect"]).replace("%", "%%")
    box.net_ssh.write_text(f"Host *\n    ProxyCommand {command} %h %p\n")
    return inside


def ssh_host(config: Path, name: str) -> str:
    """Where `ssh name` goes with this config, as host:port."""
    try:
        r = subprocess.run(["ssh", "-G", "-F", str(config), name], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"ssh can't read {config}: {e}")
    said = dict(x.split(" ", 1) for x in r.stdout.splitlines() if x.startswith(("hostname ", "port ")))
    if r.returncode or len(said) < 2:
        raise ValueError(f"ssh can't read {config}: {r.stderr.strip()[:200]}")
    return netproxy.host_port(said["hostname"], int(said["port"]))


@dataclass
class Box:
    """One task's sandbox. Mounts are applied in order, so later ones win."""
    home: Path                                   # the worker's own home folder, outside
    cwd: str
    state: Path                                  # per-task files the CLI writes and Sidus reads
    mounts: list[tuple[str, str, str]] = field(default_factory=list)   # (ro | rw | hide, outside, inside)
    env: dict[str, str] = field(default_factory=dict)    # set inside; not for secrets, these show in the command
    chat = False                                 # the project manager's chat: see manager_box.py
    scope: list[str] | None = None               # systemd-run arguments that limit the task, set by configure_limits
    net: Net | None = None                       # its only way out, set by limit_network; None: the machine's network
    load_env: bool = False                       # it has tokens mounted that become environment variables: connections.py

    @property
    def net_socket(self) -> Path:
        return self.state / "net.sock"

    @property
    def net_ssh(self) -> Path:
        return self.state / "net-ssh-config"

    @property
    def net_script(self) -> Path:
        return self.state / "netproxy.py"

    def extra_read(self) -> list[str]:
        return _extra_read()

    @property
    def inner_home(self) -> str:
        return str(Path.home())

    def ro(self, path, inside=None) -> None:
        self.mounts.append(("ro", str(path), str(inside or path)))

    def rw(self, path, inside=None) -> None:
        self.mounts.append(("rw", str(path), str(inside or path)))

    def context(self, path) -> None:
        """The context files (SIDUS_CONTEXT_DIR): every worker reads them, none writes them."""
        if os.path.isdir(path):
            self.ro(os.path.realpath(path))

    def hide(self, path) -> None:
        """Cover a path that an earlier mount may have brought in."""
        if any(str(path) == i or str(path).startswith(i.rstrip("/") + "/") for i in [*(m[2] for m in self.mounts), *self.extra_read()]):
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
        # env -i, not bwrap --clearenv and --setenv, which would leave the values in bwrap's arguments. env -S expands
        # ${NAME} itself; a shell expansion would put the values in env's arguments.
        plain = {"HOME": self.inner_home, "USER": os.environ.get("USER") or "root", "SHELL": "/bin/bash", "PATH": PATH,
                 "IS_SANDBOX": "1", **self.env, **{k: os.environ[k] for k in KEEP if os.environ.get(k)}}
        plain.setdefault("LANG", "C.UTF-8")
        sets = [shlex.quote(f"{k}={v}") for k, v in plain.items()]
        passed = " ".join(f"{k}=${{{k}}}" for k in dict.fromkeys(["TERM", "COLORTERM", *names]) if k not in plain)
        # -S is an option, so it goes before NAME=value. Its text is attached: Ubuntu 26.04's env (uutils 0.8.0) doesn't
        # split or expand it after "-i" as an argument of its own, and the box would get none of these.
        sets = ([shlex.quote(f"-S{passed}")] if passed else []) + sets
        return " ".join(["env", "-i", *sets, *(shlex.quote(a) for a in self.args()), "--", *map(shlex.quote, self._inside())])

    def _inside(self) -> list[str]:
        """What comes before the command in the box: the part of the proxy that offers it on 127.0.0.1, and what loads the
        agent's tokens."""
        load = ["/bin/sh", "-c", connections.LOAD_ENV, "sidus"] if self.load_env else []
        if not self.net:
            return load
        forward = [x for port, target in self.net.forward.items() for x in ("--forward", f"{port}={target}")]
        return [sys.executable, "-I", netproxy.SCRIPT, "inside", *forward, "--", *load]

    def with_proxy(self, command: str) -> str:
        """The whole shell command for the tab, with the proxy next to the box for as long as the box runs. It is the
        tab's process and not Sidus's, so it outlives a restart. Without its socket bubblewrap doesn't start."""
        if not self.net:
            return command
        sock, log = shlex.quote(str(self.net_socket)), shlex.quote(str(self.net.log))
        serve = shlex.join([sys.executable, "-I", netproxy.__file__, "serve", "--socket", str(self.net_socket), "--log",
                            str(self.net.log), *(x for a in self.net.allow for x in ("--allow", a))])
        return (f'{{ rm -f {sock}; sidus_up=$BASHPID; {serve} --parent "$sidus_up" </dev/null >>{log} 2>&1 & sidus_net=$!; '
                f'while [ ! -S {sock} ] && kill -0 "$sidus_net" 2>/dev/null; do sleep 0.05; done; '
                f'{command}; sidus_code=$?; kill "$sidus_net" 2>/dev/null; (exit "$sidus_code"); }}')

    def args(self) -> list[str]:
        out = [os.path.realpath(shutil.which(bwrap()) or bwrap()), *NAMESPACES, *(NO_NETWORK if self.net else []), "--ro-bind", "/usr", "/usr"]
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
        extra = [("ro", p, p) for p in [str(SIDUS_ROOT / "sidus"), *_python(), *self.extra_read()]]
        for mode, src, dst in [*extra, *self.mounts]:
            if mode == "hide":
                out += ["--tmpfs", dst]
                continue
            out += ["--bind" if mode == "rw" else "--ro-bind", src, dst]
        if self.net:
            out += ["--ro-bind", str(self.net_socket), netproxy.SOCKET, "--ro-bind", str(self.net_script), netproxy.SCRIPT, "--ro-bind", str(self.net_ssh), "/etc/ssh/ssh_config"]
        return out + ["--chdir", self.cwd]

    def limited_prefix(self, names=()) -> str:
        """A systemd scope outside bubblewrap, so the whole task is accounted for."""
        prefix = self.prefix(names)
        return f"{shlex.join(self.scope)} -- {prefix}" if self.scope else prefix


class Host(Box):
    """An operator's place: the machine itself, as root. It gets a mount namespace of its own in which its logins and
    Sidus's data are covered (`hide`), a home folder of its own and a clean environment. That keeps mistakes away from
    them. It is no barrier: root can leave the namespace."""

    @property
    def inner_home(self) -> str:
        return str(self.home)

    def hide(self, path) -> None:
        if os.path.exists(path):
            self.mounts.append(("hide", "", os.path.realpath(path)))

    def tool(self, exe: str) -> str:
        return os.path.realpath(shutil.which(exe) or exe)

    def script(self) -> str:
        """Sets up the mounts, then runs its arguments. Mounts go into the home folder first; it is held open while the
        data folder it is in gets covered, and then put back."""
        q, home = shlex.quote, shlex.quote(str(self.home))
        out = ["set -e"]
        for mode, src, dst in self.mounts:
            if mode == "hide":
                continue
            out.append(f"mkdir -p {q(dst)}" if os.path.isdir(src) else f"mkdir -p {q(os.path.dirname(dst))}; touch {q(dst)}")
            out.append(f"mount --bind {q(src)} {q(dst)}" + (f"; mount -o remount,bind,ro {q(dst)}" if mode == "ro" else ""))
        out.append(f"exec 9<{home}")
        for path in (dst for mode, _, dst in self.mounts if mode == "hide"):
            if not os.path.isdir(path):
                out.append(f"mount --bind /dev/null {q(path)}")
                continue
            out.append(f"mount -t tmpfs -o size=1m,mode=700 tmpfs {q(path)}")
            if str(self.home).startswith(path.rstrip("/") + "/"):
                out.append(f"mkdir -p {home}; mount --no-canonicalize --rbind /proc/self/fd/9 {home}")
            out.append(f"mount -o remount,ro {q(path)}")   # so that writing there fails instead of vanishing
        return "\n".join([*out, "exec 9<&-", f"cd {q(self.cwd)}", 'exec "$@"'])

    def args(self) -> list[str]:
        return [*HOST_NAMESPACE, self.script()]   # the "--" that prefix() adds becomes the script's $0


# slave: mounts the machine makes show up inside, and the covers stay out of the machine
HOST_NAMESPACE = ["unshare", "--mount", "--propagation", "slave", "/bin/sh", "-c"]


def host_problem() -> str | None:
    """Why an operator can't start, or None."""
    if os.geteuid():
        return "An operator needs Sidus to run as root, and it doesn't."
    try:
        r = subprocess.run([*HOST_NAMESPACE, "mount -t tmpfs tmpfs /tmp"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Sidus can't hide its logins from an operator here: {e}"
    return f"Sidus can't hide its logins from an operator here: {r.stderr.strip()[:200]}" if r.returncode else None


def _python() -> list[str]:
    """The Python that runs the sidus MCP server, when it isn't the system's."""
    paths = [sys.prefix, sys.base_prefix]
    # A venv's python may reach base_prefix through a linked folder (uv: cpython-3.12-... -> cpython-3.12.16-...).
    # Without that name inside, the venv's python is a dead link and the worker gets no sidus tools.
    exe = sys.executable
    while os.path.islink(exe):
        exe = os.path.normpath(os.path.join(os.path.dirname(exe), os.readlink(exe)))
        root = os.path.dirname(os.path.dirname(exe))
        if os.path.realpath(root) == os.path.realpath(sys.base_prefix):
            paths.append(root)
    return [p for p in dict.fromkeys(paths) if not p.startswith("/usr")]


def _extra_read() -> list[str]:
    """SIDUS_SANDBOX_READ: more paths every worker may read, such as an SDK in /opt."""
    return [p for p in (env("SANDBOX_READ") or "").split(os.pathsep) if p and os.path.exists(p)]
