"""Whose X-Forwarded-* headers count: only those of the proxies in SIDUS_TRUSTED_PROXIES."""
import asyncio
import socket

import pytest
from conftest import connecting_from
from fastapi.testclient import TestClient

from sidus import app as sidus_app, auth, proxies
from sidus.config import Settings

PROXY, STRANGER = "172.18.0.5", "198.51.100.7"
LOGIN = {"username": "admin", "password": "wrong"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    auth._attempts.clear()
    getattr(auth, "_proxied", []).clear()
    monkeypatch.setattr(proxies, "trusted", proxies.Trusted([PROXY]))

    async def no_wait(_):
        pass
    monkeypatch.setattr(sidus_app.asyncio, "sleep", no_wait)
    yield
    auth._attempts.clear()
    getattr(auth, "_proxied", []).clear()


def peer(host, signed_in=False):
    c = TestClient(connecting_from(host), headers={"X-Sidus": "1"})
    if signed_in:
        c.cookies.set(auth.COOKIE, auth.make_token())
    return c


def test_a_forged_address_does_not_get_past_the_rate_limit():
    c = peer(STRANGER)
    codes = [c.post("/api/login", json=LOGIN, headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code for i in range(11)]
    assert codes == [401] * 10 + [429] and set(auth._attempts) == {STRANGER}


def test_a_configured_proxy_says_who_the_client_is():
    c = peer(PROXY)
    codes = [c.post("/api/login", json=LOGIN, headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code for i in range(11)]
    assert codes == [401] * 11 and len(auth._attempts) == 11


@pytest.mark.parametrize("given, counted", [
    ("1.1.1.1, 203.0.113.9", "203.0.113.9"),              # the client sent 1.1.1.1 itself
    (f"1.1.1.1, 203.0.113.9, {PROXY}", "203.0.113.9"),    # through two of our proxies
    ("203.0.113.9:4711", "203.0.113.9"), ("[2001:db8::9]:4711", "2001:db8::9"), ("", PROXY)])
def test_counted_address(given, counted):
    peer(PROXY).post("/api/login", json=LOGIN, headers={"X-Forwarded-For": given})
    assert set(auth._attempts) == {counted}


def test_repeated_headers_are_one_list():
    peer(PROXY).post("/api/login", json=LOGIN, headers=[("X-Forwarded-For", "1.1.1.1"), ("X-Forwarded-For", "203.0.113.9")])
    assert set(auth._attempts) == {"203.0.113.9"}


@pytest.mark.parametrize("host, secure", [(PROXY, True), (STRANGER, False)])
def test_https_and_host_only_from_the_proxy(host, secure, monkeypatch):
    monkeypatch.setattr(auth, "check_login", lambda *a: True)
    headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "sidus.example"}
    r = peer(host).post("/api/login", json=LOGIN, headers=headers)
    assert r.status_code == 200 and ("secure" in r.headers["set-cookie"].lower()) is secure
    origin = peer(host, signed_in=True).get("/api/oidc", headers=headers).json()["current_origin"]
    assert origin == ("https://sidus.example" if secure else "http://testserver")


def seen(host, scope_type="http"):
    got = {}

    async def inner(scope, receive, send):
        got.update(scope)
    scope = {"type": scope_type, "scheme": "ws" if scope_type == "websocket" else "http", "client": (host, 1),
             "headers": [(b"x-forwarded-for", b"203.0.113.9"), (b"x-forwarded-proto", b"https")]}
    asyncio.run(proxies.ProxyHeaders(inner)(scope, None, None))
    return got


def test_websockets_too():
    got = seen(PROXY, "websocket")
    assert (got["scheme"], got["client"][0]) == ("wss", "203.0.113.9")
    got = seen(STRANGER, "websocket")
    assert (got["scheme"], got["client"][0], got["headers"]) == ("ws", STRANGER, [])


def test_a_container_name_is_looked_up_again(monkeypatch):
    names = {"tailscale": "172.18.0.8"}

    def lookup(name, *a, **kw):
        if name not in names:
            raise socket.gaierror
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (names[name], 0))]
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    t = proxies.Trusted(["tailscale", "gone"])
    monkeypatch.setattr(proxies, "trusted", t)
    assert seen("172.18.0.8")["scheme"] == "https" and seen("172.18.0.9")["scheme"] == "http"
    names["tailscale"] = "172.18.0.9"
    t._until = 0
    assert seen("172.18.0.8")["scheme"] == "http" and seen("172.18.0.9")["scheme"] == "https"


@pytest.mark.parametrize("value, yes, no", [
    (None, ["127.0.0.1", "::1", "::ffff:127.0.0.1"], ["10.0.0.1", "172.18.0.1"]), ("", ["127.0.0.1"], ["10.0.0.1"]),
    ("none", [], ["127.0.0.1"]), ("*", [], ["127.0.0.1", "10.0.0.1"]), ("10.0.0.5, fd00::/8", ["10.0.0.5", "fd00::1"], ["127.0.0.1"])])
def test_setting(monkeypatch, value, yes, no):
    if value is not None:
        monkeypatch.setenv("SIDUS_TRUSTED_PROXIES", value)
    t = proxies.Trusted(Settings.from_env().trusted_proxies)
    assert all(proxies._ip(a) in t for a in yes) and not any(proxies._ip(a) in t for a in no)


def test_uvicorn_leaves_the_headers_alone(monkeypatch):
    """Its own handling runs before the app, so trusting everyone there would undo this."""
    import uvicorn
    from sidus import __main__ as main
    got = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: got.update(kw))
    monkeypatch.setattr("sys.argv", ["sidus"])
    main.main()
    assert got["proxy_headers"] is False and "forwarded_allow_ips" not in got


def guess(c, i, **login):
    return c.post("/api/login", json={**LOGIN, **login}, headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code


RIGHT = {"password": "test-password"}


def test_made_up_addresses_through_a_trusted_peer_are_limited():
    """A worker on loopback is a trusted peer and can claim any address."""
    c = peer(PROXY)
    codes = [guess(c, i) for i in range(40)]
    assert codes == [401] * 30 + [429] * 10


def test_a_device_that_signed_in_before_is_not_locked_out(monkeypatch):
    owner = peer(PROXY)
    assert guess(owner, 1, **RIGHT) == 200
    attacker = peer(PROXY)
    for i in range(40):
        guess(attacker, 1 if i < 10 else i)   # also the owner's own address
    owner.cookies.delete(auth.COOKIE)     # signed out
    assert guess(owner, 1, **RIGHT) == 200
    assert guess(peer(PROXY), 99, **RIGHT) == 429
    later = auth.time.time() + 301        # over once the guessing stops
    monkeypatch.setattr(auth.time, "time", lambda: later)
    assert guess(peer(PROXY), 1, **RIGHT) == 200


def test_successful_sign_ins_do_not_use_up_the_shared_limit():
    assert [guess(peer(PROXY), i, **RIGHT) for i in range(35)] == [200] * 35
