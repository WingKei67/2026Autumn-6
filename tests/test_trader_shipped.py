"""HW 9 — the finale bot as shipped (team/trader_shipped.py): signal math on
hand-built inputs, P&L accounting, the edge cases that kill live bots, a
failure-injection test, an async test, the bot inside the simulator, and
determinism under a seed. No network anywhere.

Run:  PYTHONPATH=engine:. pytest tests/test_trader_shipped.py -v
"""
from __future__ import annotations

import math
import time

import pytest
from fakes import FakeMarket, FakePortfolio, live_bot
from shared.messages import Signal, TradeExecution
from sim.session import SimSession
from trader import config

import team.trader_w7 as w7
from arena import as_signal_fn
from team.kill_switch import GuardLimits, RiskGuard
from team.trader_finale import FinaleTrader
from team.trader_shipped import ShippedTrader

HEARTBEAT_TICK = math.ceil(w7.HEARTBEAT_SEC / config.TICK_INTERVAL_SEC)     # strategy clock = calls x interval
HOLD_TICKS = math.ceil(w7.HEARTBEAT_HOLD_SEC / config.TICK_INTERVAL_SEC)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


@pytest.fixture
def bot():
    return ShippedTrader()


@pytest.fixture
def market():
    # AAPL 20 c wide on $200 (10 bp), MSFT 10 c on $400 (2.5 bp): MSFT is the tighter book
    return FakeMarket({"AAPL": (199.90, 200.10), "MSFT": (399.90, 400.00)})


@pytest.fixture
def portfolio():
    return FakePortfolio(cash=100_000.0)


def run_ticks(bot, market, portfolio, n, fill=True):
    """Call on_tick n times; fill every signal at its price and tell the bot
    (on_fill, as the live plumbing does). Returns [(tick, signal)]."""
    out = []
    for i in range(n):
        sig = bot.on_tick(market, portfolio)
        if sig is not None:
            out.append((i, sig))
            if fill:
                portfolio.fill(sig.symbol, sig.side, sig.quantity, sig.price)
                bot.on_fill(sig.side, sig.symbol, sig.quantity, sig.price)
    return out


# ── signal math on hand-built inputs ────────────────────────────────────────
def test_ewma_steps_by_alpha_on_two_sided_books_only(bot):
    a = 1.0 - 0.5 ** (config.TICK_INTERVAL_SEC / w7.EWMA_HALFLIFE_SEC)
    assert bot._alpha == pytest.approx(a)
    pf = FakePortfolio()
    mkt = FakeMarket.two_sided(AAPL=100.0)
    bot.on_tick(mkt, pf)
    assert bot._ewma["AAPL"] == pytest.approx(100.0)            # the first value is the mid itself
    mkt.set("AAPL", 109.95, 110.05)
    bot.on_tick(mkt, pf)
    assert bot._ewma["AAPL"] == pytest.approx(100.0 + a * 10.0)
    ew = bot._ewma["AAPL"]
    mkt.set("AAPL", None, 120.0)                                # one-sided: the step is skipped
    bot.on_tick(mkt, pf)
    assert bot._ewma["AAPL"] == pytest.approx(ew)


def test_heartbeat_buys_one_share_of_the_tightest_book_at_its_ask(bot, market, portfolio):
    sent = run_ticks(bot, market, portfolio, HEARTBEAT_TICK)
    assert len(sent) == 1
    tick, sig = sent[0]
    assert tick == HEARTBEAT_TICK - 1                            # not before HEARTBEAT_SEC
    assert (sig.symbol, sig.side, sig.quantity, sig.price) == ("MSFT", "buy", 1, 400.00)


def test_heartbeat_probe_is_sold_at_the_bid_after_its_hold(bot, market, portfolio):
    sent = run_ticks(bot, market, portfolio, HEARTBEAT_TICK + HOLD_TICKS + 1)
    assert [(s.side, s.symbol, s.quantity) for _, s in sent] == [("buy", "MSFT", 1), ("sell", "MSFT", 1)]
    assert sent[1][1].price == 399.90
    assert sent[1][0] - sent[0][0] >= HOLD_TICKS
    assert portfolio.positions["MSFT"] == 0


# ── position / P&L accounting ───────────────────────────────────────────────
def test_strategy_pnl_is_cash_change_plus_our_shares_at_the_mid(bot, market, portfolio):
    run_ticks(bot, market, portfolio, HEARTBEAT_TICK)           # bought 1 MSFT @ 400.00
    assert portfolio.cash == pytest.approx(100_000.0 - 400.00)
    assert bot.strategy_pnl(portfolio) == pytest.approx(-400.00 + 399.95)   # -half the spread


