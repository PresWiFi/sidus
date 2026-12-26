"""Phone notifications: sealing, the notes store, relay round trips, replies, and the watchers."""
import json
import time
import uuid

import pytest

from sidus.notify import crypto
from sidus.notify import db as ndb
from sidus.notify import send
from sidus.notify.service import Notifier


class FakeRelay:
    """Same API as the relay (POST /v1/<box>/<kind>, GET ?after=&wait=), in memory."""

    def __init__(self):
        self.boxes, self.last = {}, 0

    def __call__(self, url, body=None, timeout=15):
        path, _, query = url.split("/v1/", 1)[1].partition("?")
        box, kind = path.split("/")
        if body is not None:
            self.last += 1
            self.boxes.setdefault((box, kind), []).append((self.last, body["blob"]))
            return {"seq": self.last}
        after = int(dict(p.split("=") for p in query.split("&"))["after"])
        return {"msgs": [{"seq": s, "blob": b} for s, b in self.boxes.get((box, kind), []) if s > after],
                "last": self.last}

    def notes(self, key):
        return [json.loads(crypto.open_blob(key, "note", b)) for _, b in self.boxes.get((crypto.box(key), "note"), [])]

    def phone(self, key, msg):
        msg = {"v": 1, "mid": uuid.uuid4().hex, "at": int(time.time() * 1000), **msg}
        return self(f"x/v1/{crypto.box(key)}/reply", {"blob": crypto.seal(key, "reply", json.dumps(msg))})


@pytest.fixture
def n(tmp_path):
    relay = FakeRelay()
    nt = Notifier(tmp_path, relay="https://relay.test", feeds="")
    nt._http = relay
    nt.relay_fake = relay
    return nt


# ---------- crypto ----------

def test_key_box_and_seal_round_trip():
    key = crypto.new_key()
    assert crypto.valid_key(key) and len(key) == 32
    assert crypto.decode(key) and crypto.encode(crypto.decode(key)) == key
    assert len(crypto.box(key)) == 32 and int(crypto.box(key), 16) >= 0
    blob = crypto.seal(key, "note", "hello")
    assert crypto.open_blob(key, "note", blob) == "hello"
    assert crypto.open_blob(key, "reply", blob) is None            # kind is authenticated
    assert crypto.open_blob(crypto.new_key(), "note", blob) is None
    assert crypto.open_blob(key, "note", "!!notbase64") is None


def test_known_vector_matches_tether_scheme():
    """Fixed key: box and key derivation as in Tether's Pairing.kt, with Sidus labels."""
    import hashlib
    import hmac as h
    key = "A" * 32  # 20 zero bytes
    assert crypto.decode(key) == bytes(20)
    assert crypto.box(key) == h.new(bytes(20), b"sidus box v1", hashlib.sha256).digest()[:16].hex()
    assert crypto.qr_text(key, "https://r") == "sidus:1:" + key + ":https://r"
    assert crypto.grouped(key) == " ".join(["AAAA"] * 8)


# ---------- store ----------

def test_add_validates_and_cuts(tmp_path):
    c = ndb.connect(ndb.db_path(tmp_path))
    with pytest.raises(ValueError):
        ndb.add(c, "  ")
    with pytest.raises(ValueError):
        ndb.add(c, "x", level="loud")
    i = ndb.add(c, "t", "b" * 20000)
    n = ndb.get(c, i)
    assert len(n["body"]) <= ndb.BODY_MAX and n["state"] == "info" and n["pushed"] == 0
    j = ndb.add(c, "q", target={"kind": "agent", "event": 1}, target_key="agent-event:1")
    assert ndb.get(c, j)["state"] == "open"
    assert oct((tmp_path / "notify.db").stat().st_mode & 0o777) == "0o600"


def test_send_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SIDUS_DATA_DIR", str(tmp_path))
    assert send.main(["Backup failed", "job 3", "--level", "error", "--source", "pbs"]) == 0
    c = ndb.connect(ndb.db_path(tmp_path))
    n = ndb.recent(c)[0]
    assert (n["title"], n["level"], n["source"]) == ("Backup failed", "error", "pbs")
    assert send.main(["", "x"]) == 1


