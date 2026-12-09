"""Reproduce the desk-tell rule in team/finale_tells.py from the week-9 history.

    pip install duckdb pyarrow            # (both already in .venv)
    PYTHONPATH=engine:. python scripts/finale_tells_study.py ~/Desktop/"FINM 33500"/week09_data/week09_history

The live TellTracker itself is replayed over every session (prints fed in tick
order, one tick = one second, so same-tick prints of one order merge), and
each tell is labelled by the history: the side of the first 9+ share desk
order exactly 3 ticks later (no such order = the tell meant nothing).

Prints, per split (train sessions 0-139 / test 140-199):
  * the two baselines the brief warns about (follow the tell's side; 10-tick
    momentum) on the honest label — both ~50 %;
  * the rule: how often it takes a view, how often a view is followed by work,
    how often W is right; and per tell size;
  * the edge of trading it: enter at the touch one tick after the tell, exit at
    the touch 8 ticks after, in basis points (before fees).
"""

from __future__ import annotations

import sys
import time
from collections import defaultdict

import duckdb
import numpy as np

from team.finale_tells import DESK_ID, TellTracker


def main(root: str) -> None:
    t0 = time.perf_counter()
    con = duckdb.connect()
    desk = con.execute(f"""
        SELECT session, tick, symbol, quantity, CASE WHEN buyer_id = '{DESK_ID}' THEN 1 ELSE -1 END
        FROM read_parquet('{root}/trades/*.parquet')
        WHERE buyer_id = '{DESK_ID}' OR seller_id = '{DESK_ID}'
        ORDER BY session, tick""").fetchall()
    print(f"{len(desk):,} desk prints ({time.perf_counter() - t0:.1f} s)")

    # the work: desk orders of 9+ shares, summed per (session, symbol, tick, side)
    orders = defaultdict(int)
    for s, t, sym, q, side in desk:
        orders[(s, sym, t, side)] += q
    work = {}
    for (s, sym, t, side), q in orders.items():
        if q > 8:
            work[(s, sym, t)] = work.get((s, sym, t), 0) + side * q

    # replay the live tracker
    tells = []
    tr = TellTracker()
    cur = None
    for s, t, sym, q, side in desk:
        if s != cur:
            tells += [(cur, x) for x in tr.poll(1e18)]
            tr.reset()
            cur = s
        for x in tr.poll(float(t)) + tr.on_print(sym, side, q, float(t)):
            tells.append((s, x))
    tells += [(cur, x) for x in tr.poll(1e18)]

    marks = {}
    for s, sym, tick, mark, bid, ask in con.execute(
            f"SELECT CAST(session AS INT), symbol, tick, mark, bid1, ask1 "
            f"FROM read_parquet('{root}/books/*/*.parquet', hive_partitioning = 1)").fetchall():
        marks[(s, sym, tick)] = (mark, bid, ask)

    rows = []
    for s, x in tells:
        t = int(round(x.t))
        w = work.get((s, x.symbol, t + 3), 0)
        lab = (w > 0) - (w < 0)
        m0, m10 = marks.get((s, x.symbol, t)), marks.get((s, x.symbol, t - 10))
        mom = 0 if not (m0 and m10) else (m0[0] > m10[0]) - (m0[0] < m10[0])
        e1, e8 = marks.get((s, x.symbol, t + 1)), marks.get((s, x.symbol, t + 8))
        edge = None
        if x.direction and e1 and e8 and e1[1] and e1[2] and e8[1] and e8[2]:
            edge = 1e4 * ((e8[1] - e1[2]) / e1[2] if x.direction > 0 else (e1[1] - e8[2]) / e1[1])
        rows.append((s, x.qty, x.side, x.direction, lab, mom, edge))
    a = np.array([r[:6] for r in rows])
    edge = np.array([np.nan if r[6] is None else r[6] for r in rows])
    S, Q, SIDE, W, L, MOM = a.T
    print(f"{len(rows):,} tells ({time.perf_counter() - t0:.1f} s)\n")
    for name, m in (("train 0-139", S < 140), ("test 140-199", S >= 140)):
        has = m & (L != 0)
        view = m & (W != 0)
        ok = view & (L != 0)
        print(f"== {name}: {m.sum():,} tells, {has.sum():,} followed by work")
        print(f"   baseline follow the tell's side: {np.mean(SIDE[has] == L[has]):.1%}   "
              f"10-tick momentum: {np.mean(MOM[has & (MOM != 0)] == L[has & (MOM != 0)]):.1%}")
        print(f"   rule: view on {view.sum() / m.sum():.0%} of tells; a view is followed by work "
              f"{np.mean(L[view] != 0):.1%}; no-view tells followed by work {np.mean(L[m & (W == 0)] != 0):.1%}")
        print(f"   rule: W right {np.mean(W[ok] == L[ok]):.1%} of {ok.sum():,}   by size: "
              + "  ".join(f"q{q}:{np.mean(W[ok & (Q == q)] == L[ok & (Q == q)]):.1%}" for q in range(1, 9)))
        e = edge[view & ~np.isnan(edge)]
        print(f"   edge, touch t+1 -> touch t+8: mean {e.mean():+.1f} bp, median {np.median(e):+.1f} bp, "
              f"hit rate {np.mean(e > 0):.0%}\n")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "week09_history")
