"""HW 9 — the kill switch (team/kill_switch.py) and its place at the top of
on_tick (team/trader_shipped.py), tested directly: position, gross notional
and daily-loss limits, firing and STAYING fired.

Run:  PYTHONPATH=engine:. pytest tests/test_kill_switch.py -v
"""
from __future__ import annotations

import math

import pytest
from fakes import FakeClock, FakeMarket, FakePortfolio
from shared.messages import Signal
from trader import config

from team.kill_switch import GuardLimits, RiskGuard, finite_pos
from team.trader_shipped import ShippedTrader


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def limits():
    return GuardLimits(max_pos_shares=100, max_gross_usd=50_000.0, max_daily_loss_usd=1_000.0,
                       flatten_tries=5, stale_s=30.0)


@pytest.fixture
def guard(limits, clock):
    return RiskGuard(limits, clock=clock)


@pytest.fixture
def market():
    return FakeMarket.two_sided(AAPL=200.0, MSFT=400.0)


def buy(sym="AAPL", qty=10, px=200.05):
    return Signal(symbol=sym, side="buy", quantity=qty, price=px)


def sell(sym="AAPL", qty=10, px=199.95):
    return Signal(symbol=sym, side="sell", quantity=qty, price=px)


def armed(guard, market, portfolio):
    go, sig = guard.pre_tick(market, portfolio)
    assert go and sig is None
    return guard


# ── per-order limits ────────────────────────────────────────────────────────
@pytest.mark.parametrize("pos,signal,want_qty", [
    (0, buy(qty=50), 50),            # inside every limit: unchanged
    (90, buy(qty=50), 10),           # max position 100: cut to the room left
    (100, buy(qty=1), None),         # at the cap: nothing more
    (150, buy(qty=10), None),        # above the cap (a grant): no adding
    (150, sell(qty=10), 10),         # ... but reducing is never blocked
    (-80, buy(qty=200), 180),        # cover 80, then at most 100 long
    (0, sell(qty=150), 100),         # a short is capped the same way
])
def test_position_cap_cuts_only_the_part_that_adds(guard, market, pos, signal, want_qty):
    pf = FakePortfolio(cash=1e6, positions={"AAPL": pos} if pos else {})
    armed(guard, market, pf)
    out = guard.allow(signal, market, pf)
    assert (out.quantity if out else None) == want_qty
    if out is not None:
        assert (out.symbol, out.side) == (signal.symbol, signal.side)


def test_gross_notional_cap(guard, market):
    # MSFT 100 x $400 = $40,000 gross; the cap is $50,000: $10,000 left = 50 AAPL at $200
    pf = FakePortfolio(cash=1e6, positions={"MSFT": 100})
    armed(guard, market, pf)
    assert guard.gross(pf.positions) == pytest.approx(40_000.0)
    assert guard.allow(buy(qty=80), market, pf).quantity == 50
    pf.positions["AAPL"] = 50                       # now at the cap
    assert guard.allow(buy(qty=1), market, pf) is None
    assert guard.allow(sell("MSFT", qty=10, px=399.95), market, pf).quantity == 10   # reducing is fine


@pytest.mark.parametrize("cash,want_qty", [(1e6, 50), (5_000.0, 24), (100.0, None), (0.0, None)])
def test_insufficient_cash_cuts_a_buy(guard, market, cash, want_qty):
    pf = FakePortfolio(cash=cash)
    guard.observe(market)
    guard.start_equity = 1e6                        # equity is not the point here
    out = guard.allow(buy(qty=50, px=200.05), market, pf)
    assert (out.quantity if out else None) == want_qty   # 5,000 / (200.05 x 1.001) = 24


@pytest.mark.parametrize("bad", [
    buy(px=float("nan")), buy(px=0.0), buy(px=-1.0), buy(px=float("inf")),
    buy(qty=0), buy(qty=-5),
    buy(sym="NOPE"),                                # a symbol the guard never saw a price for
])
def test_bad_signals_are_dropped(guard, market, bad):
    pf = FakePortfolio()
    armed(guard, market, pf)
    assert guard.allow(bad, market, pf) is None
    assert guard.stats["bad_signal"] == 1