# ---------- relay round trip ----------

def test_nothing_sent_until_paired_and_no_flood_after(n):
    n.add("before pairing")
    assert n.send_pending() == 0
    key = n.pair()
    assert n.send_pending() == 0           # old notes wait for the phone's sync
    n.add("after pairing", level="warn")
    assert n.send_pending() == 1
    [m] = n.relay_fake.notes(key)
    assert m["t"] == "note" and m["title"] == "after pairing" and m["reply"] is False and m["v"] == 1


def test_sync_resends_history(n):
    key = n.pair()
    a = n.add("one")
    n.add("two")
    n.send_pending()
    n.relay_fake.phone(key, {"t": "sync", "after": a})
    assert n.poll_once(wait=0) == 1
    n.send_pending()
    assert [m["title"] for m in n.relay_fake.notes(key)] == ["one", "two", "two"]


def test_replay_and_stale_messages_are_ignored(n):
    key = n.pair()
    msg = {"v": 1, "t": "sync", "after": 0, "mid": "m1", "at": int(time.time() * 1000)}
    assert n.handle(json.dumps(msg)) == 1
    assert n.handle(json.dumps(msg)) == 0                                    # same mid
    assert n.handle(json.dumps({**msg, "mid": "m2", "at": msg["at"] - 3600_000})) == 0  # too old
    assert n.handle(json.dumps({**msg, "mid": "m3", "v": 2})) == 0
    assert n.handle("not json") == 0
    # sealed for another box or kind: never opened
    n.relay_fake(f"x/v1/{crypto.box(key)}/reply", {"blob": crypto.seal(crypto.new_key(), "reply", json.dumps(msg))})
    assert n.poll_once(wait=0) == 0


def test_repair_replaces_key(n):
    k1 = n.pair()
    k2 = n.pair()
    assert k1 != k2 and n.key() == k2
    n.unpair()
    assert n.key() is None and n.poll_once(wait=0) == 0


# ---------- replies ----------

def test_reply_types_into_waiting_session(n, monkeypatch):
    from sidus.notify import service
    sent = []
    monkeypatch.setattr(service.tmux, "list_sessions", lambda: [
        {"name": "work", "claude_id": "abc", "claude": {"status": "idle"}}])
    monkeypatch.setattr(service.tmux, "send_message", lambda name, text: sent.append((name, text, True)))
    key = n.pair()
    i = n.add("work is waiting", target={"kind": "tmux", "name": "work", "sid": "abc"}, target_key="tmux:work",
              level="needs")
    n.relay_fake.phone(key, {"t": "reply", "id": i, "text": "approve proposal 024"})
    assert n.poll_once(wait=0) == 1
    assert sent == [("work", "approve proposal 024", True)]
    note = n.q(ndb.get, i)
    assert note["state"] == "answered" and note["answer"] == "approve proposal 024"
    # a second reply to the same note is refused, not typed
    assert n.answer(i, "again") and len(sent) == 1
    n.send_pending()
    assert n.relay_fake.notes(key)[-1]["state"] == "answered"


@pytest.mark.parametrize("live,error", [
    ([], "isn't running"),
    ([{"name": "work", "claude_id": "other", "claude": {"status": "idle"}}], "isn't running"),
    ([{"name": "work", "claude_id": "abc", "claude": {"status": "busy"}}], "working again"),
])
def test_reply_not_typed_when_session_moved_on(n, monkeypatch, live, error):
    from sidus.notify import service
    monkeypatch.setattr(service.tmux, "list_sessions", lambda: live)
    monkeypatch.setattr(service.tmux, "send_message", lambda *a: pytest.fail("typed into the wrong state"))
    i = n.add("w", target={"kind": "tmux", "name": "work", "sid": "abc"}, target_key="tmux:work")
    assert error in n.answer(i, "yes")
    note = n.q(ndb.get, i)
    assert note["state"] == "open" and error in note["answer_error"]


