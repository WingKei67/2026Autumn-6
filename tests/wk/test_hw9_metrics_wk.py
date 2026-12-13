"""HW 9, seat 6_rings_trader_1: the integrated run's metrics (scripts/hw9_integrated_run_wk.py) are computed right.

The official run is flat (the finale preset sends no order offline), so its table cannot show that the fee split,
the drawdown or the turnover are measured correctly. These tests run the same `metrics()` on a session that trades
(a stand-in churn strategy behind the same guard) and on a hand-built equity path.

Run:  PYTHONPATH=engine:. python -m pytest tests/wk/test_hw9_metrics_wk.py -v
"""
from __future__ import annotations

import importlib.util
import statistics
from itertools import pairwise
from pathlib import Path

import pytest
from exchange.scoring import max_drawdown, score_equity
from shared.messages import Signal
from sim.session import SimSession
from trader import config

from arena import as_signal_fn
from team.kill_switch import GuardLimits
from team.trader_shipped_wk import ShippedFinaleTraderWK

ROOT = Path(__file__).resolve().parents[2]


def _load_run_module():
    spec = importlib.util.spec_from_file_location("hw9_integrated_run_wk", ROOT / "scripts/hw9_integrated_run_wk.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run = _load_run_module()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "seat1_metrics")


class Churn(ShippedFinaleTraderWK):
    def strategy(self, m, p):                                       # stand-in signal source: round-trips 5 AAPL
        side = "sell" if p.positions.get("AAPL", 0) > 0 else "buy"
        return Signal(symbol="AAPL", side=side, quantity=5, price=m.mid_price("AAPL"))


@pytest.fixture(scope="module")
def traded():
    bot = Churn(guard_limits=GuardLimits(max_daily_loss_usd=1e9))
    r = SimSession().run(n_ticks=300, seed=7, verbose=False, symbols=["AAPL"],
                         strategies=[("churn", as_signal_fn(bot))])
    return r, run.metrics(r, "churn")


def test_fees_split_and_reconcile_with_the_exchange_ledger(traded):
    r, m = traded
    assert m["fills"] > 50
    assert m["fees_reconcile"] and m["fees_ledger"] > 0
    assert m["taker_cost"] == pytest.approx(m["fees_ledger"])       # the sim sends market orders: all taker
    assert m["maker_cost"] == 0.0 and m["maker_rebate"] == 0.0
    mine = [t for t in r.exchange.trade_log if "churn" in (t.buyer_id, t.seller_id)]
    assert m["taker_cost"] == pytest.approx(sum(t.fee for t in mine) / 2)   # our half of each trade's fee
    assert m["taker_cost"] == pytest.approx(0.001 * m["notional"] / 2)     # fee_rate 0.1 %, split 50/50


def test_return_volatility_drawdown_turnover_and_score_definitions(traded):
    _, m = traded
    eq = m["_equity"]
    assert len(eq) == 301 and eq[0] == 100_000.0
    assert m["total_return"] == pytest.approx(eq[-1] / eq[0] - 1)
    snaps = m["_snaps"]
    assert snaps == eq[::60] + [eq[-1]] or snaps == eq[::60]
    rs = [b / a - 1 for a, b in pairwise(snaps)]
    assert m["vol_snap"] == pytest.approx(statistics.pstdev(rs))
    assert m["season"] == score_equity(snaps)                       # the official function, not a copy
    assert m["max_dd_tick"] == pytest.approx(max_drawdown(eq)) and m["max_dd_tick"] >= m["max_dd_snap"]
    assert m["turnover"] == pytest.approx(m["notional"] / eq[0])
    assert m["total_return"] < 0 and m["season"]["risk_adjusted"] < 0   # churning pays the spread and the fee


def test_drawdown_on_a_hand_built_path():
    assert max_drawdown([100, 110, 99, 120, 90, 130]) == pytest.approx(30 / 120)


def test_a_flat_path_scores_minus_one_and_has_no_sharpe():
    flat = [100_000.0] * 35
    assert score_equity(flat)["risk_adjusted"] == pytest.approx(-1.0)   # rf over a vol floor of the same size
    assert statistics.pstdev([0.0] * 34) == 0.0                         # so (mean - rf) / vol is undefined
