"""Outgoing webhooks (sidus/pm/outbox.py)."""
import hashlib
import hmac
import json
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sidus import integrations
from sidus.app import app
from sidus.pm import api as pmapi, automation, db as pmdb, goals, mcp, outbox, runner as pmrunner, waiting

URL = "http://10.9.8.7:5678/hook/PATHSECRET"
SECRET = "sk-ant-oat01-" + "Zq9" * 12
HOUR = 3600


@pytest.fixture
def d(tmp_path, monkeypatch):
    d = pmdb.DB(tmp_path / "pm.db")
    monkeypatch.setattr(pmapi, "_db", d)
    return d


@pytest.fixture
def wire(monkeypatch):
    """Stands in for post(): what was sent, and the reason to fail with, if any."""
    class Wire:
        sent, why = [], ""

        def __call__(self, url, headers, body):
            self.sent.append((url, headers, body))
            if self.why:
                raise outbox.Failed(self.why)
    w = Wire()
    w.sent = []
    monkeypatch.setattr(outbox, "post", w)
    return w


@pytest.fixture
def target(monkeypatch):
    """A real server. It is on loopback, which only these tests let through."""
    got, answer = [], {"status": 200, "headers": {}, "wait": None}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            if answer["wait"]:
                answer["wait"].wait(20)
            self.send_response(answer["status"])
            for k, v in answer["headers"].items():
                self.send_header(k, v)
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(outbox, "refused", lambda address, own: False)
    yield f"http://127.0.0.1:{srv.server_port}/hook?a=1", got, answer
    if answer["wait"]:
        answer["wait"].set()
    srv.shutdown()
    srv.server_close()


def on(d, url=URL, events=outbox.EVENTS, **kw):
    return outbox.configure(d, on=True, url=url, events=list(events), **kw)


def task(d, title="Fix it", **kw):
    return d.create_task(title, "LEAK brief", "engineer", "/tmp", criteria=["LEAK"], **kw)


def tick(d, now=None, notes=None):
    outbox.tick(d, lambda *a: (notes if notes is not None else []).append(a), lambda: now or time.time())


def queue(d):
    return d.q("SELECT * FROM outbox ORDER BY id")


# ---------- off by default, and only the owner's ----------

def test_off_by_default(d, client, wire):
    got = client.get("/api/pm/hooks-out").json()
    assert (got["on"], got["url"], got["events"], got["has_secret"]) == (False, "", [], False)
    task(d)
    tick(d)
    assert not wire.sent and not queue(d)


def test_only_the_signed_in_owner_can_configure_it(d, client, anon, wire):
    path, body = "/api/pm/hooks-out", {"on": True, "url": URL, "events": ["task.status"]}
    t = task(d)
    d.set_task(t["id"], status="running", token=hashlib.sha256(b"worker").hexdigest())
    pmrunner.pm_token_file(pmapi.settings.data_dir)
    tokens = ["worker", pmrunner.pm_token_file(pmapi.settings.data_dir).read_text(),
              pmrunner.manager_token_file(pmapi.settings.data_dir).read_text()]
    integration = client.post("/api/integrations", json={"name": "x"}).json()
    try:
        for token, code in [*((t, 401) for t in tokens), (integration["token"], 403)]:
            c = TestClient(app, headers={"X-Sidus": "1", "Authorization": f"Bearer {token}"})
            assert c.get(path).status_code == c.put(path, json=body).status_code == code
    finally:
        client.delete(f"/api/integrations/{integration['id']}")
    assert anon.get(path).status_code == 401
    assert anon.put(path, json=body, headers={"X-Sidus": "1"}).status_code == 401
    assert client.put(path, json=body, headers={"X-Sidus": ""}).status_code == 403
    # The general settings route and the agents' tools don't know it.
    client.post("/api/pm/automation", json={"hooks_out": body})
    client.put("/api/pm/automation", json={"hooks_out": body})
    source = Path(mcp.__file__).read_text().lower()
    assert "hooks" not in source and "outbox" not in source
    assert not outbox.view(d)["on"]
    assert client.put(path, json=body).json()["on"] is True


