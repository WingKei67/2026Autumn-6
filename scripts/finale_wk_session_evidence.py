"""Yao Zhao — read-only session evidence for the trader_1 finale (Dec 6) from the seat's own tapes and logs.

FINALE_SESSIONS=<dir with live_* / decisions_* / finale_console_* of the seat> python scripts/finale_wk_session_evidence.py

Everything is [LIVE] (frames the venues sent to this seat, and the bot's own log), except where a line says
[DERIVED]. Covers the block 11:10:15 - 14:00:17 CT: P&L path and drawdown, account and strategy exposure, limits and
risk events, shocks / halts / IPO / futures activity and the bot's response, fees.
"""
from __future__ import annotations

import glob
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime

S = os.environ.get("FINALE_SESSIONS", "sessions")
T = os.environ.get("FINALE_TEAM", "6_rings_trader_1")
OPEN, CLOSE = datetime(2026, 12, 6, 11, 10, 15).timestamp(), datetime(2026, 12, 6, 14, 0, 17).timestamp()
hm = lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def venue_of(path: str) -> str:
    m = re.search(r"_(feed-\d+)_", path)
    return m.group(1) if m else "primary"


def frames():
    for f in sorted(glob.glob(f"{S}/live_{T}_*.jsonl")):
        v = venue_of(f)
        with open(f, "rb") as fh:
            for raw in fh:
                yield v, raw


nw = defaultdict(list)            # venue -> [(ts, net_worth, fees_paid)]
fills = []                        # (ts, venue, sym, signed qty, px)
events = Counter()
halts = Counter()
ipo_events, fut_orders, fut_pos, orders = [], 0, 0, Counter()
pu_last = {}
for v, raw in frames():
    if b'"leaderboard"' in raw and T.encode() in raw:
        r = json.loads(raw)
        me = [x for x in r["msg"].get("traders", []) if x.get("team_id") == T]
        if me and OPEN <= r["ts"] <= CLOSE:
            nw[v].append((r["ts"], float(me[0]["net_worth"]), float(me[0].get("total_fees_paid") or 0)))
    elif b'"session_event"' in raw:
        r = json.loads(raw)
        if not OPEN <= r["ts"] <= CLOSE:
            continue
        m = r["msg"]; ev = m.get("event")
        events[(v, ev)] += 1
        if ev in ("TRADING_HALT", "MARKET_HALT"):
            halts[v] += 1
        if ev and "IPO" in ev:
            ipo_events.append((hm(r["ts"]), v, ev, str(m.get("message"))[:60]))
    elif b"trade_execution" in raw and T.encode() in raw:
        r = json.loads(raw); m = r["msg"]
        if T in (m.get("buyer_id"), m.get("seller_id")) and r["ts"] <= CLOSE:
            fills.append((r["ts"], v, m["symbol"], m["quantity"] if m["buyer_id"] == T else -m["quantity"], m["price"]))
    elif b'"out": true' in raw and b'"place_order"' in raw:
        r = json.loads(raw); m = r["msg"]
        if r["ts"] <= CLOSE:
            orders[v] += 1
            if m["symbol"].startswith("ARENA"):
                fut_orders += 1
    elif b'"portfolio_update"' in raw and T.encode() in raw:
        r = json.loads(raw); m = r["msg"]
        if r["ts"] <= CLOSE:
            pu_last[v] = m
            fut_pos = max(fut_pos, max((abs(int(q)) for s, q in m["positions"].items() if s.startswith("ARENA")), default=0))

print(f"=== trader_1 finale session evidence ({S}) · block {hm(OPEN)}-{hm(CLOSE)} CT ===")
# seat equity path: sum of each venue's latest net worth, sampled whenever any venue reports
cur, path = {}, []
for ts, v, w, fee in sorted((ts, v, w, fee) for v, L in nw.items() for ts, w, fee in L):
    cur[v] = (w, fee)
    if len(cur) == 3:
        path.append((ts, sum(x[0] for x in cur.values()), sum(x[1] for x in cur.values())))
if path:
    peak, mdd, mdd_t = path[0][1], 0.0, None
    for ts, w, _ in path:
        peak = max(peak, w)
        if peak - w > mdd:
            mdd, mdd_t = peak - w, ts
    print(f"[LIVE] seat net worth (3 venues, exchange leaderboard, incl. granted inventory): {path[0][1]:,.0f} at {hm(path[0][0])} -> "
          f"{path[-1][1]:,.0f} at {hm(path[-1][0])} ({path[-1][1] - path[0][1]:+,.0f}) · max drawdown {mdd:,.0f} "
          f"({100 * mdd / peak:.2f} % of peak) at {hm(mdd_t)} · fees paid {path[-1][2] - path[0][2]:,.2f}")
    for v in sorted(nw):
        L = nw[v]
        print(f"   {v:9} net worth {L[0][1]:,.0f} -> {L[-1][1]:,.0f} · min {min(x[1] for x in L):,.0f} · max {max(x[1] for x in L):,.0f}")
