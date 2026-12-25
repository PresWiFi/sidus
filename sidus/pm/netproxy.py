"""The only way out of a sandbox with network limits (docs/security.md). Standard library only, run as a script:

  serve    outside the sandbox, one per tab, started by the tab's shell: an HTTP proxy on a Unix socket. It resolves
           names itself, connects only to public addresses and the exceptions it was started with, and logs host names.
  inside   in the sandbox, which has no network of its own: offers the proxy on 127.0.0.1, then becomes the command.
  forward  what `inside` leaves running: passes connections on to the socket.
  connect  ssh's ProxyCommand in the sandbox.

Sidus isn't involved once a tab runs, so restarting it changes nothing. If the proxy ends, nothing replaces it."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import encodings.idna  # noqa: F401 - looked up by name on first use; a deploy may have replaced the venv by then
import ipaddress
import json
import os
import signal
import socket
import struct
import sys
import threading
import time
from urllib.parse import urlsplit

SOCKET = "/run/sidus-net.sock"   # where the sandbox finds it
SCRIPT = "/run/sidus-netproxy.py"   # and this file, a copy: a deploy empties the package folder a running box holds
HEAD_MAX, HEAD_WAIT, CONNECT_WAIT = 64 * 1024, 30, 15
CONNECTIONS = 512                # at once, per tab
LOG_LINES = 5000                 # different destinations written to the log, per start
HOST_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.-_:%")


class Refused(Exception):
    """The proxy doesn't connect there."""


def host_port(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def split(target: str, default: int | None = None) -> tuple[str, int]:
    """"host:port" or "[v6]:port", normalized for comparing. ValueError if it is neither."""
    if any(c <= " " for c in target):   # urlsplit drops some of these
        raise ValueError("not a host and port")
    u = urlsplit(f"//{target}")
    port = u.port or default
    host = (u.hostname or "").rstrip(".")
    if not host or not port or u.path or u.query or u.fragment:
        raise ValueError("not a host and port")
    if not host.isascii():
        host = host.encode("idna").decode()
    if len(host) > 253 or not set(host) <= HOST_CHARS:
        raise ValueError("not a host name")
    return host, port


# ---------- which addresses ----------

V6_PUBLIC = ipaddress.ip_network("2000::/3")     # leaves out mapped IPv4, NAT64, link-local, unique local, multicast
V6_TUNNELS = [ipaddress.ip_network(n) for n in ("2001::/32", "2002::/16")]   # Teredo and 6to4 wrap an IPv4 address


def public(ip) -> bool:
    if ip.version == 6:
        return ip in V6_PUBLIC and ip.is_global and not any(ip in n for n in V6_TUNNELS)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def own_networks() -> list:
    """The subnets of this machine's interfaces, asked from the kernel (RTM_GETADDR). Some have public addresses."""
    out = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as s:
        s.settimeout(5)
        s.bind((0, 0))
        s.send(struct.pack("=IHHIIBBBBI", 24, 22, 0x301, 1, 0, 0, 0, 0, 0, 0))   # REQUEST | DUMP, any family
        while True:
            data = s.recv(1 << 18)
            while data:
                size, kind = struct.unpack_from("=IH", data)
                body, data = data[16:size], data[(size + 3) & ~3:]
                if kind == 3:      # DONE
                    return out
                if kind == 2:      # ERROR
                    raise OSError("the kernel didn't list this machine's addresses")
                if kind != 20:     # NEWADDR
                    continue
                bits, attrs = body[1], body[8:]
                while len(attrs) >= 4:
                    n, what = struct.unpack_from("=HH", attrs)
                    if n < 4:
                        break
                    if what in (1, 2):   # the address, and the local one where that is the other end of a link
                        out.append(ipaddress.ip_network((attrs[4:n], bits), strict=False))
                    attrs = attrs[(n + 3) & ~3:]


async def resolve(host: str, port: int) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(x[4][0] for x in found))