def test_granted_inventory_is_not_strategy_pnl(bot, market):
    pf = FakePortfolio(cash=50_000.0, positions={"AAPL": 100})  # a grant, before the first tick
    bot.on_tick(market, pf)
    market.set("AAPL", 189.90, 190.10)                          # the grant loses $1,000 ...
    bot.on_tick(market, pf)
    assert bot.strategy_pnl(pf) == pytest.approx(0.0)           # ... the strategy did not do that
    assert bot.guard.start_equity - bot.guard.equity(pf) == pytest.approx(1_000.0)   # the guard sees it


# ── the edge cases that kill live bots ──────────────────────────────────────
NAN = float("nan")


@pytest.mark.parametrize("books", [
    {},                                         # empty book: no symbols at all
    {"AAPL": (None, None)},                     # a symbol with no quotes
    {"AAPL": (199.9, None)},                    # one-sided: bids only
    {"AAPL": (None, 200.1)},                    # one-sided: asks only
    {"AAPL": (NAN, NAN)},                       # NaN prices
    {"AAPL": (0.0, 0.0)},                       # zero prices
    {"AAPL": (NAN, 200.1), "MSFT": (0.0, 400.0)},
], ids=["empty", "no-quotes", "bid-only", "ask-only", "nan", "zero", "mixed"])
def test_broken_books_return_none_and_never_raise(bot, books):
    mkt, pf = FakeMarket(books), FakePortfolio()
    for _ in range(HEARTBEAT_TICK + 5):                         # past the heartbeat: still nothing
        assert bot.on_tick(mkt, pf) is None


@pytest.mark.parametrize("cash", [0.0, 100.0, NAN])
def test_insufficient_cash_sends_no_buy(bot, market, cash):
    pf = FakePortfolio(cash=cash)
    sent = run_ticks(bot, market, pf, HEARTBEAT_TICK + 5, fill=False)
    assert all(s.side != "buy" for _, s in sent)


@pytest.mark.parametrize("returned", [None, Signal(symbol="AAPL", side="buy", quantity=5, price=NAN)])
def test_a_none_or_nan_strategy_return_is_none(returned, market, portfolio):
    class Stub(ShippedTrader):
        def strategy(self, m, p):
            return returned
    assert Stub().on_tick(market, portfolio) is None


def test_none_from_on_tick_sends_nothing_in_the_simulator():
    class Silent(ShippedTrader):
        def strategy(self, m, p):
            return None
    r = SimSession().run(n_ticks=50, seed=1, verbose=False, symbols=["AAPL"],
                         strategies=[("silent", as_signal_fn(Silent()))])
    row = next(x for x in r.leaderboard if x["team_id"] == "silent")
    assert r.traders[0].fills == [] and row["net_worth"] == 100_000.0


# ── failure injection: the book disappears, then its prices turn NaN ────────
class FlakyMarket(FakeMarket):
    """A feed that breaks on a schedule: the AAPL book vanishes at tick 10,
    comes back with NaN prices at tick 20, and its accessors raise at 30."""

    def __init__(self):
        self.n = 0
        self.raising = False
        super().__init__({"AAPL": (199.9, 200.1), "MSFT": (399.9, 400.0)})

    def step(self):
        self.n += 1
        if self.n == 10:
            self.drop("AAPL")
            self.drop("MSFT")
        elif self.n == 20:
            self.books = {"AAPL": (NAN, NAN), "MSFT": (NAN, 400.0)}
        elif self.n == 30:
            self.raising = True

    def mid_price(self, s):
        if self.raising:
            raise KeyError(s)
        return super().mid_price(s)


def test_failure_injection_book_vanishes_then_nan_bot_returns_none():
    bot, mkt = ShippedTrader(), FlakyMarket()
    pf = FakePortfolio(positions={"AAPL": 10})                  # we hold the symbol that breaks
    results = []
    for _ in range(40):
        mkt.step()
        results.append(bot.on_tick(mkt, pf))                    # must never raise
    assert results[10:] == [None] * 30
    assert not bot.guard.tripped                                # no false loss from a missing price
    assert bot.guard.mark("AAPL") == pytest.approx(200.0)       # equity kept on the last good mark


# ── async: the live overlay path obeys the guard ────────────────────────────
def _desk_buy(qty):
    return TradeExecution(trade_id="d", symbol="AAPL", price=300.0, quantity=qty, buyer_id="house_desk",
                          seller_id="mm", aggressor="buy", fee=0.0, taker_id="house_desk", maker_id="mm")