def test_none_signal_passes_through_as_none(guard, market):
    pf = FakePortfolio()
    armed(guard, market, pf)
    assert guard.allow(None, market, pf) is None


def test_stale_price_gets_no_new_risk(guard, market, clock):
    pf = FakePortfolio(positions={"AAPL": 20})
    armed(guard, market, pf)
    clock.advance(31)                               # AAPL's mid has not moved for 31 s > stale_s
    guard.pre_tick(market, pf)
    assert guard.allow(buy(qty=5), market, pf) is None and guard.stats["stale"] == 1
    assert guard.allow(sell(qty=5), market, pf).quantity == 5    # closing on a stale book is allowed
    market.set("AAPL", 201.0, 201.1)                # a fresh price: trading resumes
    guard.pre_tick(market, pf)
    assert guard.allow(buy(qty=5), market, pf).quantity == 5


# ── equity and the daily-loss stop ──────────────────────────────────────────
def test_equity_marks_cash_plus_positions_on_last_good_mid(guard, market):
    pf = FakePortfolio(cash=10_000.0, positions={"AAPL": 10, "MSFT": -4})
    guard.observe(market)
    assert guard.equity(pf) == pytest.approx(10_000 + 10 * 200.0 - 4 * 400.0)
    market.set("AAPL", float("nan"), float("nan"))  # the book goes bad: keep the last good mark
    guard.observe(market)
    assert guard.mark("AAPL") == 200.0
    assert guard.equity(pf) == pytest.approx(10_400.0)


def test_unmarkable_book_sends_nothing(guard):
    pf = FakePortfolio(positions={"TSLA": 10})      # held, but TSLA was never priced
    go, sig = guard.pre_tick(FakeMarket.two_sided(AAPL=200.0), pf)
    assert (go, sig) == (False, None) and guard.stats["unmarked"] == 1


def test_daily_loss_trips_flattens_then_stays_stopped(guard, market, clock):
    pf = FakePortfolio(cash=50_000.0, positions={"AAPL": 30, "MSFT": 20})
    armed(guard, market, pf)
    assert guard.start_equity == pytest.approx(50_000 + 30 * 200 + 20 * 400)

    market.set("AAPL", 190.0, 190.1)                # -$300: inside the $1,000 limit
    assert guard.pre_tick(market, pf) == (True, None)
    market.set("MSFT", 365.0, 365.1)                # -$300 - $699 = -$999: still inside
    assert guard.pre_tick(market, pf)[0] is True and not guard.tripped
    market.set("MSFT", 364.0, 364.1)                # -$1,019: past the limit
    go, sig = guard.pre_tick(market, pf)
    assert guard.tripped and "daily loss" in guard.trip_reason
    # the flatten: largest position first (MSFT 20 x 364 > AAPL 30 x 190), at the touch
    assert go is False and (sig.symbol, sig.side, sig.quantity, sig.price) == ("MSFT", "sell", 20, 364.0)
    pf.fill("MSFT", "sell", 20, 364.0)
    go, sig = guard.pre_tick(market, pf)
    assert (sig.symbol, sig.side, sig.quantity) == ("AAPL", "sell", 30)
    pf.fill("AAPL", "sell", 30, 190.0)
    # flat: None from now on — even after the prices recover above the start
    for px in (190.0, 250.0, 500.0):
        market.set("AAPL", px, px + 0.1)
        assert guard.pre_tick(market, pf) == (False, None)
        assert guard.allow(buy(px=px), market, pf) is None
        clock.advance(3_600)
    assert guard.done and guard.tripped


def test_a_short_is_flattened_with_a_buy(guard, market):
    pf = FakePortfolio(cash=200_000.0, positions={"AAPL": -40})
    armed(guard, market, pf)
    market.set("AAPL", 230.0, 230.1)                # short 40 x +$30 = -$1,200
    go, sig = guard.pre_tick(market, pf)
    assert (go, sig.side, sig.quantity, sig.price) == (False, "buy", 40, 230.1)


