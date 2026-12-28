"""Forwarded headers (X-Forwarded-For, -Proto, -Host) are believed only from the proxies in SIDUS_TRUSTED_PROXIES.

From anyone else they are removed here, before anything can read them: otherwise a client could make up a new address
for each try and never reach the sign-in rate limit.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time

from starlette.datastructures import Headers

from .config import settings

RESOLVE_SECONDS = 30   # how long a proxy's name keeps its addresses: a recreated container gets a new one
_NAME = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?")


def _ip(text: str):
    """The address in "1.2.3.4", "1.2.3.4:567", "::1" or "[::1]:567", else None."""
    text = text.strip()
    if m := re.fullmatch(r"\[(.+)\](:\d+)?|([\d.]+):\d+", text):
        text = m[1] or m[3]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


class Trusted:
    """Addresses, networks and host names (a container's) that may say who the client is. "none" trusts nobody."""

    def __init__(self, entries: list[str]):
        self.networks, self.names = [], []
        self._found, self._until, self._lock = frozenset(), 0.0, asyncio.Lock()
        for entry in entries:
            try:
                self.networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                if entry.lower() == "none":
                    continue
                if _NAME.fullmatch(entry) and not re.fullmatch(r"[\d.]+", entry):
                    self.names.append(entry)
                else:
                    print(f"SIDUS_TRUSTED_PROXIES: ignored {entry!r}, which isn't an address, network or host name.", flush=True)

    async def refresh(self) -> None:
        if not self.names or time.monotonic() < self._until:
            return
        async with self._lock:
            if time.monotonic() < self._until:
                return
            found = await asyncio.gather(*(asyncio.get_running_loop().getaddrinfo(n, None, type=socket.SOCK_STREAM)
                                           for n in self.names), return_exceptions=True)
            self._found = frozenset(_ip(a[4][0]) for r in found if not isinstance(r, BaseException) for a in r)
            self._until = time.monotonic() + RESOLVE_SECONDS

    def __contains__(self, ip) -> bool:
        return ip is not None and (ip in self._found or any(ip in n for n in self.networks))


trusted = Trusted(settings.trusted_proxies)


class ProxyHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if any(k.startswith("x-forwarded-") for k in headers.keys()):
            await trusted.refresh()
            if scope.get("client") and _ip(scope["client"][0]) in trusted:
                scope = self._forwarded(scope, headers)
                if "x-forwarded-for" in headers:
                    scope["sidus.proxied"] = True   # the client address is the sender's word
            else:
                scope = {**scope, "headers": [h for h in scope["headers"] if not h[0].lower().startswith(b"x-forwarded-")]}
        await self.app(scope, receive, send)

    @staticmethod
    def _forwarded(scope, headers: Headers) -> dict:
        scope = dict(scope)
        proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto in ("http", "https"):
            scope["scheme"] = proto if scope["type"] == "http" else proto.replace("http", "ws")
        # Each proxy adds the address it saw at the end, so the client is the last one that isn't a proxy of ours.
        # What comes before it is the client's own claim.
        hops = [h.strip() for h in ",".join(headers.getlist("x-forwarded-for")).split(",") if h.strip()]
        for hop in reversed(hops):
            ip = _ip(hop)
            scope["client"] = (str(ip or hop), 0)
            if ip not in trusted:
                break
        return scope
