"""The spread gate (feature/spread-gate): behind SHIP_SPREAD_GATE_BPS, OFF by default.

When ON (> 0 bp), ShippedTrader drops a signal that would ADD risk on a symbol
whose quoted spread is wider than the gate; an order that reduces a position
always goes. When OFF, the bot is exactly the shipped bot.

Run:  PYTHONPATH=engine:. pytest tests/test_spread_gate.py -v
"""
from __future__ import annotations

import pytest
from fakes import FakeMarket, FakePortfolio
from shared.messages import Signal
from sim.session import SimSession
from trader import config

import team.trader_shipped as ts
from arena import as_signal_fn
from team.trader_finale import FinaleTrader
from team.trader_shipped import ShippedTrader


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")
    monkeypatch.delenv("SHIP_SPREAD_GATE_BPS", raising=False)


class Fixed(ShippedTrader):
    """The shipped trader with a strategy that returns one fixed signal."""

    def __init__(self, sig, **kw):
        super().__init__(**kw)
        self._sig = sig

    def strategy(self, market, portfolio):
        return self._sig


BUY = Signal(symbol="AAPL", side="buy", quantity=5, price=200.5)
SELL = Signal(symbol="AAPL", side="sell", quantity=5, price=199.5)
WIDE = FakeMarket({"AAPL": (199.5, 200.5)})        # 1.00 on 200 = 50 bp
TIGHT = FakeMarket({"AAPL": (199.98, 200.02)})     # 0.04 on 200 = 2 bp


# ── OFF (the default) ───────────────────────────────────────────────────────
def test_flag_is_off_by_default():
    assert ShippedTrader().spread_gate_bps == 0.0


def test_off_path_lets_a_wide_spread_order_through():
    assert Fixed(BUY).on_tick(WIDE, FakePortfolio()) == BUY


def test_off_path_is_unchanged_in_the_simulator():
    """Flag OFF: the same trades and the same equity path as the finale bot."""
    def run(bot):
        r = SimSession().run(n_ticks=600, seed=11, verbose=False, symbols=["AAPL", "TSLA"],
                             strategies=[("my_bot", as_signal_fn(bot))])
        mine = [(t.symbol, t.price, t.quantity) for t in r.exchange.trade_log
                if "my_bot" in (t.buyer_id, t.seller_id)]
        return mine, r.traders[0].pnl_curve
    assert run(ShippedTrader()) == run(FinaleTrader())


# ── ON ──────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("market,pos,sig,passes", [
    (WIDE, 0, BUY, False),          # adds risk into a 50 bp spread: dropped
    (TIGHT, 0, BUY, True),          # 2 bp: fine
    (WIDE, 10, SELL, True),         # reduces a long: always goes
    (WIDE, -10, BUY, True),         # covers a short: always goes
    (WIDE, 0, SELL, False),         # opens a short into a wide spread: dropped
])
def test_gate_on_blocks_only_risk_added_into_a_wide_spread(market, pos, sig, passes):
    bot = Fixed(sig, spread_gate_bps=20.0)
    pf = FakePortfolio(cash=1e6, positions={"AAPL": pos} if pos else {})
    out = bot.on_tick(market, pf)
    assert (out == sig) is passes
    assert bot.spread_gated == (0 if passes else 1)


def test_gate_reads_the_env(monkeypatch):
    monkeypatch.setenv("SHIP_SPREAD_GATE_BPS", "15")
    assert ShippedTrader().spread_gate_bps == 15.0
    assert ts.spread_bps(199.5, 200.5) == pytest.approx(50.0)