def test_reply_to_info_note_refused(n):
    i = n.add("fyi")
    assert "doesn't take a reply" in n.answer(i, "ok")


def test_dismiss_from_phone(n):
    key = n.pair()
    i = n.add("fyi")
    n.relay_fake.phone(key, {"t": "dismiss", "id": i})
    n.poll_once(wait=0)
    assert n.q(ndb.get, i)["state"] == "closed"


# ---------- session watcher ----------

def _s(status, attached=0, name="work"):
    return {"name": name, "claude_id": "abc", "label": "Fix the relay", "attached": attached,
            "claude": {"status": status}}


def test_session_waiting_notifies_once(n, monkeypatch):
    from sidus.notify import service
    monkeypatch.setattr(service, "last_reply", lambda sid: "Approval needed: proposal 024. Summary...")
    t = 1000.0
    assert n.sessions_tick([_s("idle")], t) == []          # first sight: learn only
    n.sessions_tick([_s("busy")], t + 10)
    n.sessions_tick([_s("idle")], t + 60)                  # worked 50 s, now waiting
    assert n.sessions_tick([_s("idle")], t + 70) == []     # not waiting long enough yet
    [i] = n.sessions_tick([_s("idle")], t + 80)
    note = n.q(ndb.get, i)
    assert note["title"] == "Fix the relay needs your approval" and note["level"] == "needs"
    assert {k: note["target"][k] for k in ("kind", "name", "sid")} == {"kind": "tmux", "name": "work", "sid": "abc"}
    assert n.sessions_tick([_s("idle")], t + 200) == []    # once per wait
    n.sessions_tick([_s("busy")], t + 210)                 # answered at the computer: close it on the phone
    assert n.q(ndb.get, i)["state"] == "closed"


def test_open_claude_prompt_notifies_with_only_the_question(n, monkeypatch):
    from sidus.notify import service
    monkeypatch.setattr(service, "last_reply", lambda sid: "Done the setup.\n\nWhich environment should I use?")
    session = _s("waiting")
    [i] = n.sessions_tick([session], 1000)
    note = n.q(ndb.get, i)
    assert note["title"] == "Fix the relay is waiting for you"
    assert note["target"]["ping"]["text"] == "Which environment should I use?"


def test_session_watcher_skips_quick_turns_attached_and_disabled(n, monkeypatch):
    from sidus.notify import service
    monkeypatch.setattr(service, "last_reply", lambda sid: "done")
    t = 0.0
    n.sessions_tick([_s("idle")], t)
    n.sessions_tick([_s("busy")], t + 1)
    n.sessions_tick([_s("idle")], t + 5)                   # 4 s of work
    assert n.sessions_tick([_s("idle")], t + 60) == []
    n.sessions_tick([_s("busy", 1)], t + 100)
    n.sessions_tick([_s("idle", 1)], t + 200)              # someone has it open
    assert n.sessions_tick([_s("idle", 1)], t + 300) == []
    n.set_setting("sessions", False)
    n.sessions_tick([_s("busy")], t + 400)
    n.sessions_tick([_s("idle")], t + 500)
    assert n.sessions_tick([_s("idle")], t + 600) == []


def test_session_gone_closes_note(n, monkeypatch):
    i = n.add("w", target={"kind": "tmux", "name": "work"}, target_key="tmux:work")
    n.sessions_tick([_s("idle")], 0)
    n.sessions_tick([], 10)
    assert n.q(ndb.get, i)["state"] == "closed"


# ---------- feeds ----------

