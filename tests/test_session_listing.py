import os
import threading
import time

import psutil

from sidus import tmux
from sidus.pm.adapters.base import processes


def test_proc_is_read_once_per_listing(monkeypatch):
    calls = []
    real = psutil.process_iter
    monkeypatch.setattr(psutil, "process_iter", lambda *a: calls.append(1) or real(*a))
    scan = {}
    for _ in range(20):
        found = processes(os.getppid(), scan)
    assert len(calls) == 1
    assert {os.getppid(), os.getpid()} <= {p.pid for p in found}
    assert processes(-1, scan) == []


def test_identical_listings_do_not_run_at_once(monkeypatch):
    running, most, count = [], [], []

    def slow(with_live):
        running.append(1)
        count.append(1)
        most.append(len(running))
        time.sleep(0.2)
        running.pop()
        return [{"name": "a"}]

    monkeypatch.setattr(tmux, "_list_sessions", slow)
    got = []
    threads = [threading.Thread(target=lambda: got.append(tmux.list_sessions())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(most) == 1 and len(count) <= 2 and len(got) == 8
    got[0][0]["name"] = "changed"
    assert got[1][0]["name"] == "a"                  # each caller has its own copy
    tmux.list_sessions()
    assert len(count) <= 3                           # a later call lists again, not a cached one