class Proxy:
    def __init__(self, allow=(), log=None):
        self.allow = {split(a) for a in allow}
        self.log, self.seen, self.open = log, set(), 0

    def note(self, what: str, host: str, port: int, why: str = "") -> None:
        """Once per destination. `host` has only HOST_CHARS, so it can't forge a line. After LOG_LINES of them only the
        allowed ones are still written, so filling the log doesn't hide where a worker then goes."""
        if not self.log or (what, host, port) in self.seen or (what != "allowed" and len(self.seen) >= LOG_LINES):
            return
        self.seen.add((what, host, port))
        self.write(f"{what} {host_port(host, port)}{f' ({why})' if why else ''}")
        if len(self.seen) == LOG_LINES:
            self.write("log full: from here on only allowed connections are written")

    def write(self, line: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {line}\n")
            self.log.flush()

    async def addresses(self, host: str, port: int) -> list[str]:
        """What to connect to for this destination: addresses and never the name, which could resolve to another one
        the next time."""
        found = await asyncio.wait_for(resolve(host, port), CONNECT_WAIT)
        if (host, port) in self.allow:
            return found
        own = own_networks()
        good = [a for a in found if public(ip := ipaddress.ip_address(a)) and not any(ip in n for n in own)]
        if not good:
            raise Refused("not a public address")
        return good

    async def connect(self, host: str, port: int):
        try:
            found = await self.addresses(host, port)
        except Refused as e:
            self.note("refused", host, port, str(e))
            raise
        except (OSError, ValueError, asyncio.TimeoutError):   # looking a name up already tells its DNS server
            self.note("failed", host, port, "no address")
            raise
        self.note("allowed", host, port)
        error: Exception = OSError("no address")
        for address in found:
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_WAIT)
            except (OSError, asyncio.TimeoutError) as e:
                error = e
        raise error

    async def handle(self, reader, writer) -> None:
        self.open += 1
        try:
            if self.open > CONNECTIONS:
                return await _say(writer, "503 Service Unavailable", "too many connections at once")
            await self._handle(reader, writer)
        except (OSError, EOFError, asyncio.TimeoutError, asyncio.LimitOverrunError):
            pass
        finally:
            self.open -= 1
            writer.close()

    async def _handle(self, reader, writer) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_WAIT)
        first, *lines = head[:-4].decode("latin-1").split("\r\n")
        try:
            method, target, version = first.split(" ")
            if method == "CONNECT":
                host, port = split(target)
            else:
                url = urlsplit(target)
                if url.scheme.lower() != "http":
                    raise ValueError("not an http:// address")
                host, port = split(url.netloc.rpartition("@")[2], 80)
        except ValueError as e:   # UnicodeError too
            return await _say(writer, "400 Bad Request", f"bad request: {e}")
        try:
            far_reader, far_writer = await self.connect(host, port)
        except Refused as e:
            return await _say(writer, "403 Forbidden", f"{host_port(host, port)} is blocked by the network limits: {e}")
        except (OSError, UnicodeError, ValueError, asyncio.TimeoutError) as e:
            return await _say(writer, "502 Bad Gateway", f"can't reach {host_port(host, port)}: {e or type(e).__name__}")
        try:
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:   # one request per connection: the next one may be for another host
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                keep = [x for x in lines if x.split(":")[0].strip().lower() not in
                        ("connection", "proxy-connection", "proxy-authorization", "keep-alive")]
                far_writer.write("\r\n".join([f"{method} {path} {version}", *keep, "Connection: close", "", ""]).encode("latin-1"))
            await pipe(reader, writer, far_reader, far_writer)
        finally:
            far_writer.close()


async def _say(writer, status: str, text: str) -> None:
    body = f"Sidus: {text}\n".encode()
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                 f"Connection: close\r\n\r\n".encode() + body)
    await writer.drain()


async def pipe(reader, writer, far_reader, far_writer) -> None:
    """Both ways until both ends are done. No time limit: a model can think for minutes before it answers."""
    async def one(src, dst) -> None:
        while data := await src.read(1 << 16):
            dst.write(data)
            await dst.drain()
        if dst.can_write_eof():
            dst.write_eof()
    both = [asyncio.ensure_future(one(reader, far_writer)), asyncio.ensure_future(one(far_reader, writer))]
    try:
        await asyncio.gather(*both)
    finally:
        for t in both:
            t.cancel()


# ---------- outside ----------

def _tied_to_parent(parent: int) -> None:
    """End when the tab's shell does, also when that is killed."""
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    if os.getppid() != parent:
        sys.exit(1)


async def _serve(path: str, proxy: Proxy) -> None:
    folder, name = os.path.split(os.path.abspath(path))
    os.chdir(folder)   # a socket's path can't be longer than about 100 characters
    for old in (name, f".{name}"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(old)
    server = await asyncio.start_unix_server(proxy.handle, f".{name}", limit=HEAD_MAX)
    os.chmod(f".{name}", 0o600)
    os.rename(f".{name}", name)   # once it is there, it answers
    async with server:
        await server.serve_forever()


def serve(a) -> None:
    for s in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP):   # keys pressed in the tab
        signal.signal(s, signal.SIG_IGN)
    _tied_to_parent(a.parent)
    with open(a.log, "a", encoding="utf-8") as log:
        asyncio.run(_serve(a.socket, Proxy(a.allow, log)))


