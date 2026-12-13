"""HW 9 — one integrated offline run of the shipped finale bot, measured risk-adjusted.

Runs the homework's exact session (2,000 ticks, seed 7, AAPL/NVDA/TSLA) with
team/trader_shipped.py's ShippedTrader (the finale strategy behind the
kill switch) and writes, under artifacts/:

    finale_session.csv    result.to_csv(): every trade in the session
    finale_equity.csv     the bot's net worth at every tick
    finale_summary.txt    result.print_summary() + result.plot_pnl() + the table
    finale_metrics.md     the risk-adjusted table alone (Markdown)

Run:  PYTHONPATH=engine:. python scripts/hw9_integrated_run.py
"""
from __future__ import annotations

import contextlib
import csv
import io
import logging
import statistics
from itertools import pairwise
from pathlib import Path

from exchange.scoring import RISK_FREE_PER_SNAPSHOT, VOL_FLOOR, score_equity
from sim.session import SimSession

from arena import as_signal_fn
from team.trader_shipped import ShippedTrader

ROOT = Path(__file__).resolve().parent.parent

BOT = "my_finale_bot"
SNAPSHOT_TICKS = 60                      # the season snapshots equity every 60 ticks
ART = ROOT / "artifacts"


def metrics(result, bot_id: str) -> dict:
    trader = next(t for t in result.traders if t.team_id == bot_id)
    row = next(r for r in result.leaderboard if r["team_id"] == bot_id)
    # pnl_curve[i] is the net worth at the start of tick i; append the close
    equity = list(trader.pnl_curve) + [row["net_worth"]]
    snaps = equity[::SNAPSHOT_TICKS]
    if snaps[-1] != equity[-1]:
        snaps.append(equity[-1])
    season = score_equity(snaps)
    r_tick = [b / a - 1 for a, b in pairwise(equity) if a]
    r_snap = [b / a - 1 for a, b in pairwise(snaps) if a]
    vol_snap = statistics.pstdev(r_snap) if len(r_snap) > 1 else 0.0
    mean_snap = statistics.fmean(r_snap) if r_snap else 0.0
    sharpe_raw = (mean_snap - RISK_FREE_PER_SNAPSHOT) / vol_snap if vol_snap > 0 else float("nan")

    mine = [t for t in result.exchange.trade_log if bot_id in (t.buyer_id, t.seller_id)]
    notional = sum(t.price * t.quantity for t in mine)
    shares = sum(t.quantity for t in mine)
    # the sim charges fee_rate x notional, half to each side; we are the taker when the
    # aggressor side is ours, the maker otherwise. The sim's flat model pays no rebate.
    taker_cost = sum(t.fee / 2 for t in mine
                     if (t.aggressor == "buy") == (t.buyer_id == bot_id))
    maker_cost = sum(t.fee / 2 for t in mine
                     if (t.aggressor == "buy") != (t.buyer_id == bot_id))
    maker_rebate = 0.0
    return {
        "equity": equity, "snaps": snaps, "season": season, "row": row,
        "start": equity[0], "end": equity[-1],
        "total_return": equity[-1] / equity[0] - 1,
        "vol_tick": statistics.pstdev(r_tick) if len(r_tick) > 1 else 0.0,
        "vol_snap": vol_snap, "mean_snap": mean_snap, "sharpe_raw": sharpe_raw,
        "max_dd": season["max_drawdown"],
        "fills": len(mine), "shares": shares, "notional": notional,
        "turnover": notional / equity[0],
        "taker_cost": taker_cost, "maker_cost": maker_cost, "maker_rebate": maker_rebate,
        "fees_ledger": row["total_fees_paid"],
    }


def table(m: dict, guard) -> str:
    s = m["season"]
    lines = [
        "| metric | value |",
        "|---|---|",
        f"| start → end net worth | ${m['start']:,.2f} → ${m['end']:,.2f} |",
        f"| total return | {100 * m['total_return']:+.5f} % |",
        f"| volatility of returns, per tick (pstdev) | {100 * m['vol_tick']:.6f} % |",
        f"| volatility of returns, per 60-tick snapshot | {100 * m['vol_snap']:.6f} % |",
        f"| Sharpe-like, per snapshot: (mean r − rf) / vol | {m['sharpe_raw']:+.3f} |",
        f"| max drawdown | {100 * m['max_dd']:.5f} % |",
        (f"| **season score** `score_equity` ({s['snapshots']} snapshots; rf {RISK_FREE_PER_SNAPSHOT:.2e}, "
         f"vol floor {VOL_FLOOR:.2e}) | **{s['risk_adjusted']:+.3f}** |"),
        (f"| turnover (traded notional / start equity) | {m['turnover']:.5f}× (${m['notional']:,.2f}; "
         f"{m['fills']} fills, {m['shares']} shares) |"),
        f"| fees: taker cost paid | ${m['taker_cost']:.4f} |",
        f"| fees: paid as maker | ${m['maker_cost']:.4f} |",
        f"| fees: maker rebate earned | ${m['maker_rebate']:.4f} |",
        f"| fees: total in the exchange ledger | ${m['fees_ledger']:.4f} |",
        (f"| kill switch | {'TRIPPED: ' + guard.trip_reason if guard.tripped else 'armed, never fired'}"
         f" (blocked {guard.stats['blocked']}, cut {guard.stats['cut']}) |"),
    ]
    return "\n".join(lines)


def main() -> int:
    logging.getLogger().setLevel(logging.WARNING)       # the bot's INFO lines (LATENCY, ORDER) off
    ART.mkdir(exist_ok=True)
    bot = ShippedTrader()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        # ── the homework's run, verbatim (bot = the shipped finale bot) ──
        result = SimSession().run(n_ticks=2000, seed=7,
                                  strategies=[(BOT, as_signal_fn(bot))],
                                  symbols=["AAPL", "NVDA", "TSLA"])
        result.print_summary()
        result.to_csv(str(ART / "finale_session.csv"))
        result.plot_pnl()

    m = metrics(result, BOT)
    with open(ART / "finale_equity.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["tick", "net_worth"])
        w.writerows(enumerate(m["equity"]))
    tbl = table(m, bot.guard)
    (ART / "finale_metrics.md").write_text(
        "# Integrated offline run — shipped finale bot (seed 7, 2,000 ticks, AAPL/NVDA/TSLA)\n\n"
        f"{tbl}\n")
    report = out.getvalue() + "\n" + tbl + "\n"
    (ART / "finale_summary.txt").write_text(report)
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
