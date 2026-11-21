"""
week6/event_rider_backtest.py — replay a session tape through MyTrader.signals()
with a REALISTIC order round trip.

Why this exists: on Nov 6 the week-2 event backtester (0.25 s, one order per
tick, long-only) said the event rider makes +$465…+$2,663 per tape; live it
lost ~$200. The live log showed what the old harness leaves out:

  * the venue answered orders 2–6 s after we sent them at event time
  * the taker fee was 40 bps, not 30
  * several orders per pass, shorts, IOC fills spread over seconds

Model
-----
  * an order sent at t is matched against the book standing at t + latency
    (sweeping every level up to its limit; liquidity we took from a snapshot
    is not available again until the next snapshot)
  * its OrderAck and fills reach the bot at t + 2 × latency  (out and back)
  * shorts allowed down to −cap; halted symbols never fill
  * session events reach the bot `--event-latency` seconds late

Run
---
    python week6/event_rider_backtest.py sessions/<tape>.jsonl [...] \\
        --latency 0.25 1 2 4 --fee 0.004

The tape already contains everyone else's orders, so the competition for the
touch is in the book we match against — but our own orders do not move it.
"""

from __future__ import annotations

import argparse
import json
import logging
import pathlib
import sys
from dataclasses import dataclass, field

_root = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(_root / "engine"), str(_root)]

from shared.messages import BookSnapshot, TradeExecution   # noqa: E402
from trader.trader import MarketData                        # noqa: E402


@dataclass
class _Portfolio:
    """What MyTrader reads: cash, positions, can_buy, net_worth."""

    cash: float
    positions: dict = field(default_factory=dict)
    marks: dict = field(default_factory=dict)

    def can_buy(self, symbol, qty, price):
        return self.cash >= qty * price

    def net_worth(self, *_a):
        return self.cash + sum(q * self.marks.get(s, 0.0) for s, q in self.positions.items())


@dataclass
class Fill:
    ts: float
    symbol: str
    side: str
    qty: int
    price: float
    fee: float


class _NoRisk:
    """--no-risk: a pass-through in place of team.risk.RiskManager (A/B against the risk layer)."""

    events: list = []

    def check_order(self, symbol, side, qty, *a, **k):
        from team.risk import Decision
        return Decision(int(qty))

    def forced_exits(self):
        return {}

    def evaluate(self, *a, **k):
        return []

    def on_fill(self, *a, **k):
        pass

    def on_halt(self, *a, **k):
        pass

    def on_resume(self, *a, **k):
        pass

    def poll_control(self):
        return None


