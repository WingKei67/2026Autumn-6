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
import math
import re
import statistics
import sys
import time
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
           "marks": defaultdict(list), "portfolio": [], "cancels": 0, "fees": {}, "news": [],
           "margin": [], "seat": []}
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
            elif t == "session_event" and m.get("event") == "NEWS":
                out["news"].append((ts, v, m.get("data") or {}))
            elif t == "session_event" and re.search(r"MARGIN|LIQUID", m.get("event") or ""):
                out["margin"].append((ts, v, m.get("event"), m.get("message")))
            elif t == "leaderboard" and v == "primary":
                # our seat's row, every frame: the portfolio_update stream is too sparse
                # (5 messages in the 3-hour finale) to measure P&L or drawdown on
                row = next((x for x in m.get("traders") or [] if x.get("team_id") == team), None)
                if row:
                    out["seat"].append((ts, row))
            elif t == "portfolio_update" and m.get("team_id") == team:
                out["fees"][v] = (m.get("total_fees_paid"), m.get("total_rebates_earned"))
                out["portfolio"].append((ts, v, m))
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


TELL_WINDOW_S = 4.0          # "the few ticks after each tell": 3 ticks at ~1.3 s a tick
NEWS_WINDOW_S = 30.0         # headline -> price move: the move comes within about a minute
NEWS_MOVE_S = 60.0           # realized move measured this long after the headline (primary only)
CT = -6 * 3600               # Dec 2026 is CST


def _ct(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(ts + CT))


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def _z(k: int, n: int) -> float:
    """One-sided z of k hits in n against a coin flip."""
    return (k - n / 2) / math.sqrt(n / 4) if n else float("nan")


def desk_tells(market: Path, t0: float, t1: float):
    """Replay the live TellTracker over the recording's desk prints (tick as the
    clock, as in scripts/finale_tells_study.py). Returns [(tell, ts, label_exact,
    label_window)]: the label is the side of the desk's 9+ share work exactly 3
    ticks later / first within ticks t+1..t+6 (0 = no work followed)."""
    from team.finale_tells import DESK_ID, TellTracker

    prints, tick_ts = [], {}
    with gzip.open(market, "rt") if market.suffix == ".gz" else open(market) as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            tick, ts, m = rec.get("tick"), float(rec["ts"]), rec.get("msg") or {}
            if tick is None:
                continue
            tick_ts.setdefault(tick, ts)
            if (m.get("type") == "trade_execution" and t0 <= ts <= t1
                    and DESK_ID in (m.get("buyer_id"), m.get("seller_id"))):
                prints.append((tick, m["symbol"], 1 if m["buyer_id"] == DESK_ID else -1,
                               int(m["quantity"])))
    orders: dict[tuple, int] = defaultdict(int)
    for tick, sym, side, q in prints:
        orders[(sym, tick, side)] += q
    work: dict[tuple, int] = defaultdict(int)
    for (sym, tick, side), q in orders.items():
        if q > 8:
            work[(sym, tick)] += side * q
    tr, tells = TellTracker(), []
    for tick, sym, side, q in prints:
        tells += tr.poll(float(tick)) + tr.on_print(sym, side, q, float(tick))
    tells += tr.poll(1e18)
    out = []
    for x in tells:
        t = int(round(x.t))
        exact = _sign(work.get((x.symbol, t + 3), 0))
        win = next((_sign(work[(x.symbol, k)]) for k in range(t + 1, t + 7)
                    if work.get((x.symbol, k))), 0)
        out.append((x, tick_ts.get(t, 0.0), exact, win))
    return out


def net_side(orders, sym: str, a: float, b: float, venue: str | None = None) -> tuple[int, float | None]:
    """(sign of our net order quantity on `sym` sent in [a, b], first order's ts)."""
    net, first = 0, None
    for ots, v, m in orders:
        if ots > b:
            break
        if ots < a or m.get("symbol") != sym or (venue and v != venue):
            continue
        net += int(m.get("quantity") or 0) * (1 if m.get("side") == "buy" else -1)
        first = ots if first is None else first
    return _sign(net), first


