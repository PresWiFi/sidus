"""Outgoing webhooks, off until the owner turns them on. See docs/integrations.md.

The structured rows of pm.db's `events` are the source. `tick` copies the chosen ones into the `outbox` table, where
they wait until they are delivered or given up, so a restart loses nothing. It has its own loop in app.py.
The secret and the URL (which can hold a token too) never go into a log, a notice or an error text."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import time
import uuid
from urllib.parse import urlsplit

import psutil

from .. import __version__
from ..config import settings

KEY = "hooks_out"                                # in pm.db meta: the settings, and how far it got
EVENTS = ("task.status", "task.merge", "milestone.done", "milestone.overdue", "attention.added")
DEFAULTS = {"on": False, "url": "", "events": [], "secret": "", "cursor": 0, "sent": [], "failing_since": None, "last": None,
            "off_why": ""}
SHOWN = ("on", "url", "events", "last", "off_why")
TIMEOUT = 5
PER_MINUTE = 60
RETRIES = (60, 300, 1800, 7200, 23_400)          # seconds after each failure: about 9 hours in all
GIVE_UP = 24 * 3600                              # nothing delivered for this long after a failure: switched off
TICK = 5                                         # no new delivery starts this long into a tick, so Sidus can stop
KINDS = {"ok": "task_approval", "task": "task_blocked"}     # waiting.py's names where /api/v1/attention has others


class Failed(Exception):
    """Why a delivery failed. Shown and logged, so it says nothing about the URL."""


# ---------- settings ----------

def _get(d) -> dict:
    return {**DEFAULTS, **(d.get_meta(KEY) or {})}


def _put(con, h: dict) -> None:
    """Inside the caller's transaction, unlike set_meta."""
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (KEY, json.dumps(h)))


def view(d) -> dict:
    h = _get(d)
    return {**{k: h[k] for k in SHOWN}, "has_secret": bool(h["secret"]), "all_events": EVENTS,
            "queued": d.q("SELECT COUNT(*) AS n FROM outbox")[0]["n"]}


def configure(d, *, on: bool, url: str, events: list[str], new_secret: bool = False) -> dict:
    """Only the owner's web route calls this. The secret is in the answer only when it was just made."""
    url = (url or "").strip()
    if bad := set(events) - set(EVENTS):
        raise ValueError(f"Unknown events: {', '.join(sorted(bad))}.")
    if url or on:
        target = parse(url)
        if on:
            try:
                addresses(target)
            except Failed as e:
                raise ValueError(f"Can't use this URL: {e}.") from None
    if on and not events:
        raise ValueError("Choose at least one event.")
    with d.tx() as con:
        h = _get(d)
        if on and not h["on"]:   # only what happens from now on
            h["cursor"] = con.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
        if not on or not h["on"] or url != h["url"]:
            con.execute("DELETE FROM outbox")
            h.update(failing_since=None, last=None, off_why="")
        made = new_secret or on and not h["secret"]
        if made:
            h["secret"] = secrets.token_hex(32)
        h.update(on=on, url=url, events=[e for e in EVENTS if e in events])
        _put(con, h)
    d.log("hook", f"owner: outgoing webhooks {'on: ' + ', '.join(h['events']) if on else 'off'}"
                  + (", new secret" if made else ""))
    return view(d) | ({"secret": h["secret"]} if made else {})


# ---------- where it may connect ----------

def parse(url: str):
    try:
        u = urlsplit(url)
        ok = u.scheme in ("http", "https") and u.hostname and u.port != 0
    except ValueError:
        ok = False
    if not ok or len(url) > 2000 or not url.isascii() or not url.isprintable() or " " in url:
        raise ValueError("The URL looks like https://host/path, in ASCII.")
    if "@" in u.netloc or u.fragment:
        raise ValueError("The URL can't hold a sign-in or a #fragment.")
    return u


def _own() -> set[str]:
    return {a.address.split("%")[0] for rows in psutil.net_if_addrs().values() for a in rows
            if a.family in (socket.AF_INET, socket.AF_INET6)}


