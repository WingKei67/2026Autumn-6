"""HW 9, seat 6_rings_trader_1: the integrated offline run of trader_1's shipped finale bot, measured risk-adjusted.

The homework's session, verbatim (2,000 ticks, seed 7, AAPL/NVDA/TSLA), with MyBot = ShippedFinaleTraderWK
(team/trader_shipped_wk.py: trader_1's finale strategy, unchanged, behind the guard at the top of on_tick).
Writes under artifacts/wk/ (artifacts/finale_session.csv on develop is trader_3's run, so seat 1 keeps its own):

    finale_session.csv      result.to_csv(): every trade in the session
    finale_equity.csv       the bot's net worth at the start of every tick, then the close
    finale_summary.txt      result.print_summary() + result.plot_pnl() + the table + the run's configuration
    finale_metrics.md       the risk-adjusted table, with the definitions
    finale_run.json         every number in the table, machine-readable

Definitions (the same as engine/exchange/scoring.py, which computes the season score):
    equity path      e[0..n]: SimulatedTrader.pnl_curve (net worth before each tick) + the final net worth
    snapshots        e[::60] + the close: the season snapshots equity every SEASON_SNAPSHOT_TICKS = 60 ticks
    return r[i]      e[i] / e[i-1] - 1 (simple), per tick and per snapshot
    volatility       population standard deviation of r (statistics.pstdev), as score_equity
    Sharpe-like      (mean r - rf) / vol per snapshot, rf = RISK_FREE_PER_SNAPSHOT; undefined when vol = 0
    season score     exchange.scoring.score_equity(snapshots)["risk_adjusted"]: the same ratio over max(vol,
                     VOL_FLOOR), with the drawdown penalty, clamped
    max drawdown     max over i of (peak[i] - e[i]) / peak[i], on the snapshots (score_equity) and per tick
    turnover         traded notional (sum price x qty of our fills) / starting equity
    fees             the sim charges fee_rate x notional per trade, half to each side (Trade.fee is the total).
                     Our half is a taker cost when our side is the aggressor, a maker cost otherwise; the sim's
                     flat model pays no rebate. Reconciled against the exchange's own ledger for the bot
                     (SimulatedExchange.portfolios[bot].total_fees_paid; the leaderboard rounds it to cents).

Run:  PYTHONPATH=engine:. python scripts/hw9_integrated_run_wk.py
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import math
import os
import platform
import statistics
import subprocess
import sys
from itertools import pairwise
from pathlib import Path

import plugins.securities.defaults as securities
from exchange.scoring import (
    RISK_FREE_PER_SNAPSHOT,
    VOL_FLOOR,
    max_drawdown,
    score_equity,
)
from sim.session import SimSession

import team.trader_finale_wk as finale
from arena import as_signal_fn
from team.trader_shipped_wk import ShippedFinaleTraderWK

ROOT = Path(__file__).resolve().parent.parent
ART = ROOT / "artifacts" / "wk"
BOT = "my_finale_bot"
SNAPSHOT_TICKS = 60
CONFIG = {"n_ticks": 2000, "seed": 7, "symbols": ["AAPL", "NVDA", "TSLA"]}


def _commit() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.strip()
        return sha + (" (+ uncommitted changes)" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not a git checkout)"


def metrics(result, bot_id: str) -> dict:
    trader = next(t for t in result.traders if t.team_id == bot_id)
    row = next(r for r in result.leaderboard if r["team_id"] == bot_id)
    equity = list(trader.pnl_curve) + [row["net_worth"]]
    snaps = equity[::SNAPSHOT_TICKS]
    if (len(equity) - 1) % SNAPSHOT_TICKS:                  # the close, unless it is already a snapshot
        snaps.append(equity[-1])
    season = score_equity(snaps)
    r_tick = [b / a - 1 for a, b in pairwise(equity) if a]
    r_snap = [b / a - 1 for a, b in pairwise(snaps) if a]
    vol_snap = statistics.pstdev(r_snap) if len(r_snap) > 1 else 0.0
    mean_snap = statistics.fmean(r_snap) if r_snap else 0.0
    sharpe = (mean_snap - RISK_FREE_PER_SNAPSHOT) / vol_snap if vol_snap > 0 else None

    mine = [t for t in result.exchange.trade_log if bot_id in (t.buyer_id, t.seller_id)]
    ours = lambda t: "buy" if t.buyer_id == bot_id else "sell"
    notional = sum(t.price * t.quantity for t in mine)
    taker = sum(t.fee / 2 for t in mine if t.aggressor == ours(t))
    maker_paid = sum(t.fee / 2 for t in mine if t.aggressor != ours(t))
    rebate = 0.0
    ledger = result.exchange.portfolios[bot_id].total_fees_paid   # exact (the leaderboard rounds it to cents)
    return {
        "start": equity[0], "end": equity[-1], "ticks": len(trader.pnl_curve), "snapshots": len(snaps),
        "total_return": equity[-1] / equity[0] - 1,
        "vol_tick": statistics.pstdev(r_tick) if len(r_tick) > 1 else 0.0,
        "vol_snap": vol_snap, "mean_snap": mean_snap, "sharpe_like": sharpe,
        "max_dd_snap": season["max_drawdown"], "max_dd_tick": max_drawdown(equity),
        "season": season, "fills": len(mine), "shares": sum(t.quantity for t in mine),
        "notional": notional, "turnover": notional / equity[0],
        "taker_cost": taker, "maker_cost": maker_paid, "maker_rebate": rebate,
        "fees_ledger": ledger, "fees_leaderboard": row["total_fees_paid"],
        "fees_reconcile": math.isclose(taker + maker_paid - rebate, ledger, rel_tol=1e-12, abs_tol=1e-9)
        and abs(ledger - row["total_fees_paid"]) <= 0.005,
        "positions_end": row["positions"], "cash_end": row["cash"],
        "_equity": equity, "_snaps": snaps,
    }


def _pct(x: float, nd: int = 4) -> str:
    return f"{100 * x:+.{nd}f} %"


def table(m: dict) -> str:
    s = m["season"]
    sharpe = "undefined: vol = 0 (no position, no P&L)" if m["sharpe_like"] is None else f"{m['sharpe_like']:+.3f}"
    return "\n".join([
        "| Metric | Result |",
        "|---|---|",
        f"| Total return | {_pct(m['total_return'])} (${m['start']:,.2f} → ${m['end']:,.2f}) |",
        (f"| Volatility of returns | {100 * m['vol_snap']:.6f} % per 60-tick snapshot; "
         f"{100 * m['vol_tick']:.6f} % per tick (population std) |"),
        f"| Sharpe-like ratio | {sharpe}; per snapshot, (mean r − rf) / vol, rf = {RISK_FREE_PER_SNAPSHOT:.3e} |",
        (f"| Maximum drawdown | {100 * m['max_dd_snap']:.4f} % on snapshots; "
         f"{100 * m['max_dd_tick']:.4f} % per tick |"),
        (f"| Official season score | **{s['risk_adjusted']:+.4f}** (`score_equity` on {s['snapshots']} snapshots; "
         f"vol floor {VOL_FLOOR:.3e}) |"),
        (f"| Turnover | {m['turnover']:.4f}× of start equity (${m['notional']:,.2f} traded; "
         f"{m['fills']} fills, {m['shares']} shares) |"),
        f"| Taker fees paid | ${m['taker_cost']:,.4f} |",
        f"| Maker rebates earned | ${m['maker_rebate']:,.4f} (the sim's flat fee model pays none) |",
        (f"| Fee reconciliation | taker ${m['taker_cost']:,.4f} + maker-side ${m['maker_cost']:,.4f} − rebate "
         f"${m['maker_rebate']:,.4f} = exchange ledger ${m['fees_ledger']:,.4f} (leaderboard, to the cent: "
         f"${m['fees_leaderboard']:,.2f}): "
         f"{'reconciles' if m['fees_reconcile'] else 'DOES NOT RECONCILE'} |"),
    ])


def config_block(bot: ShippedFinaleTraderWK) -> dict:
    g, lim = bot.guard, bot.risk.limits
    return {
        **CONFIG, "strategy": f"{BOT}: team.trader_shipped_wk.ShippedFinaleTraderWK()",
        "commit": _commit(), "python": platform.python_version(),
        "FUNDAMENTAL_SEED": securities.FUNDAMENTAL_SEED,
        "finale_preset": {"FINALE_BASE": finale.BASE_STRATEGY, "FINALE_LINKS": finale.KEEP_LINKS,
                          "FINALE_EVENTS": finale.EVENTS_ON, "FINALE_IPO": finale.IPO_ON},
        "guard": {"max_pos_shares": g.limits.max_pos_shares, "max_gross_usd": g.limits.max_gross_usd,
                  "max_daily_loss_usd": g.limits.max_daily_loss_usd},
        "risk": {"max_pos_shares": lim.max_pos_shares, "max_gross_usd": lim.max_gross_usd,
                 "session_hard_stop": lim.session_hard_stop},
        "env_overrides": sorted(k for k in os.environ if k.startswith(("GUARD_", "RISK_", "FINALE_"))),
    }


def main() -> int:
    logging.disable(logging.INFO)                          # the bot's LATENCY lines: off the record
    os.chdir(ROOT)
    ART.mkdir(parents=True, exist_ok=True)
    bot = ShippedFinaleTraderWK()                          # MyBot
    calls = {"on_tick": 0, "signals": 0}
    fn = as_signal_fn(bot)

    def counted(*a):
        calls["on_tick"] += 1
        sig = fn(*a)
        calls["signals"] += sig is not None
        return sig

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        # ── the homework's run (as_signal_fn(MyBot()), wrapped only to count calls) ──
        result = SimSession().run(n_ticks=CONFIG["n_ticks"], seed=CONFIG["seed"],
                                  strategies=[(BOT, counted)], symbols=CONFIG["symbols"])
        result.print_summary()
        result.to_csv("artifacts/wk/finale_session.csv")     # relative: the record carries no machine path
        result.plot_pnl()

    m = metrics(result, BOT)
    cfg = config_block(bot)
    with open(ART / "finale_equity.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["tick", "net_worth", "season_snapshot"])
        snap_ix = set(range(0, len(m["_equity"]), SNAPSHOT_TICKS)) | {len(m["_equity"]) - 1}
        for i, v in enumerate(m["_equity"]):
            w.writerow([i, f"{v:.6f}", int(i in snap_ix)])
    tbl = table(m)
    status = (f"guard {'TRIPPED: ' + bot.guard.trip_reason if bot.guard.tripped else 'armed, never fired'}; "
              f"team/risk.py kill switch {'ON' if bot.risk.killed else 'off'}; strategy errors "
              f"{bot.strategy_errors}; on_tick calls {calls['on_tick']}, non-None signals {calls['signals']}; "
              f"end positions {m['positions_end'] or '{}'}, end cash ${m['cash_end']:,.2f}")
    reading = (
        "Reading: the finale preset trades only house-desk tells and NEWS headlines (FINALE_BASE=0: no order "
        "from on_tick). SimSession produces neither (no desk prints, no NEWS events), so the bot sends no order: "
        "the equity path is flat. A flat path scores -1.0, because score_equity charges the risk-free drift "
        "over a volatility floor of the same size; a do-nothing bot scores the same. This run shows that the "
        "shipped bot runs end to end inside the simulator and stays inside every limit. It does not measure "
        "the strategy's edge; the live and held-out evidence is in docs/wk/HW9_wk.md section 4. SimSession's "
        "`seed` seeds only the global random module; the price path comes from "
        "random.Random(f\"{symbol}:{tick}:{FUNDAMENTAL_SEED}\"), so any seed gives this same path.")
    (ART / "finale_metrics.md").write_text(
        "# trader_1 shipped finale bot: integrated offline run (seed 7, 2,000 ticks, AAPL/NVDA/TSLA)\n\n"
        f"{tbl}\n\n{status}.\n\n{reading}\n\nConfiguration: `{json.dumps(cfg)}`\n\n"
        "Reproduce: `PYTHONPATH=engine:. python scripts/hw9_integrated_run_wk.py`\n")
    report = (out.getvalue() + "\n" + tbl + "\n\n" + status + "\n\n" + reading + "\n\nconfig "
              + json.dumps(cfg, indent=1) + "\n")
    (ART / "finale_summary.txt").write_text(report)
    (ART / "finale_run.json").write_text(json.dumps(
        {"config": cfg, "calls": calls,
         **{k: v for k, v in m.items() if not k.startswith("_")}}, indent=1, default=str) + "\n")
    print(report)
    return 0 if m["fees_reconcile"] else 1


if __name__ == "__main__":
    sys.exit(main())
