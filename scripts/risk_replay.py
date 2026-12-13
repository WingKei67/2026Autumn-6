#!/usr/bin/env python
"""scripts/risk_replay.py — replay evidence for RISK.md.

Reads a recorded session — our live tape (sessions/live_<team>_<stamp>.jsonl:
every frame we received plus every order we sent, the same {"ts", "msg"} lines
scripts/replay_session.py serves) or an exchange recording — and prints:

  1. the scenario timeline: halts / resumes / shocks / LULD-relevant events,
     the IPO, calendar events, with OUR orders, fills and rejects in between;
  2. the Part A checks: orders sent into a halted symbol, rejects, the largest
     |position| against the scenario limit, a bid in the IPO, connected share
     of the block (gaps between frames);
  3. a counterfactual: the same frames pushed through team/risk.RiskManager,
     i.e. which of the orders actually sent the week-9 risk layer would have
     cut or blocked, and why.

Usage:
    PYTHONPATH=engine:. python scripts/risk_replay.py sessions/live_6_rings_trader_3_20261106_153934.jsonl
    ... --team 6_rings_trader_3 --quiet      (no per-line timeline, checks only)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

from team.risk import PRIMARY, RiskLimits, RiskManager  # noqa: E402

SHOW = {"SESSION_PREOPEN", "SESSION_OPEN", "SESSION_CLOSED", "TRADING_HALT", "TRADING_RESUMED",
        "MARKET_HALT", "MARKET_RESUMED", "SHOCK", "CALENDAR_EVENT", "IPO_OPEN", "IPO_PRICED",
        "IPO_LISTED", "SSR_ON", "SSR_OFF", "LIQUIDATION", "MARGIN_CALL", "FLASH"}
GAP_S = 5.0          # no frame for this long: count it as disconnected


def load(path: Path) -> list[tuple[float, dict]]:
    out = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
                out.append((float(r["ts"]), r["msg"]))
            except (ValueError, KeyError, TypeError):
                continue
    return out


def guess_team(rows) -> str:
    for _, m in rows:
        if m.get("type") == "place_order" and m.get("team_id"):
            return m["team_id"]
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tape")
    ap.add_argument("--team", default="")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    rows = load(Path(a.tape))
    if not rows:
        sys.exit("no frames")
    team = a.team or guess_team(rows)
    t0 = rows[0][0]

    clock = [t0]
    rm = RiskManager(RiskLimits(), clock=lambda: clock[0])
    rm.on_connect(PRIMARY)

    halted: dict[str, float] = {}
    pos: dict[str, int] = {}
    max_pos: dict[str, int] = {}
    limit = None
    open_t = close_t = None
    n_orders = n_into_halt = n_rejects = 0
    ipo_bids = []
    rejects = Counter()
    risk_cut = []
    last_ts = None
    gap = 0.0

    def line(ts, txt):
        if not a.quiet:
            print(f"t+{ts - t0:7.1f}s  {txt}")

    for ts, m in rows:
        clock[0] = ts
        if last_ts is not None and ts - last_ts > GAP_S and open_t and not close_t:
            gap += ts - last_ts
            line(ts, f"-- no frames for {ts - last_ts:.0f}s (disconnected / restarted)")
        last_ts = ts
        typ = m.get("type")
        if typ == "book_snapshot":
            b = m["bids"][0][0] if m.get("bids") else None
            k = m["asks"][0][0] if m.get("asks") else None
            rm.on_quote(PRIMARY, m["symbol"], b, k, m.get("ref_price"))
        elif typ == "session_event":
            ev, d = m.get("event"), m.get("data") or {}
            rm.on_event(PRIMARY, ev, d)
            if ev == "SESSION_OPEN":
                open_t = open_t or ts
                limit = (d.get("scenario") or {}).get("position_limit") or limit
            if ev == "SESSION_CLOSED":
                close_t = ts
            if ev == "TRADING_HALT" and d.get("symbol"):
                halted[d["symbol"]] = ts
            if ev == "TRADING_RESUMED" and d.get("symbol"):
                halted.pop(d["symbol"], None)
            if ev in ("SESSION_PREOPEN", "SESSION_CLOSED"):
                halted.clear()
            if ev in SHOW:
                extra = {k: d[k] for k in ("symbol", "pct", "duration", "reason", "offer_price",
                                           "affected", "level") if k in d}
                if "affected" in extra and len(extra["affected"]) > 3:
                    extra["affected"] = f"{len(extra['affected'])} symbols"
                line(ts, f"EVENT {ev} {json.dumps(extra)}")
        elif typ == "portfolio_update" and m.get("team_id") == team:
            pos = {s: int(q) for s, q in (m.get("positions") or {}).items()}
            for s, q in pos.items():
                max_pos[s] = max(max_pos.get(s, 0), abs(q))
        elif typ == "trade_execution" and team in (m.get("buyer_id"), m.get("seller_id")):
            side = "buy" if m["buyer_id"] == team else "sell"
            fee = m.get("fee", 0.0) if m.get("taker_id") == team else -m.get("maker_rebate", 0.0)
            rm.on_fill(PRIMARY, m["symbol"], side, int(m["quantity"]), float(m["price"]), fee)
            q = pos.get(m["symbol"], 0) + (m["quantity"] if side == "buy" else -m["quantity"])
            pos[m["symbol"]] = q
            max_pos[m["symbol"]] = max(max_pos.get(m["symbol"], 0), abs(q))
            line(ts, f"  FILL {side} {m['quantity']} {m['symbol']} @ {m['price']:.2f}")
        elif typ == "place_order":
            n_orders += 1
            sym = m["symbol"]
            into = sym in halted
            n_into_halt += into
            d = rm.check(PRIMARY, sym, m["side"], int(m["quantity"]), float(m["price"]), {PRIMARY: pos})
            if d.qty < int(m["quantity"]):
                risk_cut.append((ts, m, d))
            rm.on_order_sent(PRIMARY, sym, m["side"], int(m["quantity"]), float(m["price"]))
            line(ts, f"  ORDER {m['side']} {m['quantity']} {sym} @ {m['price']:.2f} {m.get('order_type')}"
                     + ("  <-- INTO A HALT" if into else "")
                     + (f"  [w9 risk: {d.qty} ({d.reason})]" if d.qty < int(m["quantity"]) else ""))
        elif typ == "ipo_subscribe":
            ipo_bids.append(m)
            line(ts, f"  IPO BID {m['quantity']} {m['symbol']} max {m['max_price']:.2f}")
        elif typ == "error":
            n_rejects += 1
            rejects[m.get("code")] += 1
            rm.on_reject(PRIMARY, m.get("code", ""), m.get("message", ""), None)
            line(ts, f"  REJECT [{m.get('code')}] {m.get('message')}")
        rm.tick()

    span = ((close_t or rows[-1][0]) - (open_t or t0)) or 1.0
    print("\n=== Part A checks", Path(a.tape).name, "team", team or "?")
    print(f"block: {span:.0f}s from SESSION_OPEN, frames missing {gap:.0f}s "
          f"-> connected {100 * (1 - gap / span):.1f}% of what this tape covers")
    print(f"orders sent: {n_orders}; into a halted symbol: {n_into_halt}; rejects: {n_rejects} {dict(rejects)}")
    worst = max(max_pos.items(), key=lambda kv: kv[1]) if max_pos else ("-", 0)
    print(f"largest |position|: {worst[1]} {worst[0]} (scenario limit {limit or '?'} per team, "
          f"w9 cap {rm.pos_cap} per seat)")
    print(f"IPO bids: {[(b['symbol'], b['quantity'], b['max_price']) for b in ipo_bids] or 'none'}")
    print("\n=== Counterfactual: the week-9 risk layer on these frames")
    print(f"orders it would have cut or blocked: {len(risk_cut)} of {n_orders}")
    for ts, m, d in risk_cut[:20]:
        print(f"  t+{ts - t0:7.1f}s {m['side']} {m['quantity']} {m['symbol']} -> {d.qty} ({d.reason})")
    print(f"halts it saw: {sum(1 for _, m in rows if m.get('event') == 'TRADING_HALT')}, "
          f"blocks by reason: {dict(rm.n_blocked) or 'none'}")
    print(f"kill switch: {'ON — ' + rm.kill_reason if rm.killed else 'never tripped'}; "
          f"session P&L of our fills ${rm.session_pnl():,.2f}")


if __name__ == "__main__":
    main()