def refused(address: str, own: set[str]) -> bool:
    """LAN addresses are fine. The machine Sidus runs on is not, under any of its addresses. Reserved IPv6 covers the
    other ways to write an IPv4 address in one."""
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved or str(ip) in own


def addresses(u) -> list[tuple]:
    """(family, socket address) to connect to. All of a name's addresses have to be allowed."""
    if settings.public_url and u.hostname.rstrip(".") == (urlsplit(settings.public_url).hostname or "").rstrip("."):
        raise Failed("it is Sidus itself")
    try:
        found = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise Failed("the host name wasn't found") from None
    own = _own()
    if not found or any(refused(sockaddr[0], own) for *_, sockaddr in found):
        raise Failed("its address is loopback, link-local, this machine or otherwise not allowed")
    return [(family, sockaddr) for family, _, _, _, sockaddr in found]


# ---------- sending ----------

def sign(secret: str, timestamp: str, body: str) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()


def post(url: str, headers: dict, body: str) -> None:
    """One POST to an address that was checked, never to the name again. Written on a plain socket, so that nothing
    follows a redirect or uses a proxy, and a target that answers slowly can't stretch the time limit."""
    u = parse(url)
    end = time.monotonic() + TIMEOUT

    def left() -> float:
        if (s := end - time.monotonic()) <= 0:
            raise TimeoutError
        return s

    head = {"Host": u.netloc, "User-Agent": f"Sidus/{__version__}", "Content-Type": "application/json",
            "Content-Length": str(len(body.encode())), "Connection": "close", **headers}
    request = "".join([f"POST {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1\r\n",
                       *(f"{k}: {v}\r\n" for k, v in head.items()), "\r\n", body]).encode()
    s, line = None, b""
    try:
        for family, address in addresses(u):
            s = socket.socket(family, socket.SOCK_STREAM)
            try:
                s.settimeout(left())
                s.connect(address)
                break
            except OSError:
                s.close()
                s = None
        if not s:
            raise Failed("couldn't connect")
        if u.scheme == "https":
            s = ssl.create_default_context().wrap_socket(s, server_hostname=u.hostname)
        s.settimeout(left())
        s.sendall(request)
        while b"\n" not in line and len(line) < 1000:   # only the status line is read
            s.settimeout(left())
            if not (more := s.recv(1000)):
                break
            line += more
    except TimeoutError:
        raise Failed(f"no answer within {TIMEOUT} seconds") from None
    except ssl.SSLError:
        raise Failed("the TLS connection failed; the certificate has to be trusted on this machine") from None
    except OSError:
        raise Failed("the connection broke") from None
    finally:
        if s:
            s.close()
    if not (m := re.match(rb"HTTP/1\.\d (\d{3})\b", line)):
        raise Failed("the answer wasn't HTTP")
    if not 200 <= (status := int(m[1])) < 300:
        raise Failed(f"it answered {status}" + (", and redirects aren't followed" if 300 <= status < 400 else ""))


# ---------- the queue ----------

def _title(d, table: str, item_id: int) -> str | None:
    """As in /api/v1: scrubbed, and an answer task's title would quote the question."""
    from ..integrations import ANSWER_TITLE, _clean   # not at the top: it imports pm.api, which imports this
    r = d.q(f"SELECT * FROM {table} WHERE id=?", (item_id,))
    return None if not r else ANSWER_TITLE if r[0].get("thread") else _clean(r[0]["title"])


def body(d, row: dict) -> str:
    """What is sent for one event, built field by field: ids, statuses and titles."""
    ref, out = json.loads(row["ref"]), {"id": row["id"], "event": row["event"]}
    if row["event"].startswith("task."):
        out |= {"task": {"id": ref["task"], "title": _title(d, "tasks", ref["task"])}, "from": ref["from"], "to": ref["to"]}
    elif row["event"].startswith("milestone."):
        out |= {"milestone": {"id": ref["milestone"], "title": _title(d, "milestones", ref["milestone"])}}
    else:
        kind, item = ref["key"].split(":")
        out |= {"attention": {"kind": KINDS.get(kind, kind), "id": int(item)}}
        if kind in ("merge", "ok", "task"):
            out["attention"]["title"] = _title(d, "tasks", int(item))
    return json.dumps(out)