def test_the_secret_is_shown_once_and_never_logged(d, client, wire, capsys):
    put = lambda **kw: client.put("/api/pm/hooks-out", json={"on": True, "url": URL, "events": ["task.status"], **kw})  # noqa: E731
    r = put()
    secret = r.json()["secret"]
    assert len(secret) == 64 and r.headers["cache-control"] == "no-store"
    assert secret not in put().text and secret not in client.get("/api/pm/hooks-out").text
    new = put(new_secret=True).json()["secret"]
    assert new != secret and outbox._get(d)["secret"] == new
    notes = []
    wire.why = "it answered 500"
    task(d)
    now = time.time()
    for wait in (0, *outbox.RETRIES, outbox.GIVE_UP):
        now += wait
        tick(d, now, notes)
        task(d)
    assert notes and not outbox.view(d)["on"]
    out = capsys.readouterr()
    everything = json.dumps([d.q("SELECT * FROM events"), notes, out.out, out.err])
    for hidden in (secret, new, "PATHSECRET"):
        assert hidden not in everything
    assert "given up after 6 tries" in everything


@pytest.mark.parametrize("change", [{"url": ""}, {"url": "ftp://10.9.8.7/"}, {"url": "http://u:p@10.9.8.7/"},
                                    {"url": "http://10.9.8.7/a b"}, {"url": "http://10.9.8.7/\r\nX: 1"}, {"url": "http://10.9.8.7:99999/"},
                                    {"url": "http://10.9.8.7/#x"}, {"events": []}, {"events": ["task.brief"]}])
def test_bad_settings(d, client, change):
    r = client.put("/api/pm/hooks-out", json={"on": True, "url": URL, "events": ["task.status"], **change})
    assert r.status_code == 400 and not outbox.view(d)["on"]


# ---------- what is sent ----------

def test_every_event_and_nothing_private_in_a_body(d, wire, tmp_path):
    automation.set_settings(d, {"planning": True})
    on(d)
    m = goals.create_milestone(d, goals.create_goal(d, "G", note="LEAK")["id"], f"Sprint {SECRET}", note="LEAK", due="2020-01-01")
    t = task(d, f"Ship password={SECRET}")
    d.set_task(t["id"], status="done", result="LEAK result", merge="proposed", merge_note="LEAK", branch="LEAK", collected=1.0)
    q = task(d, "Answer Ada: LEAK question", thread=1)
    d.x("INSERT INTO thread_messages (thread, sender, recipient, kind, text, ts, state) "
        "VALUES (1, 'engineer', 'owner', 'question', 'LEAK', 1, 'pending')")
    r = pmrunner.Runner(d, tmp_path / "a", tmp_path / "b", list_sessions=list)
    for _ in range(2):   # the second pass finds nothing new
        automation.deadlines(r, time.time())
        waiting.tick(r)
    for _ in range(2):
        goals.update_milestone(d, m["id"], status="done", owner=True)
    tick(d)
    got = [json.loads(b) for _, _, b in wire.sent]
    assert "LEAK" not in json.dumps(got) and SECRET not in json.dumps(got)
    ids = [g.pop("id") for g in got]
    assert ids == sorted(set(ids))
    tt, mm = {"id": t["id"], "title": "Ship password=[hidden]"}, {"id": m["id"], "title": "Sprint [hidden]"}
    assert got == [
        {"event": "task.status", "task": tt, "from": None, "to": "waiting"},
        {"event": "task.status", "task": tt, "from": "waiting", "to": "done"},
        {"event": "task.merge", "task": tt, "from": None, "to": "proposed"},
        {"event": "task.status", "task": {"id": q["id"], "title": integrations.ANSWER_TITLE}, "from": None, "to": "waiting"},
        {"event": "milestone.overdue", "milestone": mm},
        {"event": "attention.added", "attention": {"kind": "merge", "id": t["id"], "title": tt["title"]}},
        {"event": "attention.added", "attention": {"kind": "question", "id": 1}},
        {"event": "milestone.done", "milestone": mm}]
    assert not {e["kind"] for e in d.events()} & {"attention", "milestone"}   # the Activity page stays as it was