def test_flatten_gives_up_after_its_tries_and_then_stays_silent(limits, clock, market):
    g = RiskGuard(limits, clock=clock)
    pf = FakePortfolio(positions={"AAPL": 30})
    armed(g, market, pf)
    g.trip("test")
    sent = [g.pre_tick(market, pf)[1] for _ in range(limits.flatten_tries)]
    assert all(s is not None and s.side == "sell" for s in sent)   # nobody fills them
    assert g.pre_tick(market, pf) == (False, None) and g.done
    assert g.pre_tick(market, pf) == (False, None)


def test_trip_calls_back_once_and_only_reset_rearms(limits, clock, market):
    calls = []
    g = RiskGuard(limits, clock=clock, on_trip=calls.append)
    g.trip("first")
    g.trip("second")
    assert calls == ["first"] and g.trip_reason == "first"
    pf = FakePortfolio()
    assert g.pre_tick(market, pf) == (False, None)  # flat already: done
    g.reset()
    assert g.pre_tick(market, pf) == (True, None) and g.start_equity == pf.cash


def test_a_failing_callback_does_not_stop_the_trip(limits, market):
    def boom(_):
        raise RuntimeError("callback broke")
    g = RiskGuard(limits, on_trip=boom)
    g.trip("x")
    assert g.tripped


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("GUARD_MAX_POS_SHARES", "50")
    monkeypatch.setenv("GUARD_MAX_DAILY_LOSS_USD", "2500")
    lim = GuardLimits.from_env(stale_s=5.0)
    assert (lim.max_pos_shares, lim.max_daily_loss_usd, lim.stale_s) == (50, 2500.0, 5.0)
    assert isinstance(lim.max_pos_shares, int)


@pytest.mark.parametrize("x,ok", [(1.0, True), (3, True), (0, False), (-2.0, False), (None, False),
                                  (math.nan, False), (math.inf, False), (True, False), ("5", False)])
def test_finite_pos(x, ok):
    assert finite_pos(x) is ok


# ── the guard inside the shipped trader's on_tick ───────────────────────────
class _Loser(ShippedTrader):
    """The real shipped trader with a stub strategy that buys 5 AAPL every
    tick and counts how often the strategy was asked."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.asked = 0

    def strategy(self, market, portfolio):
        self.asked += 1
        return Signal(symbol="AAPL", side="buy", quantity=5, price=market.best_ask("AAPL"))


def test_guard_runs_before_the_strategy_and_stops_it_for_good(limits):
    t = _Loser(guard=RiskGuard(limits))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(cash=100_000.0)
    sent = []
    px = 200.0
    for _ in range(60):
        sig = t.on_tick(mkt, pf)
        if sig is not None:
            sent.append(sig)
            pf.fill(sig.symbol, sig.side, sig.quantity, sig.price)
        px -= 1.0                                   # the market falls a dollar a tick
        mkt.set("AAPL", px - 0.05, px + 0.05)
    assert t.guard.tripped and t.guard.done
    asked_at_trip = t.asked
    buys = [s for s in sent if s.side == "buy"]
    assert sum(s.quantity for s in buys) <= limits.max_pos_shares        # the cap held throughout
    assert sent[-1].side == "sell" and pf.positions["AAPL"] == 0          # flattened
    assert t.risk.killed and t.risk.kill_flatten                          # the live paths are stopped too
    for _ in range(50):                                                    # ... and it stays stopped
        mkt.set("AAPL", 300.0, 300.1)
        assert t.on_tick(mkt, pf) is None
    assert t.asked == asked_at_trip                 # the strategy is never even asked again


def test_strategy_exception_becomes_none():
    class Broken(ShippedTrader):
        def strategy(self, market, portfolio):
            raise ZeroDivisionError("bad tick")
    t = Broken()
    assert t.on_tick(FakeMarket.two_sided(AAPL=200.0), FakePortfolio()) is None
    assert t.strategy_errors == 1
