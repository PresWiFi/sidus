"""Where each plan window is heading, and what the open tasks may cost. Computed on read from pm.db, for the owner to look
at: it never holds or starts work, and nothing in routing reads it.

A window's rate is its rise over the last 24 h of its samples. DB.sample_plans stores only changes, so the sample before
those 24 h says where they began, if readings went on until then; if not, the rate is taken from its last reading.
Anything missing, stale or too new is None, shown as unknown."""
from __future__ import annotations

import time
from statistics import median

from . import metrics, routing
from .automation import NEW_WINDOW, STALE, get_settings
from .db import reviewed_task

LOOKBACK = 86400
MIN_SPAN = 3600       # less history than this in a window, such as just after a reset, says nothing
SPAN_PART = 7         # nor does less than this part of the window, up to LOOKBACK: a day for a weekly one
WEEK = 7 * routing.DAY
PAST = 5              # ended windows shown per limit


def predict(samples: list, pct: float, at: float, resets: float, minutes: float) -> dict | None:
    """From one window's (at, pct, seen) samples and its reading `pct` at `at`: the percent expected at reset, and when it
    reaches routing.CAP if that is before."""
    start = at - LOOKBACK
    seen = [s for s in samples if start <= s[0] < at]
    before = [s for s in samples if s[0] < start]
    if before:
        _, held, last_read = before[-1]
        seen.insert(0, (min(start, last_read), held))
    need = max(MIN_SPAN, min(LOOKBACK, minutes * 60 / SPAN_PART))
    if not seen or at - seen[0][0] < need or resets <= at:
        return None
    rate = max(0.0, (pct - seen[0][1]) / (at - seen[0][0]))
    cap_at = at if pct >= routing.CAP else at + (routing.CAP - pct) / rate if rate else None
    return {"expected": round(min(100.0, pct + rate * (resets - at)), 1),
            "cap_at": cap_at if cap_at is not None and cap_at < resets else None}


def _by_window(samples: list[dict]) -> list[tuple[float, list]]:
    """Samples split by the window they belong to: [(its reset time, [(at, pct, seen)])], oldest first."""
    out: list = []
    for s in samples:
        if not s["resets"]:
            continue
        if not out or abs(s["resets"] - out[-1][0]) > NEW_WINDOW:
            out.append((s["resets"], []))
        out[-1][1].append((s["at"], s["pct"], s["seen"] or s["at"]))
    return out


def _past(split: list, minutes: float, now: float) -> list[dict]:
    """How far off the forecast made halfway through each ended window was. `actual` is its last sample."""
    out = []
    for resets, samples in reversed(split):
        half = resets - minutes * 30
        held = [s for s in samples if s[0] <= half]
        if resets > now or not held:
            continue
        p = predict(samples, held[-1][1], half, resets, minutes)
        if p:
            actual = samples[-1][1]
            out.append({"resets": resets, "expected": p["expected"], "actual": actual,
                        "off": round(p["expected"] - actual, 1)})
        if len(out) == PAST:
            break
    return out


def windows(d, now: float) -> list[dict]:
    out = []
    for platform, found in (d.get_meta("plans") or {}).items():
        for w in found:
            split = _by_window(d.q('SELECT resets, pct, at, seen FROM plan_samples WHERE platform=? AND "window"=? ORDER BY at',
                                   (platform, w["name"])))
            resets, as_of = w.get("resets"), w.get("as_of") or 0
            fresh = bool(resets and resets > now and now - as_of < STALE.get(platform, routing.FRESH))
            same = next((s for r, s in reversed(split) if fresh and abs(r - resets) <= NEW_WINDOW), [])
            p = predict(same, w["pct"], as_of, resets, w["minutes"]) if fresh else None
            past = _past(split, w["minutes"], now)
            out.append({"platform": platform, "name": w["name"], "minutes": w["minutes"],
                        "pct": w["pct"] if fresh else None, "resets": resets if fresh else None,
                        "expected": p and p["expected"], "cap_at": p and p["cap_at"], "past": past,
                        "off": round(sum(abs(x["off"]) for x in past) / len(past), 1) if past else None})
    return out


def queue(d, now: float) -> list[dict]:
    """Open tasks times the median tokens and minutes of finished pieces, by difficulty. Reviews are in the medians."""
    pieces = metrics.collect(d, now)[0]
    tasks = d.tasks("open", limit=1_000_000)
    retried = {t["retry_of"] for t in d.tasks(limit=1_000_000)}
    open_: dict = {}
    for t in tasks:
        if not (t["thread"] or reviewed_task(t, d.task) or t["status"] == "needs_you" and t["id"] in retried):
            open_[t["difficulty"]] = open_.get(t["difficulty"], 0) + 1
    out = []
    for difficulty, n in open_.items():
        row = {"difficulty": difficulty, "open": n}
        for key in ("tokens", "minutes"):
            got = [p[key] for p in pieces if p["difficulties"] == difficulty and p[key] is not None]
            row[key] = round(n * median(got)) if got else None
        out.append(row)
    return out


def summary(d, now: float | None = None) -> dict:
    now = now or time.time()
    return {"cap": routing.CAP, "windows": windows(d, now), "queue": queue(d, now)}


def notice(r, now: float) -> None:
    """Once per weekly window: it will reach the cap before it resets. Off with the usage alerts."""
    d = r.d
    if not get_settings(d)["alerts"]:
        return
    told = d.get_meta("forecast_told") or {}
    for w in windows(d, now):
        key = f"{w['platform']}:{w['name']}"
        if (w["minutes"] != WEEK or not w["cap_at"] or w["pct"] >= routing.CAP   # already there: the usage alerts say so
                or key in told and abs(w["resets"] - told[key]) <= NEW_WINDOW):
            continue
        day = lambda t: time.strftime("%b %-d, %H:%M", time.localtime(t))  # noqa: E731
        r.notify(f"{w['name']} may fill before it resets",
                 f"At the last day's rate it reaches {routing.CAP}% around {day(w['cap_at'])}; it resets {day(w['resets'])}.")
        told[key] = w["resets"]
        d.set_meta("forecast_told", told)
