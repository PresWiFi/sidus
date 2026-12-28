"""Network limits (pm/netproxy.py): what the proxy lets through, who gets which exception, and that nothing else leads out.

The tests with `chain` run the whole command of a tab. In the "bwrap" variant that is the real sandbox, which needs user
namespaces: run them on the host, since a worker's sandbox has none. They use no internet and no Sidus data:
    /usr/local/sidus-test-venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_pm_netproxy.py"""
import asyncio
import contextlib
import http.server
import ipaddress
import os
import random
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from sidus.config import settings
from sidus.pm import adapters, db as pmdb, manager_box, netproxy, policy, runner as pmrunner, sandbox
from test_pm_manager_box import place  # noqa: F401
from test_pm_runner import env  # noqa: F401

OWN = [ipaddress.ip_network(n) for n in ("93.184.216.0/24", "2600:1f18:1:2::/64")]   # public, but this machine's
REFUSED = ["127.0.0.1", "127.8.8.8", "0.0.0.0", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
           "224.0.0.251", "239.1.1.1", "255.255.255.255", "240.0.0.1", "192.0.2.1", "93.184.216.7",
           "::1", "::", "fe80::1", "fe80::1%1", "fd00::1", "fc00::1", "ff02::1", "::ffff:10.0.0.1", "::ffff:8.8.8.8",
           "64:ff9b::a00:1", "2002:a00:1::1", "2001:0:a00:1::1", "2001:db8::1", "2600:1f18:1:2::9"]
PUBLIC = ["8.8.8.8", "93.184.217.7", "2606:4700:4700::1111", "2600:1f18:1:3::9"]


# ---------- which addresses ----------

@pytest.fixture
def net(monkeypatch):
    """names: what they resolve to. dialed: what the proxy connected to."""
    names, dialed = {}, []

    async def resolve(host, port):
        if host in names:
            return names[host]
        return [str(ipaddress.ip_address(host))]

    async def dial(address, port):
        dialed.append((address, port))
        raise OSError("not in a test")
    monkeypatch.setattr(netproxy, "resolve", resolve)
    monkeypatch.setattr(netproxy, "own_networks", lambda: OWN)
    monkeypatch.setattr(netproxy.asyncio, "open_connection", dial)
    return SimpleNamespace(names=names, dialed=dialed)


def ask(proxy, request: str) -> str:
    """The proxy's answer to a request."""
    async def go():
        a, b = socket.socketpair()
        ours = await asyncio.open_unix_connection(sock=a)
        theirs = await asyncio.open_unix_connection(sock=b)
        ours[1].write(request.encode())
        await proxy.handle(*theirs)
        out = await ours[0].read()
        ours[1].close()
        return out.decode()
    return asyncio.run(go())


def tunnel(proxy, target: str) -> int:
    return int(ask(proxy, f"CONNECT {target} HTTP/1.1\r\n\r\n").split()[1])


@pytest.mark.parametrize("address", REFUSED)
def test_not_public_is_refused_by_ip_and_by_name(net, address):
    proxy = netproxy.Proxy()
    net.names["innocent.example.com"] = [address]
    assert tunnel(proxy, netproxy.host_port(address, 443)) == 403
    assert tunnel(proxy, "innocent.example.com:443") == 403
    assert " 403 " in ask(proxy, "GET http://innocent.example.com/x HTTP/1.1\r\nHost: innocent.example.com\r\n\r\n")
    assert not net.dialed


@pytest.mark.parametrize("address", PUBLIC)
def test_public_is_dialed_by_the_address_that_was_checked(net, address):
    net.names["site.example.com"] = ["10.0.0.1", address]
    assert tunnel(netproxy.Proxy(), "site.example.com:443") == 502   # it was tried
    assert net.dialed == [(address, 443)]                             # never the name, never the private one