# bot session P&L path (own fills) from the decision logs
st = []
for f in sorted(glob.glob(f"{S}/decisions_{T}_*.jsonl")):
    with open(f, "rb") as fh:
        for raw in fh:
            if b'"state"' in raw:
                try:
                    r = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                # only samples with all three venues connected: a restarted process that has restored its books but
                # has no quotes yet values the restored shorts at cash only (a meaningless +$50k for a few seconds)
                if (r.get("kind") == "state" and r["ts"] <= CLOSE and len(r.get("conn") or {}) == 3
                        and all(c.get("up") for c in r["conn"].values())):
                    st.append((r["ts"], float(r["risk"]["session_pnl"]), r["risk"]))
st.sort(key=lambda x: x[0])
if st:
    peak, mdd = st[0][1], 0.0
    for _, p, _ in st:
        peak = max(peak, p); mdd = max(mdd, peak - p)
    low = min(st, key=lambda x: x[1])
    print(f"[LIVE] bot session P&L (own fills, risk layer): final {st[-1][1]:,.2f} · low {low[1]:,.2f} at {hm(low[0])} · "
          f"max drawdown from peak {mdd:,.2f} · {len(st)} state samples")
# strategy (own fills) position by venue/symbol at the close, and fills by hour [DERIVED]
book = defaultdict(int)
for ts, v, s, q, px in sorted(fills):
    book[(v, s)] += q
per_hour = Counter(datetime.fromtimestamp(ts).strftime("%H") for ts, *_ in fills)
print(f"[DERIVED] our fills in the block: {len(fills)} ({dict(sorted(per_hour.items()))} by hour) · orders sent {dict(orders)}")
print(f"[DERIVED] strategy positions at the close (own fills only): " + ", ".join(f"{v}:{s} {q:+d}" for (v, s), q in sorted(book.items()) if q))
for v, m in sorted(pu_last.items()):
    pos = {s: int(q) for s, q in m["positions"].items() if q}
    print(f"[LIVE] {v} last PortfolioUpdate before the close: positions {pos} · margin_ratio {m.get('margin_ratio')} · liquidated {m.get('liquidated')}")
# limits and risk events from the decision logs and consoles
blk, kills = Counter(), []
for f in sorted(glob.glob(f"{S}/decisions_{T}_*.jsonl")):
    with open(f, "rb") as fh:
        for raw in fh:
            if b'"block"' in raw:
                try:
                    r = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if r.get("kind") == "block" and r["ts"] <= CLOSE:
                    why = str(r.get("reason")).split(" (")[0].split(" outside")[0]
                    blk[re.sub(r"[\d.,$]+", "#", why)[:40]] += 1
for f in sorted(glob.glob(f"{S}/finale_console_{T}_*.log")):
    for line in open(f, errors="replace"):
        if re.search(r"KILL SWITCH ON \(auto|session soft stop|session stop|position stop .* flattening", line) and line[:8] <= "14:00:17":
            kills.append(line[:8] + " " + line[18:120].strip())
print("[LIVE] risk-layer refusals by reason (all processes): " + ", ".join(f"{k}={n}" for k, n in blk.most_common(12)))
print(f"[LIVE] risk events: auto-kill / session stop: {[k for k in kills if 'KILL' in k or 'session' in k]}")
print(f"[LIVE] position-stop triggers: {sum('position stop' in k for k in kills)}")
gap = Counter()
for f in sorted(glob.glob(f"{S}/finale_console_{T}_*.log")):
    for line in open(f, errors="replace"):
        if line[:8] <= "14:00:17" and "RISK REDUCE-ONLY" in line and ": gap " in line:
            gap[line.split("on ")[-1].strip()] += 1
print(f"[LIVE] shock response: one-update price gaps that put a symbol in reduce-only for 60 s: {sum(gap.values())} "
      f"{dict(gap)} · refusals because the symbol/market was halted: {blk.get('halted', 0)} · re-entry waits after a "
      f"resume: {sum(n for k, n in blk.items() if k.startswith('re-entry'))}")
# market structure: shocks, halts, IPO, futures
evs = Counter()
for (v, ev), n in events.items():
    evs[ev] += n
print("[LIVE] session events in the block (all venues): " + ", ".join(f"{k}={n}" for k, n in evs.most_common(14)))
print(f"[LIVE] trading halts by venue: {dict(halts)} · IPO events: {ipo_events or 'none'}")
print(f"[LIVE] ARENA-10 futures: orders sent {fut_orders} · max |position| {fut_pos} (policy: flat)")