def test_feed_learns_cursor_then_imports(n, tmp_path):
    feed = tmp_path / "feed.jsonl"
    feed.write_text(json.dumps({"id": 5, "level": "warn", "title": "old", "message": "x"}) + "\n")
    script = tmp_path / "feed.sh"
    script.write_text(f'#!/bin/sh\n# usage: feed --after N\ncat {feed}\n')
    script.chmod(0o755)
    assert n.feed_tick("cc", [str(script)]) == 0           # first contact: cursor only
    with feed.open("a") as f:
        f.write(json.dumps({"id": 6, "level": "error", "title": "Proxmox down", "message": "lab-pve", "push": True}) + "\n")
        f.write(json.dumps({"id": 7, "level": "info", "title": "Digest", "message": "ok", "push": False}) + "\n")
        f.write("garbage\n")
    assert n.feed_tick("cc", [str(script)]) == 2
    titles = {x["title"]: x for x in n.q(ndb.recent)}
    assert titles["Proxmox down"]["level"] == "error" and not titles["Proxmox down"]["quiet"]
    assert titles["Digest"]["quiet"] and titles["Digest"]["source"] == "cc"
    assert n.feed_tick("cc", [str(script)]) == 0           # nothing new
    assert n.feed_tick("bad", ["/nonexistent/cmd"]) == 0
    assert n.status["feeds"]["bad"]["ok"] is False


# ---------- agents ----------

def test_agent_question_reaches_phone_and_reply_goes_back(n, monkeypatch, tmp_path):
    from sidus.agents import api as agents
    from sidus.agents import db as adb
    c = agents.con()
    assert n.agents_tick() == 0                            # first call learns where the tables are
    eid = adb.add_event(c, "papershop", "Draft ready. Approve?", reply=True)
    adb.add_event(c, "papershop", "just info")
    monkeypatch.setattr(agents, "_wake", lambda name: "started")
    assert n.agents_tick() == 1
    note = next(x for x in n.q(ndb.recent) if x["target_key"] == f"agent-event:{eid}")
    assert note["level"] == "needs" and note["target"] == {"kind": "agent", "event": eid}
    assert n.answer(note["id"], "approved") is None
    assert agents.q("SELECT text FROM replies WHERE event_id = ?", (eid,))[0]["text"] == "approved"


# ---------- API ----------

def test_pair_needs_a_relay(tmp_path):
    with pytest.raises(ValueError):
        Notifier(tmp_path, relay="", feeds="").pair()


def test_api_pair_test_and_list(client, monkeypatch):
    from sidus.notify import service
    monkeypatch.setattr(service.notifier, "_http", FakeRelay())
    monkeypatch.setattr(service.notifier, "relay", "")
    assert client.post("/api/notify/pair").status_code == 409
    monkeypatch.setattr(service.notifier, "relay", "https://relay.test")
    r = client.get("/api/notify")
    assert r.status_code == 200 and r.json()["paired"] is False
    assert client.get("/api/notify/pairing").status_code == 404
    p = client.post("/api/notify/pair").json()
    assert p["qr"].startswith("sidus:1:") and len(p["code"].replace(" ", "")) == 32
    assert client.get("/api/notify/pairing").json() == p
    assert client.post("/api/notify/test").status_code == 200
    v = client.get("/api/notify").json()
    assert v["paired"] and v["notes"][0]["title"] == "Test from Sidus"
    nid = v["notes"][0]["id"]
    assert client.post(f"/api/notify/notes/{nid}/reply", json={"text": "x"}).status_code == 409
    assert client.post(f"/api/notify/notes/{nid}/dismiss").status_code == 200
    assert client.put("/api/notify/settings", json={"sessions": False}).status_code == 200
    assert client.get("/api/notify").json()["settings"]["sessions"] is False
    assert client.post("/api/notify/unpair").status_code == 200


def test_api_needs_sign_in(anon):
    assert anon.get("/api/notify").status_code == 401
    assert anon.get("/api/notify/pairing").status_code == 401


@pytest.mark.parametrize("reply, title", [
    ("I updated the docs; you can approve or reject proposals on that page.", "is waiting for you"),
    ("The change is ready.\n\nPlease approve it before I deploy.", "needs your approval"),
])
def test_session_title_needs_a_real_approval_request(n, monkeypatch, reply, title):
    from sidus.notify import service
    monkeypatch.setattr(service, "last_reply", lambda sid: reply)
    assert n.q(ndb.get, n._session_note(_s("idle")))["title"] == f"Fix the relay {title}"