@pytest.mark.parametrize("name", ["localhost", "127.1", "2130706433", "0x7f000001", "LOCALHOST.", socket.gethostname()])
def test_other_ways_to_write_this_machine(name):
    """With the real resolver and the real list of this machine's subnets."""
    assert tunnel(netproxy.Proxy(), f"{name}:9") in (403, 502)
    with pytest.raises((netproxy.Refused, OSError)):
        asyncio.run(netproxy.Proxy().addresses(*netproxy.split(f"{name}:9")))


def test_this_machines_subnets_come_from_the_kernel():
    own = netproxy.own_networks()
    mine = [x.address.split("%")[0] for a in psutil.net_if_addrs().values() for x in a if x.family in (socket.AF_INET, socket.AF_INET6)]
    assert mine and all(any(ipaddress.ip_address(m) in n for n in own) for m in mine)


def test_nothing_goes_through_when_the_subnets_are_unknown(net, monkeypatch):
    monkeypatch.setattr(netproxy, "own_networks", lambda: (_ for _ in ()).throw(OSError("no netlink")))
    assert tunnel(netproxy.Proxy(), "8.8.8.8:443") == 502 and not net.dialed


def test_an_exception_is_one_host_and_port(net):
    net.names.update({"llm.lan": ["10.1.2.5"], "other.lan": ["10.1.2.5"]})
    proxy = netproxy.Proxy(["llm.lan:11434", "[::1]:7700"])
    for target in ("llm.lan:11434", "LLM.lan.:11434", "[::1]:7700"):
        assert tunnel(proxy, target) == 502, target
    assert net.dialed == [("10.1.2.5", 11434)] * 2 + [("::1", 7700)]
    for target in ("llm.lan:22", "other.lan:11434", "10.1.2.5:11434", "[::1]:7701", "127.0.0.1:7700"):
        assert tunnel(proxy, target) == 403, target


@pytest.mark.parametrize("request_line", ["CONNECT nowhere HTTP/1.1", "CONNECT a:b HTTP/1.1", "GET / HTTP/1.1", "x", "GET ftp://a/ HTTP/1.1",
                                          "CONNECT a\tb:1 HTTP/1.1", "CONNECT a:1/x HTTP/1.1", "GET http://[::1/ HTTP/1.1"])
def test_bad_requests(net, request_line):
    assert " 400 " in ask(netproxy.Proxy(), f"{request_line}\r\n\r\n") and not net.dialed


def test_the_log_has_each_host_once_and_cant_be_forged(net, tmp_path):
    net.names.update({"a.example.com": ["8.8.8.8"], "b.lan": ["10.0.0.1"]})
    net.names["odd.example.com"] = ["not-an-address"]
    with open(tmp_path / "log", "w+") as f:
        proxy = netproxy.Proxy(log=f)
        for target in ("a.example.com:443", "a.example.com:443", "b.lan:22", "x\nallowed:1", "odd.example.com:1"):
            tunnel(proxy, target)
        f.seek(0)
        lines = f.read().splitlines()
    assert [x.split(" ", 1)[1] for x in lines] == ["allowed a.example.com:443", "refused b.lan:22 (not a public address)",
                                                     "failed odd.example.com:1 (no address)"]


def test_a_full_log_says_so_and_still_has_what_is_allowed(net, tmp_path, monkeypatch):
    monkeypatch.setattr(netproxy, "LOG_LINES", 2)
    net.names.update({"a.example.com": ["8.8.8.8"], "b.lan": ["10.0.0.1"]})
    with open(tmp_path / "log", "w+") as f:
        proxy = netproxy.Proxy(log=f)
        for target in ("b.lan:1", "b.lan:2", "b.lan:3", "a.example.com:443", "a.example.com:443", "a.example.com:80"):
            tunnel(proxy, target)
        f.seek(0)
        lines = [x.split(" ", 1)[1] for x in f.read().splitlines()]
    assert lines == ["refused b.lan:1 (not a public address)", "refused b.lan:2 (not a public address)",
                     "log full: from here on only allowed connections are written",
                     "allowed a.example.com:443", "allowed a.example.com:80"]


# ---------- the box ----------