def test_only_chosen_events_and_none_from_while_it_was_off(d, wire):
    task(d, "before")
    on(d, events=["task.merge"])
    t = task(d)
    tick(d)
    assert not wire.sent
    d.set_task(t["id"], merge="proposed")
    tick(d)
    assert len(wire.sent) == 1
    outbox.configure(d, on=False, url=URL, events=["task.merge"])
    d.set_task(t["id"], merge="discarded")
    on(d, events=["task.merge"])
    tick(d)
    assert len(wire.sent) == 1


def test_signature_and_headers(d, target):
    url, got, _ = target
    secret = on(d, url)["secret"]
    task(d, "Schön")
    tick(d)
    (path, h, body), = got
    assert path == "/hook?a=1" and h["Content-Type"] == "application/json" and json.loads(body)["task"]["title"] == "Schön"
    want = hmac.new(secret.encode(), h["X-Sidus-Timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
    assert h["X-Sidus-Signature"] == want and abs(time.time() - int(h["X-Sidus-Timestamp"])) < 10
    assert not queue(d) and outbox.view(d)["last"]["ok"]


# ---------- where it may connect ----------

@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.9.9.9", "0.0.0.0", "169.254.169.254", "::1", "::", "fe80::1", "fe80::1%eth0", "::ffff:127.0.0.1",
    "::ffff:169.254.1.1", "::ffff:0.0.0.0", "::127.0.0.1", "64:ff9b::7f00:1", "224.0.0.1", "ff02::1", "255.255.255.255",
    "10.0.0.5", "::ffff:10.0.0.5", "fd00::5"])
def test_refused_addresses(address):
    assert outbox.refused(address, {"10.0.0.5", "fd00::5"})


@pytest.mark.parametrize("address", ["10.0.0.6", "192.168.1.9", "172.16.0.1", "100.64.1.2", "::ffff:10.0.0.6", "fd00::6", "1.1.1.1"])
def test_lan_and_public_addresses_are_allowed(address):
    assert not outbox.refused(address, {"10.0.0.5", "fd00::5"})


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "2130706433", "0x7f.1", "[::1]", "[::ffff:127.0.0.1]", "0.0.0.0",
                                  "169.254.169.254"])
def test_refused_hosts_cant_be_saved(d, client, host):
    r = client.put("/api/pm/hooks-out", json={"on": True, "url": f"http://{host}/", "events": ["task.status"]})
    assert r.status_code == 400 and not outbox.view(d)["on"]


def test_sidus_itself_is_refused(d, monkeypatch):
    own = next(iter(outbox._own() - {"127.0.0.1", "::1"}), None)
    if own:
        with pytest.raises(ValueError):
            on(d, f"http://[{own}]:7878/" if ":" in own else f"http://{own}:7878/")
    monkeypatch.setattr(outbox, "_own", lambda: {"10.9.8.7"})
    with pytest.raises(ValueError):
        on(d)
    monkeypatch.setattr(outbox, "_own", set)
    monkeypatch.setattr(outbox.settings, "public_url", "https://Sidus.example")
    with pytest.raises(ValueError, match="Sidus itself"):
        on(d, "http://sidus.example.:81/")


def dns(monkeypatch, *answers):
    """Each lookup gets the next list of addresses. Anything looked up beyond that fails the test."""
    left = list(answers)
    monkeypatch.setattr(outbox.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in left.pop(0)])
    return left


@pytest.mark.parametrize("bad", [["127.0.0.1"], ["10.0.0.6", "::1"], ["::ffff:127.0.0.1"], ["169.254.169.254"], []])
def test_a_name_that_leads_to_a_refused_address(d, monkeypatch, bad):
    dns(monkeypatch, bad)
    with pytest.raises(ValueError):
        on(d, "http://hook.lan/")
    # And when it changes after it was saved: refused before anything is connected to.
    dns(monkeypatch, ["10.0.0.6"], bad)
    on(d, "http://hook.lan/")
    monkeypatch.setattr(outbox.socket, "socket", lambda *a: pytest.fail("connected"))
    task(d)
    tick(d)
    assert "not allowed" in outbox.view(d)["last"]["why"] and queue(d)[0]["tries"] == 1