# ── P&L variability, transaction costs and failure attribution (seat-level: 6_rings_trader_1 only) ──────────────
def per_minute(series):
    """last value in each clock minute -> list of minute-to-minute changes"""
    last = {}
    for ts, v in series:
        last[int(ts // 60)] = v
    keys = sorted(last)
    return [last[b] - last[a] for a, b in zip(keys, keys[1:]) if b == a + 1]


def sd(xs):
    m = sum(xs) / len(xs)
    return (sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) ** 0.5


for name, ser in (("seat net worth (incl. inventory)", [(t, w) for t, w, _ in path]), ("bot session P&L (own fills)", [(t, p) for t, p, _ in st])):
    d = per_minute(ser)
    if len(d) > 2:
        print(f"[DERIVED] {name}: 1-minute changes n={len(d)} · sd {sd(d):,.0f} · worst {min(d):,.0f} · best {max(d):,.0f}")
halves = defaultdict(list)
for t, p, _ in st:
    halves[datetime.fromtimestamp(t).strftime("%H") + (":00" if datetime.fromtimestamp(t).minute < 30 else ":30")].append(p)
seq = sorted(halves.items())
print("[DERIVED] bot session P&L change per half hour: " + ", ".join(
    f"{k} {v[-1] - (seq[i - 1][1][-1] if i else v[0]):+,.0f}" for i, (k, v) in enumerate(seq)))
# costs from our own fills (taker fee paid, maker rebate earned) and turnover
cost = defaultdict(lambda: [0.0, 0.0, 0.0, 0])            # venue -> [turnover, fees, rebates, fills]
for v, raw in frames():
    if b"trade_execution" in raw and T.encode() in raw:
        r = json.loads(raw); m = r["msg"]
        if T in (m.get("buyer_id"), m.get("seller_id")) and r["ts"] <= CLOSE:
            c = cost[v]; c[0] += m["quantity"] * m["price"]; c[3] += 1
            if m.get("taker_id") == T:
                c[1] += float(m.get("fee") or 0)
            elif m.get("maker_id") == T:
                c[2] += float(m.get("maker_rebate") or 0)
tot = [sum(c[i] for c in cost.values()) for i in range(4)]
print(f"[LIVE] our fills: turnover ${tot[0]:,.0f} · taker fees ${tot[1]:,.2f} · maker rebates ${tot[2]:,.2f} · "
      f"net cost {1e4 * (tot[1] - tot[2]) / max(1, tot[0]):.1f} bp of turnover · {tot[3]} fills · by venue " +
      ", ".join(f"{v}: ${c[0]:,.0f} / fees ${c[1]:,.2f}" for v, c in sorted(cost.items())))
# P&L attribution of our own fills by symbol at the close (cash + position x last venue mid)
mid = {}
for v, raw in frames():
    if b'"book_snapshot"' in raw:
        r = json.loads(raw)
        if r["ts"] > CLOSE:
            continue
        m = r["msg"]
        if m["bids"] and m["asks"] and m["bids"][0][0] < m["asks"][0][0]:
            mid[(v, m["symbol"])] = 0.5 * (m["bids"][0][0] + m["asks"][0][0])
pnl = defaultdict(float)
for ts, v, s, q, px in fills:
    pnl[(v, s)] -= q * px
for (v, s), q in book.items():
    pnl[(v, s)] += q * mid.get((v, s), mid.get(("primary", s), 0.0))
by_sym = defaultdict(float)
for (v, s), x in pnl.items():
    by_sym[s] += x
ranked = sorted(by_sym.items(), key=lambda kv: kv[1])
print("[DERIVED] own-fill P&L by symbol at the close, before fees (worst first): " + ", ".join(f"{s} {x:+,.0f}" for s, x in ranked))
# why directional headlines got no reaction
news_in, news_act, blocks = [], [], []
for f in sorted(glob.glob(f"{S}/decisions_{T}_*.jsonl")):
    p = os.path.basename(f)
    with open(f, "rb") as fh:
        for raw in fh:
            if b'"finale"' in raw or b'"block"' in raw:
                try:
                    r = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                r["_p"] = p
                if r.get("kind") == "finale" and r.get("what") == "news_in" and r.get("decision") != "none" and r["ts"] <= CLOSE:
                    news_in.append(r)
                elif r.get("kind") == "finale" and r.get("what") == "news":
                    news_act.append(r)
                elif r.get("kind") == "block":
                    blocks.append(r)
seen, why = set(), Counter()
for r in sorted(news_in, key=lambda x: x["ts"]):
    key = (r["venue"], (r.get("headline") or "").lower())
    if key in seen:
        continue
    seen.add(key)
    a = [x for x in news_act if x["_p"] == r["_p"] and x["venue"] == r["venue"] and str(x.get("id")) == str(r.get("id"))]
    if any(x.get("sent") for x in a):
        why["sent"] += 1
        continue
    b = [x for x in blocks if x.get("venue") == r["venue"] and x.get("symbol") == r.get("symbol") and 0 <= x["ts"] - r["ts"] < 2]
    reason = str(b[0]["reason"]).split(" (")[0].split(" outside")[0] if b else ("no order formed (no two-sided quote, throttle or "
                                                                                 "duplicate)" if not a else "refused, no reason logged")
    why[re.sub(r"[\d.,$]+", "#", reason)[:48]] += 1
print("[LIVE] directional headlines (each once) by outcome: " + ", ".join(f"{k}={n}" for k, n in why.most_common()))