# ---------- in the sandbox ----------

# As the relay in runner.py: a shell starts the forwarder again if a worker's `pkill python` hits it, and neither the
# program nor the module is named in the shell's arguments.
LOOP = ('while :; do "$SIDUS_NET_PYTHON" -I "$SIDUS_NET_SCRIPT" forward; s=$?; '
        '[ "$s" -gt 128 ] || exit "$s"; sleep 1; done')


def inside(a) -> None:
    """Listen first, so the command finds the proxy from its first moment."""
    held: dict[int, str] = {}   # file descriptor -> where it leads, "" for the proxy itself

    def listen(port: int, target: str, address: str = "127.0.0.1") -> int:
        s = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((address, port))
        s.listen(128)
        fd = s.detach()
        os.set_inheritable(fd, True)
        held[fd] = target
        return fd

    for x in a.forward:   # PORT=HOST:PORT
        port, _, target = x.partition("=")
        listen(int(port), target)
        if split(target)[0] == "::1":   # its clients connect to ::1
            with contextlib.suppress(OSError):   # no IPv6 here
                listen(int(port), target, "::1")
    main = socket.socket(fileno=os.dup(listen(0, "")))
    proxy = f"http://127.0.0.1:{main.getsockname()[1]}"
    main.close()
    if os.fork() == 0:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.execve("/bin/sh", ["sh", "-c", LOOP], {"PATH": os.environ.get("PATH", os.defpath), "SIDUS_NET_PYTHON": sys.executable,
                                                 "SIDUS_NET_SCRIPT": os.path.abspath(__file__), "SIDUS_NET_HELD": json.dumps(held)})
    for fd in held:
        os.close(fd)
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        os.environ[name] = os.environ[name.upper()] = proxy
    os.environ["no_proxy"] = os.environ["NO_PROXY"] = "localhost,127.0.0.1,::1"
    os.environ["NODE_USE_ENV_PROXY"] = "1"   # for Node's own fetch
    os.execvp(a.command[0], a.command)


async def _forward(held: dict[int, str]) -> None:
    async def handle(target: str, reader, writer) -> None:
        far_writer = None
        try:
            far_reader, far_writer = await asyncio.open_unix_connection(SOCKET, limit=HEAD_MAX)
            if target:
                far_writer.write(_ask(target))
                if b" 200 " not in (await far_reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]:
                    return
            await pipe(reader, writer, far_reader, far_writer)
        except (OSError, EOFError, asyncio.LimitOverrunError):
            pass   # the proxy is gone: so is the network
        finally:
            for w in (writer, far_writer):
                if w:
                    w.close()

    servers = [await asyncio.start_server(lambda r, w, t=target: handle(t, r, w), sock=socket.socket(fileno=int(fd)))
               for fd, target in held.items()]
    await asyncio.gather(*(s.serve_forever() for s in servers))


def _ask(target: str) -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()


def connect(a) -> int:
    s = socket.socket(socket.AF_UNIX)
    s.connect(SOCKET)
    s.sendall(_ask(host_port(a.host, a.port)))
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        if not (c := s.recv(1)):   # byte by byte: what follows belongs to ssh
            return 1
        head += c
    if b" 200 " not in head.split(b"\r\n")[0]:
        with s.makefile("rb") as f:
            sys.stderr.write(f.read(4096).decode(errors="replace"))
        return 1

    def send() -> None:
        with contextlib.suppress(OSError):
            while data := os.read(0, 1 << 16):
                s.sendall(data)
            s.shutdown(socket.SHUT_WR)
    threading.Thread(target=send, daemon=True).start()
    with contextlib.suppress(OSError):
        while data := s.recv(1 << 16):
            while data:
                data = data[os.write(1, data):]
    return 0


def main() -> int | None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="do", required=True)
    x = sub.add_parser("serve")
    x.add_argument("--socket", required=True)
    x.add_argument("--log", required=True)
    x.add_argument("--parent", type=int, required=True)
    x.add_argument("--allow", action="append", default=[])
    x = sub.add_parser("inside")
    x.add_argument("--forward", action="append", default=[])
    x.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("forward")
    x = sub.add_parser("connect")
    x.add_argument("host")
    x.add_argument("port", type=int)
    a = p.parse_args()
    if a.do == "forward":
        asyncio.run(_forward(json.loads(os.environ["SIDUS_NET_HELD"])))
        return 0
    if a.do == "inside" and a.command[:1] == ["--"]:
        a.command = a.command[1:]
    return {"serve": serve, "inside": inside, "connect": connect}[a.do](a)


if __name__ == "__main__":
    sys.exit(main())