@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    monkeypatch.setattr(sandbox, "_ok", True)
    monkeypatch.setattr(sandbox, "_net_ok", True)


@pytest.fixture
def lab(on, tmp_path, monkeypatch):
    """A database and a homelab key whose `ssh cc` goes to 10.0.0.9:2222."""
    key = tmp_path / "lab-ssh"
    key.mkdir()
    (key / "config").write_text("Host cc\n  HostName 10.0.0.9\n  Port 2222\n")
    monkeypatch.setattr(settings, "homelab_ssh", key)
    monkeypatch.setattr(settings, "homelab_full_ssh", tmp_path / "none")
    return pmdb.DB(tmp_path / "pm.db")


def job(d, tmp_path, agent="engineer", **fields):
    t = d.create_task("T", "t", agent, "/usr", **fields)
    return pmrunner.job(t, d.agent(agent), d, tmp_path / "agents", tmp_path / "data")


def test_off_changes_nothing(lab, tmp_path):
    assert policy.get_settings(lab)["network_limits"] is False
    j = job(lab, tmp_path)
    off, text = j.box.args(), j.box.prefix()
    assert j.box.net is None and j.box.with_proxy("x") == "x" and "netproxy" not in text and "proxy" not in j.prompt
    assert "--unshare-net" not in off and "sidus-net" not in text and text.endswith(" --")
    n = len(sandbox.NAMESPACES)
    assert off[1:n + 4] == [*sandbox.NAMESPACES, "--ro-bind", "/usr", "/usr"]
    assert j.mcp["env"]["SIDUS_URL"] == pmrunner.sidus_url()
    sandbox.limit_network(j.box, pmrunner.sidus_url())   # on adds these, and nothing else differs
    assert j.box.args() == [*off[:n + 1], "--unshare-net", *off[n + 1:-2],
                            "--ro-bind", str(j.box.state / "net.sock"), "/run/sidus-net.sock",
                            "--ro-bind", str(j.box.state / "netproxy.py"), "/run/sidus-netproxy.py",
                            "--ro-bind", str(j.box.state / "net-ssh-config"), "/etc/ssh/ssh_config", *off[-2:]]


def test_exceptions_only_where_stated(lab, tmp_path, monkeypatch):
    d, sidus = lab, f"127.0.0.1:{settings.port}"
    policy.set_settings(d, {"network_limits": True})
    j = job(d, tmp_path)
    assert j.box.net.allow == [sidus] and j.box.net.forward == {settings.port: sidus}
    assert j.mcp["env"]["SIDUS_URL"] == f"http://{sidus}" and pmrunner.NETWORK in j.prompt
    assert job(d, tmp_path, homelab=True).box.net.allow == [sidus, "10.0.0.9:2222"]
    url = {"url": "http://10.0.0.7:11434"}
    monkeypatch.setattr(adapters.get("local"), "server", lambda agent: url, raising=False)
    d.x("UPDATE agents SET adapter='local', model='m', server='1' WHERE id='refactorer'")
    assert job(d, tmp_path, "refactorer").box.net.allow == [sidus, "10.0.0.7:11434"]
    url["url"] = "http://localhost:11434"   # clients skip the proxy for this one, so its port is there in the box
    assert job(d, tmp_path, "refactorer").box.net.forward == {settings.port: sidus, 11434: "localhost:11434"}
    assert job(d, tmp_path).box.net.allow == [sidus]


def test_no_limits_no_start(lab, tmp_path, monkeypatch):
    policy.set_settings(lab, {"network_limits": True})
    monkeypatch.setattr(sandbox, "_net_ok", False)
    monkeypatch.setenv("SIDUS_BWRAP", "/no/such/bwrap")
    with pytest.raises(ValueError, match="network limits can't be applied"):
        job(lab, tmp_path)
    monkeypatch.setenv("SIDUS_SANDBOX", "off")
    with pytest.raises(ValueError, match="need the worker sandbox"):
        job(lab, tmp_path)
    policy.set_settings(lab, {"network_limits": False})
    with pytest.raises(ValueError, match="can't be turned on"):
        policy.set_settings(lab, {"network_limits": True})