@pytest.mark.asyncio
@pytest.mark.parametrize("tripped,want", [(False, [("AAPL", "buy")]), (True, [])],
                         ids=["armed", "tripped"])
async def test_async_tell_path_obeys_the_guard(tripped, want, monkeypatch):
    """The live bot's tell overlay never passes through on_tick: a tripped
    guard must still stop it (through the risk layer's latch)."""
    owner = ShippedTrader()
    owner.taker = 0.0001                                        # a cheap venue: the tell is taken
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot = live_bot(owner)
    if tripped:
        owner.guard.trip("test: daily loss")
        assert bot.risk.killed and bot.risk.kill_flatten
    bot._on_trade(_desk_buy(3))                                 # a q3 tell: the desk buys in 3 ticks
    await bot.finale_step(time.monotonic() + 0.3)
    assert [(o["symbol"], o["side"]) for o in bot._ws.orders() if o["side"] == "buy"] == want


# ── the bot inside the simulator ────────────────────────────────────────────
def run_sim(seed, ticks=400, bot=None, symbols=("AAPL",)):
    return SimSession().run(n_ticks=ticks, seed=seed, verbose=False,
                            strategies=[("my_bot", as_signal_fn(bot or ShippedTrader()))],
                            symbols=list(symbols))


def test_integration_shipped_bot_runs_in_the_simulator():
    r = run_sim(seed=7, ticks=400, symbols=("AAPL", "NVDA", "TSLA"))
    me = next(x for x in r.leaderboard if x["team_id"] == "my_bot")
    t = r.traders[0]
    assert len(t.pnl_curve) == 400
    assert all(math.isfinite(x) for x in t.pnl_curve)
    assert len(t.fills) >= 1                                    # the heartbeat round trip trades
    assert abs(me["net_worth"] - 100_000.0) < 100.0              # and risks almost nothing
    for q in me["positions"].values():
        assert abs(q) <= GuardLimits().max_pos_shares


def test_integration_guard_stops_a_losing_bot_inside_the_simulator():
    class Churn(ShippedTrader):
        def strategy(self, m, p):
            q = p.positions.get("AAPL", 0)
            return Signal(symbol="AAPL", side="sell" if q > 0 else "buy", quantity=5,
                          price=m.mid_price("AAPL"))
    bot = Churn(guard_limits=GuardLimits(max_daily_loss_usd=20.0))
    fn = as_signal_fn(bot)
    now = {"tick": 0}
    sent_at, trip_at = [], []
    trip_cb = bot.guard.on_trip
    bot.guard.on_trip = lambda reason: (trip_at.append(now["tick"]), trip_cb(reason))

    def recording(symbol, prices, history, book, portfolio):
        now["tick"] = len(history)
        sig = fn(symbol, prices, history, book, portfolio)
        if sig is not None:
            sent_at.append(now["tick"])
        return sig

    r = SimSession().run(n_ticks=600, seed=3, verbose=False, symbols=["AAPL"],
                         strategies=[("churn", recording)])
    assert bot.guard.tripped and bot.guard.done and len(trip_at) == 1
    assert len(sent_at) > 10                                    # it traded before the trip ...
    late = [t for t in sent_at if t > trip_at[0]]
    assert len(late) <= bot.guard.limits.flatten_tries          # ... only flatten orders after it
    assert max(sent_at) < 600 - 100                             # and nothing for the rest of the run
    me = next(x for x in r.leaderboard if x["team_id"] == "churn")
    assert me["positions"] == {}                                # flat at the end
    assert 100_000.0 - me["net_worth"] < 20.0 + 10.0            # the stop held (one spread of slack)


def test_session_is_deterministic_under_a_seed():
    a, b = run_sim(seed=3).leaderboard, run_sim(seed=3).leaderboard
    assert [r["net_worth"] for r in a] == [r["net_worth"] for r in b]


def test_shipped_and_finale_bots_trade_identically_when_the_guard_is_idle():
    a = run_sim(seed=11, ticks=600, bot=FinaleTrader(), symbols=("AAPL", "TSLA"))
    b = run_sim(seed=11, ticks=600, bot=ShippedTrader(), symbols=("AAPL", "TSLA"))
    key = lambda r: [(t.symbol, t.price, t.quantity) for t in r.exchange.trade_log if "my_bot" in
                     (t.buyer_id, t.seller_id)]
    assert key(a) == key(b)
    assert a.traders[0].pnl_curve == b.traders[0].pnl_curve


def test_guard_object_can_be_injected(market, portfolio):
    g = RiskGuard(GuardLimits(max_pos_shares=1))
    t = ShippedTrader(guard=g)
    assert t.guard is g and g.on_trip == t._on_guard_trip