def test_it_connects_to_the_address_that_was_checked(monkeypatch):
    left, tried = dns(monkeypatch, ["10.0.0.6", "10.0.0.7"]), []

    class Sock:
        def __init__(self, *a): pass
        def settimeout(self, s): assert 0 < s <= outbox.TIMEOUT
        def close(self): pass

        def connect(self, address):
            tried.append(address)
            raise ConnectionRefusedError
    monkeypatch.setattr(outbox.socket, "socket", Sock)
    with pytest.raises(outbox.Failed, match="couldn't connect"):
        outbox.post("http://hook.lan:81/", {}, "{}")
    assert tried == [("10.0.0.6", 81), ("10.0.0.7", 81)] and not left   # one lookup


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_not_followed(d, target, status):
    url, got, answer = target
    answer.update(status=status, headers={"Location": url.replace("/hook", "/moved")})
    on(d, url)
    task(d)
    tick(d)
    assert [g[0] for g in got] == ["/hook?a=1"]
    assert "redirects aren't followed" in outbox.view(d)["last"]["why"] and queue(d)[0]["tries"] == 1


def test_a_dripping_answer_is_cut_off(monkeypatch):
    """Each byte arrives in time, but the whole takes too long."""
    monkeypatch.setattr(outbox, "refused", lambda address, own: False)
    monkeypatch.setattr(outbox, "TIMEOUT", 0.5)
    srv, stop = socket.create_server(("127.0.0.1", 0)), threading.Event()

    def drip():
        c, _ = srv.accept()
        with c:
            while not stop.wait(0.1):
                try:
                    c.sendall(b"H")
                except OSError:
                    return
    threading.Thread(target=drip, daemon=True).start()
    start = time.monotonic()
    try:
        with pytest.raises(outbox.Failed, match="no answer within"):
            outbox.post(f"http://127.0.0.1:{srv.getsockname()[1]}/", {}, "{}")
        assert time.monotonic() - start < 3
    finally:
        stop.set()
        srv.close()


# ---------- retries, limits, restart ----------

def test_retries_over_about_nine_hours_then_given_up(d, wire):
    on(d)
    task(d)
    wire.why = "it answered 500"
    now = time.time()
    tick(d, now)
    for i, wait in enumerate(outbox.RETRIES, 1):
        tick(d, now + wait - 1)
        assert len(wire.sent) == i   # not early
        now += wait
        tick(d, now)
        assert len(wire.sent) == i + 1
    assert not queue(d) and outbox.view(d)["on"]
    assert len(outbox.RETRIES) == 5 and 8.5 * HOUR < sum(outbox.RETRIES) < 9.5 * HOUR
    deliveries, stamps = ({h[k] for _, h, _ in wire.sent} for k in ("X-Sidus-Delivery", "X-Sidus-Timestamp"))
    assert len(deliveries) == 1 and len(stamps) == 6   # one delivery, signed anew each time


def test_a_restart_loses_and_repeats_nothing(d, wire, tmp_path):
    on(d)
    a = task(d, "sent")
    now = time.time()
    tick(d, now)
    wire.why = "it answered 500"
    d.move_task(a["id"], "waiting", "queued")
    tick(d, now)
    failed = wire.sent[-1]
    task(d, "not seen yet")
    d.con.close()
    again = pmdb.DB(tmp_path / "pm.db")
    wire.why = ""
    wire.sent.clear()
    tick(again, now + 1)
    assert [json.loads(b)["task"]["title"] for _, _, b in wire.sent] == ["not seen yet"]
    tick(again, now + outbox.RETRIES[0])
    assert wire.sent[-1][2] == failed[2] and wire.sent[-1][1]["X-Sidus-Delivery"] == failed[1]["X-Sidus-Delivery"]
    assert len(wire.sent) == 2 and not queue(again)


def test_at_most_60_a_minute_also_across_a_restart(d, wire, tmp_path):
    on(d)
    for i in range(70):
        task(d, f"t{i}")
    now = time.time()
    tick(d, now)
    assert len(wire.sent) == 60
    tick(pmdb.DB(tmp_path / "pm.db"), now + 59)
    assert len(wire.sent) == 60
    tick(d, now + 60)
    assert len(wire.sent) == 70


