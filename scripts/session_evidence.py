#!/usr/bin/env python
"""Part A evidence for sessions 7 and 8, from what was recorded — not from a
description of what the bot was meant to do.

Inputs are the seat's own live tapes (sessions/live_<team>_<stamp>.jsonl:
every frame received plus every order sent, `"out": true`; one tape per
connection, and on Nov 20 one per secondary venue, live_<team>_feed-<port>_*)
and, for the block's boundaries, the course's market recording.

    PYTHONPATH=engine:. python scripts/session_evidence.py s7 \\
        --market ~/Desktop/.../session_week07_20261113_214028_market.jsonl.gz \\
        sessions/live_6_rings_trader_3_20261113_15*.jsonl
    PYTHONPATH=engine:. python scripts/session_evidence.py s8 \\
        --market ~/Desktop/.../session_week08_20261120_214022_market.jsonl.gz \\
        sessions/live_6_rings_trader_3_20261120_15*.jsonl \\
        sessions/live_6_rings_trader_3_feed-87*_20261120_15*.jsonl

Session 7 checks: quota rejects / messages, flash reactions (an order on the
flashed symbol within 5 s), connected share of the block, the fee and
cancellation-fee bill. Session 8: orders per venue, lead-lag orders (the
week-8 LinkDetector re-run on the tape's leader marks; an order on the
follower, in the trigger's direction, before the lag ran out) and whether the
follower then moved that way, the LUNA indication, connected share.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

GAP_S = 5.0                  # no frame for this long: disconnected
FLASH_WINDOW_S = 5.0


def frames(path: Path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            yield float(rec["ts"]), bool(rec.get("out")), rec.get("msg") or {}


def venue_of(path: Path) -> str:
    m = re.search(r"_(feed-\d+)_", path.name)
    return m.group(1) if m else "primary"


def block(market: Path) -> tuple[float, float, dict]:
    """(open ts, close ts, events) from the course recording."""
    t_open = t_close = None
    ev = defaultdict(list)
    for ts, _, m in frames(market):
        if m.get("type") == "session_event":
            e = m.get("event")
            ev[e].append((ts, m.get("data") or {}))
            if e == "SESSION_OPEN" and t_open is None:
                t_open = ts
        t_close = ts
    return t_open, t_close, ev


def coverage(times: list[float], t0: float, t1: float) -> float:
    """Share of [t0, t1] with a frame no more than GAP_S apart."""
    ts = sorted(t for t in times if t0 <= t <= t1)
    if not ts:
        return 0.0
    up, prev = 0.0, None
    for t in [t0] + ts + [t1]:
        if prev is not None and t - prev <= GAP_S:
            up += t - prev
        prev = t
    return up / (t1 - t0)


def scan(paths: list[Path], team: str):
    """Everything the checks need, one pass over each tape."""
    out = {"orders": [], "rejects": [], "flashes": [], "frames": defaultdict(list), "ipo": [],
           "marks": defaultdict(list), "portfolio": [], "cancels": 0, "fees": {}}
    for p in paths:
        v = venue_of(p)
        for ts, is_out, m in frames(p):
            t = m.get("type")
            if is_out:
                if t == "place_order":
                    out["orders"].append((ts, v, m))
                elif t == "ipo_subscribe":
                    out["ipo"].append((ts, v, m))
                elif t == "cancel_order":
                    out["cancels"] += 1
                continue
            out["frames"][v].append(ts)
            if t == "error":
                out["rejects"].append((ts, v, m))
            elif t == "session_event" and m.get("event") == "FLASH" and v == "primary":
                out["flashes"].append((ts, m.get("data") or {}))
            elif t == "session_event" and m.get("event") == "IPO_SUB_RESULT":
                out["ipo"].append((ts, v, {"result": m.get("message")}))
            elif t == "book_snapshot" and v == "primary":
                bids, asks = m.get("bids") or [], m.get("asks") or []
                mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else None
                out["marks"][m["symbol"]].append((ts, m.get("ref_price") or 0.0, mid))
            elif t == "portfolio_update" and m.get("team_id") == team:
                out["fees"][v] = (m.get("total_fees_paid"), m.get("total_rebates_earned"))
    out["orders"].sort(key=lambda x: x[0])
    return out


def mid_at(series: list[tuple[float, float, float | None]], ts: float) -> float | None:
    last = None
    for t, _, mid in series:
        if t > ts:
            break
        if mid:
            last = mid
    return last


def quota_line(d) -> list[str]:
    sent = Counter(v for _, v, _ in d["orders"])
    quota = Counter(v for _, v, m in d["rejects"]
                    if "QUOTA" in (m.get("code") or "") or "quota" in (m.get("message") or "").lower())
    codes = Counter((v, m.get("code")) for _, v, m in d["rejects"])
    total = sum(sent.values())
    return [f"orders sent: {total} {dict(sent)}",
            (f"quota rejects: {sum(quota.values())} = {100 * sum(quota.values()) / max(1, total):.1f}% of "
             f"messages (pass < 5%) · all rejects by code: {dict(codes) or 'none'}")]


def s7(d, t0, t1, ev) -> list[str]:
    out = [(f"block {t1 - t0:.0f}s · connected {100 * coverage(d['frames']['primary'], t0, t1):.1f}% "
            "(pass >= 80%)")]
    out += quota_line(d)
    react = []
    for ts, data in d["flashes"]:
        sym = data.get("symbol")
        o = next(((ots, m) for ots, v, m in d["orders"]
                  if v == "primary" and m["symbol"] == sym and 0 <= ots - ts <= FLASH_WINDOW_S), None)
        react.append((sym, round(o[0] - ts, 2) if o else None,
                      f"{o[1]['side']} {o[1]['quantity']} @ {o[1]['price']}" if o else "-"))
    hit = [r for r in react if r[1] is not None]
    out.append(f"flashes: {len(react)} seen · acted on {len(hit)} within {FLASH_WINDOW_S:.0f}s "
               f"({100 * len(hit) / max(1, len(react)):.0f}%, pass >= 25%) · median reaction "
               f"{statistics.median(r[1] for r in hit) if hit else float('nan'):.2f}s")
    out += [f"  FLASH {s}: {f'{t:.2f}s' if t is not None else 'no order'} {o}" for s, t, o in react]
    out.append(f"cancel messages sent: {d['cancels']} (every order is an IOC: nothing rests, "
               "so there is nothing to cancel and no cancellation fee)")
    out.append(f"fees (last portfolio update, season to date): {d['fees']}")
    out.append(f"purchase window 2 (UPGRADE_PURCHASED in the recording): "
               f"{[x[1].get('team') for x in ev.get('UPGRADE_PURCHASED', [])] or 'none'}")
    return out


def s8(d, t0, t1, ev) -> list[str]:
    from team.trader_w8 import LINK_WARMUP_S, LINKS, LinkDetector

    out = [f"block {t1 - t0:.0f}s · connected {100 * coverage(d['frames']['primary'], t0, t1):.1f}% "
           "(pass >= 80%) · venue feeds: "
           + ", ".join(f"{v} {100 * coverage(ts, t0, t1):.0f}%" for v, ts in sorted(d["frames"].items())
                       if v != "primary")]
    out += quota_line(d)
    by_venue = Counter(v for _, v, _ in d["orders"])
    out.append(f"both venues: primary {by_venue.get('primary', 0)} + secondary "
               f"{sum(n for v, n in by_venue.items() if v != 'primary')} orders "
               f"({'pass' if by_venue.get('primary') and len(by_venue) > 1 else 'FAIL'})")

    # re-run the live detector on the tape's leader marks (same code, same thresholds)
    det = LinkDetector(LINKS)
    stream = sorted((ts, sym, ref) for sym, xs in d["marks"].items() for ts, ref, _ in xs
                    if sym in det.by_leader)
    triggers = []
    for ts, sym, ref in stream:
        for ln, r in det.update(sym, ref, ts):
            if ts - t0 >= LINK_WARMUP_S:
                triggers.append((ts, ln, "buy" if ln.sign * r > 0 else "sell", r))
    link_orders, used = [], set()
    for ts, ln, side, r in triggers:
        for i, (ots, v, m) in enumerate(d["orders"]):
            if i in used or m["symbol"] != ln.follower or m["side"] != side:
                continue
            if 0 <= ots - ts <= ln.lag:
                used.add(i)
                f = d["marks"].get(ln.follower, [])
                m0, m1 = mid_at(f, ots), mid_at(f, ots + ln.lag)
                right = None if not (m0 and m1) or m0 == m1 else ((m1 > m0) == (side == "buy"))
                link_orders.append((ots, v, ln, side, round(ots - ts, 2), r, right))
                break
    n, judged = len(link_orders), [x for x in link_orders if x[6] is not None]
    won = sum(1 for x in link_orders if x[6])
    out.append(f"lead-lag: {len(triggers)} leader moves past the live thresholds after the warm-up · "
               f"{n} follower orders in the predicted direction within the lag (pass >= 10) · "
               f"follower then moved our way in {won} of {n} ({100 * won / max(1, n):.1f}%, flat counted "
               f"as wrong) or {won} of {len(judged)} non-flat ({100 * won / max(1, len(judged)):.1f}%); "
               f"pass >= 60%. This is our reconstruction from the tape, not the grader's own metric.")
    for ots, v, ln, side, dt, r, right in link_orders:
        out.append(f"  {ln.label()} leader {1e4 * r:+.1f}bp -> {side} {ln.follower} on {v} {dt}s later; "
                   f"follower {'with us' if right else 'against us' if right is False else 'flat'}")
    trig_by = Counter(ln.label() for _, ln, _, _ in triggers)
    out.append(f"  triggers by link: {dict(trig_by)}")
    luna = ev.get("IPO_PRICED", [])
    out.append(f"LUNA indication: {[m for _, _, m in d['ipo']] or 'NONE'}")
    if luna:
        out.append(f"  priced: {luna[0][1].get('offer_price')} (range {luna[0][1].get('offer_range')})")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("session", choices=["s7", "s8"])
    ap.add_argument("tapes", nargs="+", type=Path)
    ap.add_argument("--market", type=Path, required=True)
    ap.add_argument("--team", default="6_rings_trader_3")
    a = ap.parse_args()
    t0, t1, ev = block(a.market)
    d = scan(a.tapes, a.team)
    print(f"=== {a.session.upper()} · {a.team} · {len(a.tapes)} tapes · market {a.market.name}")
    print("\n".join(s7(d, t0, t1, ev) if a.session == "s7" else s8(d, t0, t1, ev)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