def test_the_manager_reaches_sidus_only(place, monkeypatch):
    d, r, fake, notes, home, ws, data = place
    monkeypatch.setattr(sandbox, "_net_ok", True)
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    was = pmrunner.pm_session_kwargs(d, r.base)["box"]
    tab = {"launch": {"box": str(was.state)}}
    assert was.net is None and not manager_box.stale(d, tab, time.time())
    policy.set_settings(d, {"network_limits": True})
    assert "network limits were turned on" in manager_box.stale(d, tab, time.time())
    box = pmrunner.pm_session_kwargs(d, r.base)["box"]
    assert box.net.allow == [f"127.0.0.1:{settings.port}"] and "--unshare-net" in box.args()
    assert not manager_box.stale(d, tab, time.time())


def test_an_operator_keeps_the_network(on, tmp_path):
    assert sandbox.Host(tmp_path, "/", tmp_path).with_proxy("x") == "x"


# ---------- the whole command of a tab ----------

STAND_IN = '#!/bin/bash\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n'
# A network namespace and nothing else of the sandbox. Works in a worker's sandbox too, where bubblewrap doesn't.
NET_ONLY = f"""#!{sys.executable} -I
import fcntl, os, socket, struct, sys
os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
with socket.socket() as s:
    fcntl.ioctl(s, 0x8914, struct.pack("16sH14x", b"lo", 1))   # up, as bubblewrap does
args = sys.argv[sys.argv.index("--") + 1:]
os.execvp(args[0], args)
"""


@pytest.fixture(params=["bwrap", "net-only", "stand-in"])
def chain(request, tmp_path, monkeypatch):
    """A box with the proxy, and a server outside it as Sidus. "net-only" puts NET_ONLY in bwrap's place. "stand-in" runs
    the command without any sandbox: it shows that the parts work together, not that there is no other way out."""
    monkeypatch.setenv("SIDUS_SANDBOX", "on")
    monkeypatch.setattr(sandbox, "_ok", False)
    monkeypatch.setattr(sandbox, "_net_ok", False)
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir(), state.mkdir()
    box = sandbox.Box(home, "/", state)
    # The package is a copy, so that a test can delete it as a deploy does.
    source = tmp_path / "root" / "sidus" / "pm" / "netproxy.py"
    source.parent.mkdir(parents=True)
    shutil.copy(netproxy.__file__, source)
    monkeypatch.setattr(sandbox, "SIDUS_ROOT", tmp_path / "root")
    monkeypatch.setattr(netproxy, "__file__", str(source))
    if request.param != "bwrap":
        fake = tmp_path / "bwrap"
        fake.write_text(STAND_IN if request.param == "stand-in" else NET_ONLY)
        fake.chmod(0o755)
        if request.param == "net-only" and (r := subprocess.run([fake, "--", "true"], capture_output=True, text=True)).returncode:
            pytest.skip(f"no network namespaces here: {r.stderr[-200:]}")
        source.write_text(source.read_text().replace('"/run/sidus-net.sock"', repr(str(box.net_socket))))
        monkeypatch.setattr(netproxy, "SCRIPT", str(box.net_script))
        monkeypatch.setenv("SIDUS_BWRAP", str(fake))
        monkeypatch.setattr(sandbox, "_net_ok", True)
        box.env["HOME"] = str(home)   # as mounted in the real one
    elif why := sandbox.broken(net=True):
        pytest.skip(why)

    class Web(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"sidus-here\n")

        def log_message(self, *a):
            pass
    web = listen_on_two(Web)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    at = f"127.0.0.2:{web.server_port}"
    url = sandbox.limit_network(box, f"http://{at}")
    yield SimpleNamespace(box=box, at=at, url=url, home=home, real=request.param == "bwrap", cut=request.param != "stand-in", name=str(box.net_socket))
    for p in proxies(str(box.net_socket)):
        p.kill()
    for p in proxies(str(box.net_script), "forward"):   # only the real sandbox ends these with the command
        p.parent().kill()   # the shell that would start it again
        p.kill()
    web.shutdown()