def _collect(d, now: float) -> None:
    """New events go into the queue in the same transaction that moves the cursor past them."""
    cursor = _get(d)["cursor"]
    if not d.q("SELECT 1 FROM events WHERE event IS NOT NULL AND id>? LIMIT 1", (cursor,)):
        return
    with d.tx() as con:
        h = _get(d)
        if not h["on"]:
            return
        for row in d.q("SELECT id, event, ref FROM events WHERE event IS NOT NULL AND id>? ORDER BY id", (h["cursor"],)):
            if row["event"] in h["events"]:
                con.execute("INSERT INTO outbox (delivery, event, body, next) VALUES (?, ?, ?, ?)",
                            (str(uuid.uuid4()), row["event"], body(d, row), now))
            h["cursor"] = row["id"]
        _put(con, h)


def _claim(d, now: float) -> tuple[dict, dict] | None:
    """The settings and the next delivery that is due, counted against the limit before it is sent."""
    with d.tx() as con:
        h = _get(d)
        h["sent"] = [t for t in h["sent"] if now - 60 < t <= now]
        due = d.q("SELECT * FROM outbox WHERE next<=? ORDER BY next, id LIMIT 1", (now,))
        if not h["on"] or not due or len(h["sent"]) >= PER_MINUTE:
            return None
        h["sent"].append(now)
        _put(con, h)
        return h, due[0]


def _record(d, x: dict, why: str, now: float, notify) -> None:
    """The outcome of one delivery; why is empty if it arrived."""
    off = given_up = False
    with d.tx() as con:
        if not d.q("SELECT 1 FROM outbox WHERE id=?", (x["id"],)):
            return   # the owner changed the target or switched it off meanwhile
        h = _get(d)
        h["last"] = {"ok": not why, "at": now, "why": why}
        h["failing_since"] = (h["failing_since"] or now) if why else None
        if why and now - h["failing_since"] >= GIVE_UP:
            off = True
            h.update(on=False, off_why=f"Nothing was delivered for 24 hours. The last problem: {why}.")
            con.execute("DELETE FROM outbox")
        elif why and x["tries"] < len(RETRIES):
            con.execute("UPDATE outbox SET tries=tries+1, next=? WHERE id=?", (now + RETRIES[x["tries"]], x["id"]))
        else:
            given_up = bool(why)
            con.execute("DELETE FROM outbox WHERE id=?", (x["id"],))
        _put(con, h)
    if given_up:
        d.log("hook", f"Webhook {x['delivery']} ({x['event']}) given up after {len(RETRIES) + 1} tries: {why}")
    if off:
        d.log("hook", f"Outgoing webhooks switched off after 24 hours of failures: {why}")
        notify("Outgoing webhooks switched off", f"{h['off_why']} Turn them on again in Settings > Integrations.")


def tick(d, notify, clock=time.time) -> None:
    if not _get(d)["on"]:
        return
    _collect(d, clock())
    end = time.monotonic() + TICK
    while time.monotonic() < end and (claimed := _claim(d, clock())):
        h, x = claimed   # nothing is locked while it is sent
        stamp, why = str(int(clock())), ""
        try:
            post(h["url"], {"X-Sidus-Delivery": x["delivery"], "X-Sidus-Timestamp": stamp,
                            "X-Sidus-Signature": sign(h["secret"], stamp, x["body"])}, x["body"])
        except Failed as e:
            why = str(e)
        except Exception as e:  # noqa: BLE001 - counts as a failure, or it would be sent again on every tick
            why = f"unexpected {type(e).__name__}"
        _record(d, x, why, clock(), notify)
