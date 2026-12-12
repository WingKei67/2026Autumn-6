"""Replay week-9 sessions through FinaleTrader and score it the way the finale grader does.

    .venv/bin/python -m research.seat2.replay_tells [--sessions 140-199] [--taker 0.0006]

Each tick is one second. The tick's prints reach on_print at k + 0.01 s (no tick on
them, as live), the trading loop runs every TICK_INTERVAL (0.25 s), every order fills at
once at its limit. Scored per tell after which the desk did work a large order:
our net order side on that symbol in [T, T + WINDOW] vs the large order's side.
This checks the live code path (arrival-time grouping, the entry deadline, the exit
timing), not the rule itself — research/seat2/tells_model.py does that.
"""
from __future__ import annotations

import argparse
import collections
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "engine"))

import team.seat2.finale as fin                          # noqa: E402
from research.seat2.tells_model import binom_p, label_tells, load   # noqa: E402

LOOP_S = 0.25
WINDOW = 5            # ticks after the tell the grader looks at ("a few ticks")
GRANT = 6             # hosted starting shares per seat per symbol


class Market:
    def __init__(self):
        self.b = {}

    def symbols(self):
        return list(self.b)

    def best_bid(self, s):
        return self.b.get(s, (None, None))[0]

    def best_ask(self, s):
        return self.b.get(s, (None, None))[1]

    def mid_price(self, s):
        bb, aa = self.b.get(s, (None, None))
        return (bb + aa) / 2 if bb and aa else None


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def replay(session: int, trades, books, taker: float):
    bot = fin.FinaleTrader()
    bot.now = clock = Clock()
    bot.flash_taker = taker
    pf = SimpleNamespace(cash=175_000.0, positions=collections.defaultdict(int))
    mkt = Market()
    orders = []                                    # (tick_float, symbol, ±qty)
    for s in books.symbol.unique():
        pf.positions[s] = 0 if s in fin.FUTURES else GRANT
    by_tick = trades.groupby("tick")
    bk = books.groupby("tick")
    for k in range(int(books.tick.max()) + 1):
        if k in bk.groups:
            for r in bk.get_group(k).itertuples():
                if r.bid1 == r.bid1 and r.ask1 == r.ask1:
                    mkt.b[r.symbol] = (r.bid1, r.ask1)
        clock.t = k + 0.01
        if k in by_tick.groups:
            for r in by_tick.get_group(k).itertuples():
                bot.on_print(r)
        for j in range(1, int(1 / LOOP_S) + 1):
            clock.t = k + j * LOOP_S
            sig = bot.on_tick(mkt, pf)
            if sig is None:
                continue
            bot.on_sent(sig)
            bot.on_answer(sig.symbol)
            q = sig.quantity if sig.side == "buy" else -sig.quantity
            pf.positions[sig.symbol] += q
            pf.cash -= q * sig.price
            bot.on_fill(sig.side, sig.symbol, sig.quantity, sig.price)
            orders.append((clock.t, sig.symbol, q))
    return orders, bot


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", default="140-199")
    ap.add_argument("--taker", type=float, default=0.0006)
    a = ap.parse_args()
    lo, hi = map(int, a.sessions.split("-"))
    logging.basicConfig(level=logging.WARNING)
    root = str(ROOT / "week09_history")
    desk, books = load(root)
    tells = label_tells(desk)
    con = duckdb.connect()
    hits = n = 0
    traded_sizes = collections.Counter()
    per_session, stats = [], collections.Counter()
    for ses in range(lo, hi + 1):
        tr = con.execute(f"""SELECT tick, symbol, quantity, buyer_id, seller_id
                             FROM read_parquet('{root}/trades/session_{ses:04d}.parquet')
                             ORDER BY tick""").df()
        bk = con.execute(f"""SELECT tick, symbol, bid1, ask1 FROM
                             read_parquet('{root}/books/session={ses:04d}/*.parquet')""").df()
        orders, bot = replay(ses, tr, bk, a.taker)
        stats.update(bot.stats)
        net = collections.defaultdict(int)
        for t, s, q in orders:
            net[(s, int(t))] += q
        tl = tells[(tells.session == ses) & (tells.lab != 0)]
        h = m = 0
        for r in tl.itertuples():
            v = sum(net.get((r.symbol, r.tick + d), 0) for d in range(WINDOW + 1))
            if v:
                m += 1
                h += int(np.sign(v) == r.lab)
                traded_sizes[r.qty] += 1
        hits, n = hits + h, n + m
        per_session.append(h / max(m, 1))
        print(f"session {ses}: {h}/{m} = {h / max(m, 1):.1%} · {len(orders)} orders")
    print(f"\nreplay {a.sessions} taker {a.taker * 1e4:.0f} bp: {hits}/{n} = {hits / max(n, 1):.1%} "
          f"of scored moments · per session min {min(per_session):.1%} · p = {binom_p(hits, n):.1e}")
    print(f"tell sizes behind the scored moments: {dict(sorted(traded_sizes.items()))}")
    print(f"bot stats: {dict(sorted(stats.items()))}")


if __name__ == "__main__":
    main()