def listen_on_two(handler) -> http.server.ThreadingHTTPServer:
    """A server on 127.0.0.2 whose port is free on 127.0.0.1 too, where "stand-in" has no namespace of its own to listen
    in. Below the range the kernel hands out by itself, so that no other socket takes it before the box does."""
    for port in random.sample(range(20000, 32000), 100):
        try:
            with socket.socket() as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", port))
            return http.server.ThreadingHTTPServer(("127.0.0.2", port), handler)
        except OSError:
            pass
    raise OSError("no port free on both addresses")


def proxies(sock: str, part: str = "serve") -> list:
    out = []
    for p in psutil.process_iter():
        try:
            if part in p.cmdline() and sock in p.cmdline():
                out.append(p)
        except psutil.Error:
            pass
    return out


def tab(c, script: str) -> str:
    return c.box.with_proxy(f"{c.box.prefix()} bash -c {shlex.quote(script)}")


def run(c, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", tab(c, script)], capture_output=True, text=True, timeout=30, env={**os.environ, "TERM": "xterm"})


def wait(fn, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := fn():
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_only_the_proxy_leads_out(chain):
    r = run(chain, f"""
        echo "sidus: $(curl -s {chain.url})"
        echo "by-proxy: $(curl -s --noproxy '' http://{chain.at})"
        echo "refused: $(curl -s --noproxy '' http://127.0.0.2:1/)"
        curl -s -w 'tunnel: %{{http_connect}}' https://10.255.255.1/ || echo " failed"
        {sys.executable} -I {netproxy.SCRIPT} connect 10.255.255.1 22 </dev/null || echo "ssh: $?"
        curl -s --noproxy '*' --max-time 3 http://{chain.at} && echo DIRECT
        exit 7""")
    out = r.stdout
    assert "sidus: sidus-here" in out and "by-proxy: sidus-here" in out, (out, r.stderr)
    assert "refused: Sidus: 127.0.0.2:1 is blocked" in out and "tunnel: 403 failed" in out and "ssh: 1" in out, out   # not curl's exit code: 56 up to 8.14 at least, 7 in 8.18
    assert "10.255.255.1:22 is blocked" in r.stderr and "Terminated" not in r.stderr
    assert r.returncode == 7 and not proxies(chain.name)   # the command's own exit code, and the proxy ends with it
    assert ("DIRECT" in out) != chain.cut                   # only with a network namespace is there no other way
    log = chain.box.net.log.read_text()
    assert f"allowed {chain.at}" in log and "refused 10.255.255.1:443" in log and "Traceback" not in log


def test_the_real_box_has_only_a_loopback(chain):
    if not chain.real:
        pytest.skip("needs the real sandbox")
    lan = [x.address for n, a in psutil.net_if_addrs().items() for x in a if x.family == socket.AF_INET and n != "lo"]
    host = socket.create_server(("0.0.0.0", 0))
    port = host.getsockname()[1]
    tries = "; ".join(f"curl -s --noproxy '*' --max-time 3 http://{a}:{port}; echo code=$?" for a in ["127.0.0.1", *lan])
    out = run(chain, f"ls -m /run; {tries}; getent hosts example.com || echo NO-DNS").stdout
    host.close()
    assert sorted(out.splitlines()[0].split(", ")) == ["sidus-net.sock", "sidus-netproxy.py"] and out.count("code=7") == len(lan) + 1 and "NO-DNS" in out, out


def test_ssh_in_the_real_box_goes_through_the_proxy(chain):
    if not chain.real:
        pytest.skip("needs the real sandbox")
    cc = socket.create_server(("127.0.0.3", 0))
    cc.settimeout(20)
    port = cc.getsockname()[1]
    (chain.home / ".ssh").mkdir(mode=0o700)
    config = chain.home / ".ssh" / "config"
    config.write_text(f"Host cc\n  HostName 127.0.0.3\n  Port {port}\n")
    config.chmod(0o600)
    assert sandbox.ssh_host(config, "cc") == f"127.0.0.3:{port}"
    r = run(chain, "ssh -o BatchMode=yes cc true")
    assert "is blocked by the network limits" in r.stderr, r.stderr   # a task that isn't a homelab task
    sandbox.limit_network(chain.box, f"http://{chain.at}", hosts=[sandbox.ssh_host(config, "cc")])
    p = subprocess.Popen(["bash", "-c", tab(chain, "ssh -o BatchMode=yes cc true")], env={**os.environ, "TERM": "xterm"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        c, _ = cc.accept()
        assert c.recv(8) == b"SSH-2.0-"
        c.close()
    finally:
        cc.close()
        p.wait(20)


def test_a_killed_forwarder_comes_back(chain):
    if not chain.real:
        pytest.skip("needs its own process list: it kills every python it sees")
    out = run(chain, f"pkill -9 -f '[p]ython' && echo killed; sleep 2.5; curl -s {chain.url}").stdout
    assert "killed" in out and "sidus-here" in out


def test_a_deploy_leaves_a_running_box_its_proxy(chain, tmp_path):
    """The package folder is deleted after the box starts: ssh's ProxyCommand and a new forwarder still work."""
    command = chain.box.net_ssh.read_text().split("ProxyCommand ")[1].strip().replace("%h %p", chain.at.replace(":", " "))
    script = f"""touch ~/up; while [ ! -e ~/go ]; do sleep 0.05; done
        printf 'GET / HTTP/1.0\\r\\n\\r\\n' | {command}
        curl -s --retry 20 --retry-delay 1 --retry-all-errors {chain.url}"""
    p = subprocess.Popen(["bash", "-c", tab(chain, script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env={**os.environ, "TERM": "xterm"}, start_new_session=True)

    def forwarders():   # this box's only: others on the host run the same path
        mine = {x.pid for x in psutil.Process(p.pid).children(recursive=True)}
        return [x for x in proxies(netproxy.SCRIPT, "forward") if x.pid in mine]
    try:
        wait((chain.home / "up").exists)
        old = wait(forwarders)[0]
        shutil.rmtree(sandbox.SIDUS_ROOT / "sidus")
        old.kill()
        wait(lambda: [x for x in forwarders() if x.pid != old.pid])
        (chain.home / "go").touch()
        out, err = p.communicate(timeout=60)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
    assert out.count("sidus-here") == 2, (out, err)


def test_a_model_server_on_ipv6_loopback_is_reachable(chain):
    class V6(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6

    class Model(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"model-here\n")

        def log_message(self, *a):
            pass
    try:
        server = V6(("::1", 0), Model)
    except OSError as e:
        pytest.skip(f"no IPv6 loopback: {e}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = at = server.server_port
    try:
        sandbox.limit_network(chain.box, servers=[f"http://[::1]:{port}"])
        assert chain.box.net.forward == {port: f"[::1]:{port}"}
        if not chain.cut:   # no network of its own: the server has the port already
            with socket.socket(socket.AF_INET6) as s:
                s.bind(("::1", 0))
                at = s.getsockname()[1]
            chain.box.net.forward = {at: f"[::1]:{port}"}
        r = run(chain, f"curl -sg http://[::1]:{at}/")
    finally:
        server.shutdown()
    assert r.stdout == "model-here\n", (r.stdout, r.stderr)


def by_systemd(command, tmp_path):
    """As Sidus runs: a service with KillMode=process."""
    if os.geteuid() or not os.path.isdir("/run/systemd/system"):
        pytest.skip("needs root and systemd")
    unit = f"sidus-net-test-{time.time_ns()}"
    subprocess.run(["systemd-run", "--quiet", "--collect", f"--unit={unit}", "--property=KillMode=process", *command], check=True)
    return lambda: subprocess.run(["systemctl", "stop", unit], check=True, timeout=30)


def by_hand(command, tmp_path):
    p = subprocess.Popen(command, start_new_session=True)

    def stop():
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
    return stop


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux isn't installed")
@pytest.mark.parametrize("service", [by_systemd, by_hand])
def test_a_restart_leaves_the_proxy_and_a_dead_proxy_means_no_network(chain, tmp_path, service):
    script, sock, seen = tmp_path / "tab.sh", tmp_path / "t.sock", chain.home / "seen"
    script.write_text(tab(chain, f"while :; do curl -s --max-time 3 {chain.url} >> ~/seen || echo none >> ~/seen; sleep 0.1; done"))
    starts = f"tmux -S {sock} -f /dev/null new-session -d 'bash {script}'; exec sleep 600"

    def then(word):
        """Wait for a few more lines from the box; they all have to be this word."""
        n = len(seen.read_text().splitlines()) + 1   # one may be under way
        wait(lambda: len(seen.read_text().splitlines()) >= n + 4)
        assert set(seen.read_text().splitlines()[n:]) == {word}
    stop = service(["bash", "-c", starts], tmp_path)
    try:
        wait(lambda: seen.exists() and "sidus-here" in seen.read_text())
        before = [p.pid for p in proxies(chain.name)]
        stop()
        stop = None
        then("sidus-here")
        assert len(before) == 1 and [p.pid for p in proxies(chain.name)] == before
        os.kill(before[0], signal.SIGKILL)
        then("none")
        time.sleep(1)
        assert not proxies(chain.name)   # nothing starts another one
        then("none")
    finally:
        if stop:
            stop()
        subprocess.run(["tmux", "-S", str(sock), "kill-server"], capture_output=True)


def test_a_box_doesnt_start_without_the_proxy(chain, monkeypatch):
    """Its socket is missing, so bubblewrap has nothing to mount."""
    chain.box.net.log = chain.home   # a folder: the proxy can't open its log
    r = run(chain, "echo STARTED")
    assert not chain.box.net_socket.exists() and not proxies(chain.name)
    if chain.real:
        assert r.returncode and "STARTED" not in r.stdout


def test_the_proxy_ends_with_its_shell(chain):
    p = subprocess.Popen(["bash", "-c", tab(chain, "sleep 60")], start_new_session=True, env={**os.environ, "TERM": "xterm"})
    wait(lambda: chain.box.net_socket.exists() and proxies(chain.name))
    under = psutil.Process(p.pid).children(recursive=True)
    p.kill()
    p.wait()
    wait(lambda: not proxies(chain.name))
    for x in under:
        with contextlib.suppress(psutil.Error):
            x.kill()


def test_test_runs_get_no_exceptions(on, tmp_path, monkeypatch):
    """In a run of the test command, with a stand-in for bwrap that records its arguments."""
    seen = tmp_path / "seen"
    fake = tmp_path / "bwrap"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("SIDUS_BWRAP", str(fake))
    monkeypatch.setattr(policy.worktrees, "common_dir", lambda t: "/usr")
    monkeypatch.setattr(policy.worktrees, "git", lambda *a, **kw: "")
    d = pmdb.DB(tmp_path / "pm.db")
    r = SimpleNamespace(d=d, data_dir=tmp_path / "data", halt=threading.Event())
    boxes, real = [], sandbox.limit_network
    monkeypatch.setattr(sandbox, "limit_network", lambda box, *a, **kw: boxes.append(box) or real(box, *a, **kw))

    def go():
        return policy._sandboxed(r, {"id": 5, "repo": "/usr"}, "true", tmp_path / "data" / "checks" / "5", lambda tree: tree.mkdir())
    assert go()[0] == "passed" and "--unshare-net" not in seen.read_text() and not boxes
    policy.set_settings(d, {"network_limits": True})
    assert go()[0] == "passed" and "--unshare-net" in seen.read_text()
    assert boxes[0].net.allow == [] and boxes[0].net.forward == {}
    assert boxes[0].net.log == (tmp_path / "data").resolve() / "pm/tasks/task-5/net.log" and boxes[0].net.log.exists()