def run(path: pathlib.Path, latency: float, fee: float, cash: float = 240_000.0,
        cap: int = 300, tick: float = 0.1, event_latency: float = 0.1, no_risk: bool = False):
    import team.trader as T
    T.SEAT_POSITION_CAP = cap
    bot = T.MyTrader()
    if no_risk:
        bot.risk = _NoRisk()
    clock = {"t": 0.0}
    bot.now = lambda: clock["t"]
    bot.taker = fee
    bot._ttl = max(T.INFLIGHT_TTL_S, 3 * 2 * latency)   # live: _Bot widens it to 3 × p90 round trip
    market = MarketData()
    pf = _Portfolio(cash)                              # the venue's truth (P&L)
    view = _Portfolio(cash, marks=pf.marks)            # what the bot knows: updated when replies arrive
    books: dict[str, tuple[list, list]] = {}
    used: dict[tuple[str, str], int] = {}
    orders: list[tuple[float, object]] = []           # (match at, Signal)
    replies: list[tuple[float, str, object]] = []     # (deliver at, kind, payload)
    events: list[tuple[float, dict]] = []
    fills: list[Fill] = []
    is_open, next_tick = False, 0.0

    def match(sig) -> list[tuple[int, float]]:
        bids, asks = books.get(sig.symbol, ([], []))
        if sig.symbol in bot._halted:
            return []
        levels = asks if sig.side == "buy" else bids
        ok = (lambda p: p <= sig.price) if sig.side == "buy" else (lambda p: p >= sig.price)
        skip, out, want = used.get((sig.symbol, sig.side), 0), [], int(sig.quantity)
        for px, q in levels:
            if want <= 0 or not ok(px):
                break
            q = int(q)
            if skip >= q:
                skip -= q
                continue
            q, skip = q - skip, 0
            take = min(q, want)
            out.append((take, float(px)))
            want -= take
        if out:
            used[(sig.symbol, sig.side)] = used.get((sig.symbol, sig.side), 0) + sum(q for q, _ in out)
        return out

    def place(sig):
        pos = view.positions.get(sig.symbol, 0)
        if sig.side == "buy":
            qty = min(sig.quantity, max(0, cap - pos))
        else:
            qty = min(sig.quantity, max(0, pos + cap) if not bot.is_ssr(sig.symbol) else max(0, pos))
        if qty <= 0 or sig.symbol in bot._inflight:
            return
        sig = sig.model_copy(update={"quantity": qty})
        bot.on_sent(sig)
        orders.append((clock["t"] + latency, (sig, bot._seq)))

    for line in open(path):
        rec = json.loads(line)
        msg = rec.get("msg") or {}
        kind = msg.get("type")
        if kind not in ("book_snapshot", "trade_execution", "session_event"):
            continue
        clock["t"] = ts = float(rec["ts"])
        if kind == "book_snapshot":
            snap = BookSnapshot.model_validate(msg)
            market.update_book(snap)
            books[snap.symbol] = (snap.bids, snap.asks)
            used.pop((snap.symbol, "buy"), None)
            used.pop((snap.symbol, "sell"), None)
            if snap.ref_price:
                bot._refs[snap.symbol] = snap.ref_price
            if snap.microprice:
                bot._micro[snap.symbol] = snap.microprice
            if snap.bids and snap.asks:
                pf.marks[snap.symbol] = (snap.bids[0][0] + snap.asks[0][0]) / 2
        elif kind == "trade_execution":
            market.update_trade(TradeExecution.model_validate(msg))
            continue
        else:
            ev = msg.get("event")
            if ev == "SESSION_OPEN":
                is_open = True
            elif ev == "SESSION_CLOSED":
                break
            events.append((ts + event_latency, msg))
            continue
        # matching at the venue
        due = [o for o in orders if o[0] <= ts]
        orders[:] = [o for o in orders if o[0] > ts]
        for _, (sig, seq) in due:
            got = match(sig)
            for q, px in got:
                f = q * px * fee
                d = q if sig.side == "buy" else -q
                pf.positions[sig.symbol] = pf.positions.get(sig.symbol, 0) + d
                pf.cash -= d * px + f
                fills.append(Fill(ts, sig.symbol, sig.side, q, px, f))
            replies.append((ts + latency, "ack", (sig, seq, got)))
        # answers reach the bot
        for item in [r for r in replies if r[0] <= ts]:
            replies.remove(item)
            sig, seq, got = item[2]
            bot.on_ack(sig.symbol, seq)
            for q, px in got:
                d = q if sig.side == "buy" else -q
                view.positions[sig.symbol] = view.positions.get(sig.symbol, 0) + d
                view.cash -= d * px + q * px * fee
                bot.on_fill(sig.side, sig.symbol, q, px)
        if not is_open or ts < next_tick:
            continue
        next_tick = ts + tick
        if hasattr(bot, "risk"):
            bot.risk.evaluate(pf.marks, view.net_worth())   # stops + kill triggers, as live (once a tick)
        while events and events[0][0] <= ts:
            _, m = events.pop(0)
            if m.get("event") not in ("SESSION_OPEN", "SESSION_CLOSED"):
                bot.on_event(m.get("event"), m.get("message", ""), m.get("data") or {})
                if m.get("event") in ("CALENDAR_EVENT", "SHOCK"):
                    for sig in bot.signals(market, view):   # the live fast path
                        place(sig)
        for sig in bot.signals(market, view):
            place(sig)
    nw = pf.net_worth()
    if getattr(bot, "risk", None) and bot.risk.events:
        for t, what in bot.risk.events:
            logging.warning("  risk @%.0f: %s", t, what)
    return nw - cash, fills, bot


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tapes", nargs="+", type=pathlib.Path)
    ap.add_argument("--latency", nargs="+", type=float, default=[0.25, 1.0, 2.0, 4.0],
                    help="one-way order latency in seconds (several = a sweep)")
    ap.add_argument("--fee", type=float, default=0.004, help="taker fee (0.004 = 40 bps)")
    ap.add_argument("--cap", type=int, default=300, help="SEAT_POSITION_CAP")
    ap.add_argument("-v", "--verbose", action="store_true", help="per-ride breakdown")
    ap.add_argument("--no-risk", action="store_true", help="replace the risk layer with a pass-through")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    print(f"fee {a.fee * 1e4:.0f} bps · cap {a.cap} · risk layer {'OFF (pass-through)' if a.no_risk else 'ON'}")
    print(f"{'tape':44s}" + "".join(f"{f'lat {x:g}s':>14s}" for x in a.latency))
    totals = [0.0] * len(a.latency)
    for tape in a.tapes:
        row = []
        for i, lat in enumerate(a.latency):
            pnl, fills, bot = run(tape, lat, a.fee, cap=a.cap, no_risk=a.no_risk)
            totals[i] += pnl
            row.append(f"{pnl:+14,.0f}")
            if a.verbose:
                for r in bot.rides_done + list(bot.rides.values()):
                    fl = [f for f in fills if f.symbol == r.symbol and r.t0 <= f.ts < r.t0 + 120]
                    cash = sum((f.qty * f.price if f.side == "sell" else -f.qty * f.price) - f.fee for f in fl)
                    print(f"    lat {lat:g}s {r.symbol:6s} pct {r.pct:+.2%} target {r.target} "
                          f"fills {len(fl)} cash {cash:+,.0f}")
        print(f"{tape.name[:44]:44s}" + "".join(row))
    print(f"{'TOTAL':44s}" + "".join(f"{t:+14,.0f}" for t in totals))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