def decisions(paths: list[Path]):
    for p in paths:
        with open(p) as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def s9(d, t0, t1, ev, market: Path, dec_paths: list[Path]) -> list[str]:
    from team.finale_news import NewsModel

    orders = d["orders"]
    out = [f"block {_ct(t0)}-{_ct(t1)} CT ({t1 - t0:.0f}s) · connected "
           f"{100 * coverage(d['frames']['primary'], t0, t1):.1f}% (pass >= 80%) · venue feeds: "
           + ", ".join(f"{v} {100 * coverage(ts, t0, t1):.0f}%" for v, ts in sorted(d["frames"].items())
                       if v != "primary")]
    out += quota_line(d)

    # --- futures, liquidation, limits
    arena = [o for o in orders if str(o[2].get("symbol", "")).startswith("ARENA")]
    seat = sorted(((ts, r) for ts, r in d["seat"] if t0 <= ts <= t1), key=lambda x: x[0])
    pf = sorted((ts, v, m) for ts, v, m in d["portfolio"] if v == "primary" and t0 <= ts <= t1)
    arena_pos = max((abs(n) for _, r in seat for s, n in (r.get("positions") or {}).items()
                     if s.startswith("ARENA")), default=0)
    out.append(f"futures: {len(arena)} ARENA-10 orders sent · max |ARENA-10 position| {arena_pos} · "
               f"margin/liquidation events on our tapes: {d['margin'] or 'none'} · liquidated flag ever "
               f"true: {any(r.get('liquidated') for _, r in seat)} -> "
               f"{'deliberately flat (pass)' if not arena and not arena_pos else 'CHECK'}")

    # --- P&L and the risk carried (our seat's leaderboard row, every frame in the block)
    if seat:
        peak, mdd, mdd_pct = seat[0][1]["net_worth"], 0.0, 0.0
        for _, r in seat:
            peak = max(peak, r["net_worth"])
            mdd = max(mdd, peak - r["net_worth"])
            mdd_pct = max(mdd_pct, (peak - r["net_worth"]) / peak)
        a, b = seat[0][1], seat[-1][1]
        out.append(f"seat P&L ({len(seat)} leaderboard frames): net worth {a['net_worth']:,.0f} -> "
                   f"{b['net_worth']:,.0f} ({b['net_worth'] - a['net_worth']:+,.0f}, "
                   f"{100 * (b['net_worth'] / a['net_worth'] - 1):+.2f}%) · max drawdown {mdd:,.0f} "
                   f"({100 * mdd_pct:.2f}%) · realized {b['realized_pnl'] - a['realized_pnl']:+,.0f} · "
                   f"fees {b['total_fees_paid'] - a['total_fees_paid']:,.0f} · trades "
                   f"{b.get('trade_count', 0) - a.get('trade_count', 0)}")
    if pf:
        out.append(f"  risk carried ({len(pf)} portfolio updates): max gross "
                   f"{max(m['gross_exposure'] for _, _, m in pf):,.0f} · max leverage "
                   f"{max(m['leverage'] for _, _, m in pf):.2f} · min margin ratio "
                   f"{min(m['margin_ratio'] for _, _, m in pf):.2f}")

    # --- the desk's tells
    tells = [x for x in desk_tells(market, t0, t1) if t0 <= x[1] <= t1]
    lab = [x for x in tells if x[3]]
    view = [x for x in lab if x[0].direction]
    w_ok = sum(x[0].direction == x[3] for x in view)
    out.append(f"tells: {len(tells)} desk tells in the block · {len(lab)} followed by work within 6 ticks "
               f"({sum(1 for x in tells if x[2])} exactly 3 ticks later)")
    out.append(f"  the rule live (no orders involved): view on {len(view)} of {len(lab)} worked tells, W right "
               f"{w_ok}/{len(view)} = {100 * w_ok / max(1, len(view)):.1f}% · baseline follow-the-side "
               f"{100 * sum(x[0].side == x[3] for x in lab) / max(1, len(lab)):.1f}% (history: 84.4% / 49.6%)")
    scored = []
    for x, ts, _, w in lab:
        s, _ = net_side(orders, x.symbol, ts, ts + TELL_WINDOW_S)
        if s:
            scored.append((ts, x, s, w))
    hit = sum(s == w for _, _, s, w in scored)
    out.append(f"  our net orders within {TELL_WINDOW_S:.0f}s of a worked tell: {len(scored)} scored moments, "
               f"{hit} with the desk = {100 * hit / max(1, len(scored)):.1f}% (z {_z(hit, len(scored)):.1f}) · "
               "bar: >= 50 moments at >= 65%. Reconstruction: label = the desk's own later work.")
    edges = [t0 + 1800 * k for k in range(int((t1 - t0) // 1800) + 1)] + [t1]
    for a, b in zip(edges, edges[1:]):
        seg = [z for z in scored if a <= z[0] < b]
        vs = [x for x in view if a <= x[1] < b]
        out.append(f"    {_ct(a)}-{_ct(b)}: ours {sum(s == w for _, _, s, w in seg)}/{len(seg)} · rule "
                   f"{sum(x[0].direction == x[3] for x in vs)}/{len(vs)}")
    by_q = Counter((x.qty, s == w) for _, x, s, w in scored)
    out.append("    ours by tell size: " + "  ".join(
        f"q{q}:{by_q[(q, True)]}/{by_q[(q, True)] + by_q[(q, False)]}" for q in range(1, 9)))

    # --- the news tape (every venue's own headlines)
    model, seen, rows = NewsModel(), set(), []
    for ts, v, n in sorted(d["news"], key=lambda r: r[0]):
        if not (t0 <= ts <= t1) or (v, n.get("id")) in seen:
            continue
        seen.add((v, n.get("id")))
        sym = n.get("symbol")
        sc, src, _ = model.score(n.get("headline", ""), sym)
        tone = _sign(sc) if abs(sc) >= 0.5 else 0
        side, first = net_side(orders, sym, ts, ts + NEWS_WINDOW_S, venue=v)
        move = None
        if v == "primary":
            m0, m1 = mid_at(d["marks"].get(sym, []), ts), mid_at(d["marks"].get(sym, []), ts + NEWS_MOVE_S)
            move = _sign(m1 - m0) if m0 and m1 else None
        rows.append((ts, v, sym, tone, src, side, None if first is None else first - ts, move, n))
    dr = [r for r in rows if r[3]]
    neu = [r for r in rows if not r[3]]
    traded = [r for r in dr if r[5]]
    agree = sum(r[5] == r[3] for r in traded)
    react = sorted(r[6] for r in traded if r[6] is not None)
    out.append(f"news: {len(rows)} headlines on our venues {dict(Counter(r[1] for r in rows))} · tone from "
               f"{dict(Counter(r[4] for r in rows))} · {len(dr)} directional, {len(neu)} neutral")
    out.append(f"  directional: traded {len(traded)}/{len(dr)}, net side with the tone {agree}/{len(traded)} = "
               f"{100 * agree / max(1, len(traded)):.1f}% (bar: >= 65% of >= 20) · median reaction "
               f"{statistics.median(react) if react else float('nan'):.2f}s")
    nt = sum(1 for r in neu if r[5])
    out.append(f"  neutral: traded {nt}/{len(neu)} = {100 * nt / max(1, len(neu)):.1f}% (bar: < 40%; any order "
               f"of ours on that symbol and venue within {NEWS_WINDOW_S:.0f}s counts, strategy orders too)")
    mv = [r for r in dr if r[7]]
    out.append(f"  did the price follow the tone? primary headlines, mid {NEWS_MOVE_S:.0f}s later: "
               f"{sum(r[7] == r[3] for r in mv)}/{len(mv)} (flat excluded)")

    # --- risk guards and restarts, from the decision logs
    if dec_paths:
        blocks, starts = Counter(), []
        for r in decisions(dec_paths):
            if r.get("kind") == "block" and t0 <= r.get("ts", 0) <= t1:
                blocks[re.sub(r"[-+$\d.,%±]+", "#", r.get("reason", "?")).strip()] += 1
            elif r.get("kind") == "start":
                starts.append(r.get("ts") or 0)
        out.append(f"risk guard blocks in the block: {sum(blocks.values())} · "
                   + " · ".join(f"{k}: {n}" for k, n in blocks.most_common(8)))
        out.append(f"bot starts: {len(starts)} at " + ", ".join(_ct(s) for s in sorted(starts) if s))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("session", choices=["s7", "s8", "s9"])
    ap.add_argument("tapes", nargs="+", type=Path)
    ap.add_argument("--market", type=Path, required=True)
    ap.add_argument("--team", default="6_rings_trader_3")
    ap.add_argument("--decisions", nargs="*", type=Path, default=[],
                    help="s9: the seat's decision logs (risk-guard blocks, restarts)")
    a = ap.parse_args()
    t0, t1, ev = block(a.market)
    d = scan(a.tapes, a.team)
    print(f"=== {a.session.upper()} · {a.team} · {len(a.tapes)} tapes · market {a.market.name}")
    if a.session == "s9":
        lines = s9(d, t0, t1, ev, a.market, a.decisions)
    else:
        lines = s7(d, t0, t1, ev) if a.session == "s7" else s8(d, t0, t1, ev)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