def test_switched_off_after_24_hours_of_failures(d, wire):
    on(d)
    wire.why = "it answered 500"
    now, notes = time.time(), []
    task(d)
    tick(d, now, notes)
    wire.why = ""
    tick(d, now + HOUR, notes)   # one that arrives starts the count again
    wire.why = "it answered 500"
    for h in (2, 20, 25.9):
        task(d)
        tick(d, now + h * HOUR, notes)
    assert outbox.view(d)["on"] and not notes
    task(d)
    tick(d, now + 26 * HOUR, notes)
    v = outbox.view(d)
    assert not v["on"] and "24 hours" in v["off_why"] and len(notes) == 1 and not queue(d)
    sent = len(wire.sent)
    task(d)
    tick(d, now + 27 * HOUR, notes)
    assert len(wire.sent) == sent and len(notes) == 1
    assert on(d)["off_why"] == ""


def test_switching_off_during_a_delivery(d, monkeypatch):
    on(d)
    task(d)

    def post(*a):
        outbox.configure(d, on=False, url=URL, events=[])
        raise outbox.Failed("it answered 500")
    monkeypatch.setattr(outbox, "post", post)
    tick(d)
    assert not queue(d) and not outbox.view(d)["on"] and outbox._get(d)["failing_since"] is None


def test_a_slow_target_does_not_delay_the_runner(d, target, tmp_path):
    url, got, answer = target
    answer["wait"] = threading.Event()
    on(d, url)
    task(d)
    r = pmrunner.Runner(d, tmp_path / "a", tmp_path / "b", list_sessions=list, new_session=lambda *a, **k: pytest.fail("started"))
    d.set_meta("paused", True)
    sender = threading.Thread(target=tick, args=(d,))
    sender.start()
    while not got:
        time.sleep(0.01)
    start = time.monotonic()
    r.tick()
    task(d, "meanwhile")
    assert sender.is_alive() and time.monotonic() - start < 2   # the target still hasn't answered
    answer["wait"].set()
    sender.join(10)
    assert not sender.is_alive() and outbox.view(d)["last"]["ok"]


def test_the_app_sends_from_a_loop_of_its_own():
    source = (Path(outbox.__file__).parents[1] / "app.py").read_text()
    assert "asyncio.create_task(_send_hooks())" in source
    assert "outbox" not in Path(pmrunner.__file__).read_text()


# ---------- the Settings card ----------

@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_card_escapes_and_shows_the_secret_once():
    js = Path(outbox.__file__).parents[1] / "static" / "integrations.js"
    script = """
const el = () => ({ innerHTML: "", querySelector: () => el(), querySelectorAll: () => [], addEventListener() {} });
const box = el(), root = { ...el(), querySelector: (s) => (s === "#int-hooks" ? box : el()) };
const H = JSON.parse(process.argv[2]);
global.window = { sidus: { api: async (p) => {
    if (p === "/api/integrations/hooks") throw new Error("not in this test");
    return p === "/api/integrations" ? { tokens: [] } : H; }, toast() {}, copyWithToast() {},
  fmt: { ago: () => "now" }, esc: (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;") } };
require(process.argv[1]);
window.sidus.integrationsCard(root).then(() => setTimeout(() => console.log(box.innerHTML), 20));
"""
    state = {"on": True, "url": 'http://x/"><b>', "events": ["task.merge"], "all_events": list(outbox.EVENTS), "queued": 2,
             "has_secret": True, "off_why": "", "last": {"ok": False, "at": 1, "why": "<i>it answered 500"}}

    def show(**kw):
        return subprocess.run(["node", "-e", script, str(js), json.dumps(state | kw)], capture_output=True, text=True,
                              check=True, timeout=30).stdout
    html = show()
    assert '"><b>' not in html and "<i>" not in html and "2 waiting" in html and "Signing secret." not in html
    assert 'value="task.merge" checked' in html and 'value="task.status">' in html
    assert "abc123" in show(secret="abc123")
