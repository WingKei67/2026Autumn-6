"""HW 9, seat 6_rings_trader_1 (Yao Zhao): the shipped finale bot, team/trader_shipped_wk.py.

The strategy under test is trader_1's own finale code, unchanged: team/finale_wk.py (desk-tell rule, NEWS model)
and team/trader_finale_wk.py (FinaleTrader, FinaleBot, FinaleRiskManager), behind team/kill_switch.py's RiskGuard.
The finale preset sends nothing from on_tick (its orders come from the desk-tell and NEWS paths), so the guard
tests that need an on_tick order use `Scripted`, a stand-in signal source that replaces only `strategy()`; every
test of a trading decision runs the real code. Offline: fake market / portfolio / websocket, SimSession. No network.

Run:  PYTHONPATH=engine:. python -m pytest tests/wk/test_hw9_wk.py -v
"""
from __future__ import annotations

import asyncio
import json
import math
from collections import deque

import pytest
from fakes import FakeClock, FakeMarket, FakePortfolio
from shared.messages import Signal
from sim.session import SimSession
from trader import config

import team.trader_finale_wk as tf
from arena import as_signal_fn
from team.decision_log import DecisionLog
from team.finale_wk import (
    DESK_ID,
    DeskTellModel,
    DeskTellTracker,
    NewsModel,
)
from team.kill_switch import GuardLimits, RiskGuard
from team.risk import PRIMARY, RiskLimits, _Book
from team.trader_shipped_wk import OwnFills, ShippedFinaleTraderWK

NAN, INF = float("nan"), float("inf")
SEAT = "seat1_test"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))          # kill / reset files land in the test's own folder
    monkeypatch.setattr(config, "TEAM_ID", SEAT)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def limits():
    return GuardLimits(max_pos_shares=200, max_gross_usd=135_000.0, max_daily_loss_usd=5_000.0)


@pytest.fixture
def bot(clock, limits):
    return ShippedFinaleTraderWK(guard=RiskGuard(limits, clock=clock))


@pytest.fixture
def market():
    return FakeMarket.two_sided(AAPL=200.0, MSFT=400.0)


@pytest.fixture
def portfolio():
    return FakePortfolio(cash=100_000.0)


class Scripted(ShippedFinaleTraderWK):
    """Stand-in signal source for guard tests: replaces strategy() only and counts its calls."""

    def __init__(self, plan, **kw):
        super().__init__(**kw)
        self.plan, self.calls = plan, 0

    def strategy(self, market, portfolio):
        self.calls += 1
        return self.plan(market, portfolio) if callable(self.plan) else self.plan


def buy(sym="AAPL", qty=10, px=200.05):
    return Signal(symbol=sym, side="buy", quantity=qty, price=px)


# ── 1. signal math on hand-built inputs ─────────────────────────────────────
TINY_NEWS = {"classes": [-1, 0, 1], "intercept": {"-1": 0.0, "0": 0.5, "1": 0.0},
             "coef": {"-1": {"miss": 2.0}, "0": {}, "1": {"beat": 2.0, "beat <num>": 1.0}},
             "templates": {}, "company": {"AAPL": ["apple"]}, "lexicon_pos": ["beat"], "lexicon_neg": ["miss"],
             "p_dir": 0.85, "p_agree": 0.40}


def test_news_model_logistic_probabilities_match_a_hand_computed_softmax():
    m = NewsModel(TINY_NEWS)
    norm = m.normalize("Apple's quarter: beat 12%")              # company masked, number bucketed
    assert norm == "<co> quarter beat <num>"
    p = m.proba(norm)                                             # z = {-1: 0, 0: .5, 1: 0 + 2 + 1}
    z = {-1: 0.0, 0: 0.5, 1: 3.0}
    den = sum(math.exp(v) for v in z.values())
    for c in (-1, 0, 1):
        assert p[c] == pytest.approx(math.exp(z[c]) / den, rel=1e-12)
    assert sum(p.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("headline,want", [
    ("Apple beat estimates", (1, "lexicon+model")),               # lexicon +1, p(+1) = e^2/(1+e^.5+e^2) >= .40
    ("Apple miss estimates", (-1, "lexicon+model")),
    ("Apple holds its meeting", (0, "abstain")),                  # no lexicon word, no confident class
    ("", (0, "empty")),
])
def test_news_direction_tiers_on_hand_built_model(headline, want):
    d, _, why = NewsModel(TINY_NEWS).direction(headline)
    assert (d, why) == want


@pytest.mark.parametrize("prints,want_qty", [
    ([3], 3),                    # one print
    ([2, 1], 3),                 # a desk order that walked two levels: one tell of 3
    ([4, 2, 1], 7),
    ([9], None),                 # larger than the model's max size: not a tell
])
def test_tell_size_is_the_group_total(prints, want_qty):
    tr = DeskTellTracker(group_s=0.25, max_qty=8)
    for q in prints:
        tr.on_print(PRIMARY, "AAPL", DESK_ID, "mm", q, now=10.0)
    tells = tr.flush(now=11.0)
    assert [t.qty for t in tells] == ([] if want_qty is None else [want_qty])


@pytest.mark.parametrize("qty,desk_side,want", [(3, 1, 1), (6, -1, -1), (4, 1, -1), (5, -1, 1), (1, 1, 0), (8, -1, 0)])
def test_shipped_size_rule_follow_3_6_fade_4_5_abstain_rest(qty, desk_side, want):
    assert DeskTellModel.load().predict(qty, desk_side) == want


# ── 2. position and P&L accounting ──────────────────────────────────────────
def test_fill_book_average_cost_cash_and_marked_pnl_by_hand():
    b = _Book()
    b.fill("buy", 10, 100.0, 0.10)
    b.fill("buy", 10, 110.0, 0.10)
    assert (b.pos, b.cost) == (20, pytest.approx(105.0))
    b.fill("sell", 15, 120.0, 0.18)
    assert b.pos == 5 and b.cost == pytest.approx(105.0)            # reducing keeps the entry
    assert b.cash == pytest.approx(-1000 - 1100 + 1800 - 0.38)
    assert b.fees == pytest.approx(0.38)
    assert b.pnl(130.0) == pytest.approx(b.cash + 5 * 130.0)        # = 15 x 15 + 5 x 25 - fees
    assert b.pnl(130.0) == pytest.approx(15 * 15 + 5 * 25 - 0.38)
    b.fill("sell", 10, 125.0, 0.0)                                  # through zero: a short at the new price
    assert (b.pos, b.cost) == (-5, pytest.approx(125.0))


def test_session_pnl_is_our_fills_on_every_venue_marked_at_that_venue():
    r = tf.FinaleRiskManager(RiskLimits(), team_id=SEAT)
    r.on_quote(PRIMARY, "AAPL", 199.0, 201.0, 200.0)
    r.on_fill(PRIMARY, "AAPL", "buy", 10, 195.0, 1.0)               # +10 x (200 - 195) - 1
    r.on_quote("feed-8773", "AAPL", 179.0, 181.0, 180.0)
    r.set_venue_ref("feed-8773", "AAPL", 180.0)
    r.on_fill("feed-8773", "AAPL", "sell", 5, 182.0, 0.5)           # +5 x (182 - 180) - 0.5
    assert r.session_pnl() == pytest.approx(49.0 + 9.5)


def test_granted_inventory_is_not_strategy_pnl(bot):
    """The seat opens holding a grant. Its mark-to-market is not ours: a 10 % drop on 400 granted AAPL
    ($8,000, more than the $5,000 stop) must not trip the guard, and the guard must never sell the grant."""
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(cash=50_000.0, positions={"AAPL": 400})
    assert bot.on_tick(mkt, pf) is None
    assert bot.opening == {"AAPL": 400}
    mkt.set("AAPL", 179.95, 180.05)
    assert bot.on_tick(mkt, pf) is None
    assert not bot.guard.tripped
    assert OwnFills(pf, bot.opening).positions == {}
    pf.fill("AAPL", "buy", 30, 180.05)                              # our own fill on top of the grant ...
    assert OwnFills(pf, bot.opening).positions == {"AAPL": 30}      # ... is what the stop measures


# ── 3. edge cases that kill live bots ───────────────────────────────────────
BROKEN = {
    "empty": {},
    "bid-only": {"AAPL": (199.9, None)},
    "ask-only": {"AAPL": (None, 200.1)},
    "nan": {"AAPL": (NAN, NAN)},
    "zero": {"AAPL": (0.0, 0.0)},
    "inf": {"AAPL": (INF, INF)},
}


@pytest.mark.parametrize("books", BROKEN.values(), ids=BROKEN.keys())
def test_broken_books_return_none_and_never_raise(books, portfolio):
    real = ShippedFinaleTraderWK()                                  # the production preset
    scripted = Scripted(buy())                                      # and a strategy that wants to buy
    for _ in range(3):
        assert real.on_tick(FakeMarket(books), portfolio) is None
        assert scripted.on_tick(FakeMarket(books), portfolio) is None
    assert not real.guard.tripped and not scripted.guard.tripped


@pytest.mark.parametrize("px", [0.0, NAN, INF, -1.0], ids=["zero", "nan", "inf", "negative"])
def test_zero_nan_or_negative_priced_signal_is_dropped(px, market, portfolio):
    assert Scripted(Signal(symbol="AAPL", side="buy", quantity=5, price=200.0).model_copy(
        update={"price": px})).on_tick(market, portfolio) is None


@pytest.mark.parametrize("cash,want", [(100_000.0, 10), (1_000.0, 4), (100.0, None), (0.0, None), (NAN, None)])
def test_insufficient_cash_cuts_or_drops_a_buy(cash, want, market):
    got = Scripted(buy(qty=10, px=200.05)).on_tick(market, FakePortfolio(cash=cash))
    assert (got.quantity if got else None) == want                  # 1,000 / (200.05 x 1.001) = 4.99 -> 4


def test_on_tick_of_the_finale_preset_is_none_on_a_good_market(bot, market, portfolio):
    """The finale preset sends no on_tick order (FINALE_BASE=0): it must return None, not raise or 0."""
    assert tf.BASE_STRATEGY is False
    assert all(bot.on_tick(market, portfolio) is None for _ in range(50))
    assert bot.strategy_errors == 0 and not bot.guard.tripped


def test_a_strategy_exception_is_one_none_tick_not_a_dead_bot(market, portfolio):
    def boom(m, p):
        raise ZeroDivisionError("bug")
    s = Scripted(boom)
    assert s.on_tick(market, portfolio) is None and s.strategy_errors == 1
    s.plan = buy()
    assert s.on_tick(market, portfolio) is not None                 # the next tick trades again


# ── 4. the guard (kill switch) ──────────────────────────────────────────────
def test_position_cap_cuts_a_buy_to_the_shares_left(market):
    s = Scripted(buy(qty=100))
    got = s.on_tick(market, FakePortfolio(cash=1e6, positions={"AAPL": 150}))
    assert got.quantity == 50                                        # 200 - 150
    assert s.on_tick(market, FakePortfolio(cash=1e6, positions={"AAPL": 200})) is None


def test_gross_notional_cap_cuts_a_buy(market):
    # 300 MSFT x 400 = 120,000 gross: 15,000 left at the AAPL mark of 200 -> 75 shares, not 100
    got = Scripted(buy(qty=100, px=200.05)).on_tick(market, FakePortfolio(cash=1e6, positions={"MSFT": 300}))
    assert got.quantity == 75


def test_reducing_risk_is_never_blocked_by_a_limit(market):
    sell = Signal(symbol="AAPL", side="sell", quantity=50, price=199.95)
    got = Scripted(sell).on_tick(market, FakePortfolio(cash=1_000.0, positions={"AAPL": 250, "MSFT": 300}))
    assert got.quantity == 50                                        # over both caps, yet the sell goes


def test_daily_loss_trips_flattens_then_stays_stopped_through_a_recovery(clock):
    s = Scripted(buy(qty=50), guard=RiskGuard(GuardLimits(max_daily_loss_usd=1_000.0), clock=clock))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(cash=100_000.0)
    sig = s.on_tick(mkt, pf)
    pf.fill("AAPL", sig.side, sig.quantity, 200.0)                   # long 50 at 200
    mkt.set("AAPL", 179.95, 180.05)                                  # -20 x 50 = -1,000: the stop
    calls = s.calls
    flat = s.on_tick(mkt, pf)
    assert s.guard.tripped and "daily loss" in s.guard.trip_reason
    assert (flat.symbol, flat.side, flat.quantity) == ("AAPL", "sell", 50)
    assert s.calls == calls                                          # the strategy was not asked
    pf.fill("AAPL", "sell", 50, 179.95)
    mkt.set("AAPL", 499.95, 500.05)                                  # the price recovers 2.5x ...
    clock.advance(6 * 3600)                                          # ... and hours pass
    assert [s.on_tick(mkt, pf) for _ in range(200)] == [None] * 200
    assert s.guard.done and s.calls == calls


def test_a_trip_latches_the_risk_layer_and_no_recovery_reset_clears_it(clock):
    s = Scripted(buy(qty=50), guard=RiskGuard(GuardLimits(max_daily_loss_usd=500.0), clock=clock))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(cash=100_000.0, positions={"AAPL": 50})
    s.on_tick(mkt, pf)                                               # opening book learned: the grant
    pf.fill("AAPL", "buy", 50, 200.0)
    mkt.set("AAPL", 189.95, 190.05)                                  # our 50: -500
    s.on_tick(mkt, pf)
    r = s.risk
    assert r.killed and r.kill_flatten and r.kill_source == "guard" and not r.kill_auto_clear
    r.on_connect(PRIMARY)
    r.tick()                                                         # connectivity / files / stops
    r.new_session()                                                  # a new block
    r.kill_file.write_text("")                                       # an operator drill: kill file ...
    r._kill_file_t = -INF
    r.tick()
    r.kill_file.unlink()                                             # ... then re-arm by removing it
    r._kill_file_t = -INF
    r.tick()
    assert r.killed and r.kill_source == "guard"                     # the drill cannot clear an automatic trip
    assert not r.check(PRIMARY, "AAPL", "buy", 1, 190.05, {PRIMARY: {"AAPL": 100}}).ok


def test_operator_drill_kill_is_cleared_by_removing_the_kill_file():
    """The scripted demo drill (scripts/finale_ctl.sh): a HUMAN kill, re-armed by removing the file."""
    r = ShippedFinaleTraderWK().risk
    r.kill_file.write_text("flatten")
    r.tick()
    assert r.killed and r.kill_source == "human" and r.kill_flatten
    r.kill_file.unlink()
    r._kill_file_t = -INF
    r.tick()
    assert not r.killed


def test_risk_layer_session_hard_stop_kills_flattens_our_fills_not_the_grant_and_latches():
    r = tf.FinaleRiskManager(RiskLimits(session_hard_stop=0.02), team_id=SEAT)
    r.set_start_nw(250_000.0)
    r.on_quote(PRIMARY, "AAPL", 199.9, 200.1, 200.0)
    r.on_fill(PRIMARY, "AAPL", "buy", 100, 200.0, 0.0)
    r.on_quote(PRIMARY, "AAPL", 149.9, 150.1, 150.0)                 # -50 x 100 = -5,000 = -2 % of 250k
    r.tick()
    assert r.killed and r.kill_flatten and "session stop" in r.kill_reason
    fl = r.flatten_orders()
    assert [(o.symbol, o.side, o.qty) for o in fl] == [("AAPL", "sell", 100)]   # our 100, not the grant
    r.on_quote(PRIMARY, "AAPL", 299.9, 300.1, 300.0)                 # P&L recovers to +10,000
    r.tick()
    assert r.killed
    assert not r.check(PRIMARY, "AAPL", "buy", 1, 300.1, {PRIMARY: {"AAPL": 600}}).ok


def test_pending_orders_and_fills_count_against_the_position_cap():
    r = tf.FinaleRiskManager(RiskLimits(max_pos_shares=200), team_id=SEAT)
    r.on_quote(PRIMARY, "AAPL", 99.9, 100.1, 100.0)                  # $100: the 200-share cap binds, not $30k
    pos = {PRIMARY: {}}
    assert r.check(PRIMARY, "AAPL", "buy", 150, 100.1, pos).qty == 150
    r.on_order_sent(PRIMARY, "AAPL", "buy", 150, 100.1)              # in flight, not filled yet
    assert r.check(PRIMARY, "AAPL", "buy", 100, 100.1, pos).qty == 50
    r.on_fill(PRIMARY, "AAPL", "buy", 150, 100.1)                    # now it is a position ...
    pos = {PRIMARY: {"AAPL": 150}}
    assert r.check(PRIMARY, "AAPL", "buy", 100, 100.1, pos).qty == 50   # ... and still only 50 left
    r.on_order_sent(PRIMARY, "AAPL", "buy", 50, 100.1)               # position + in flight = the cap
    assert not r.check(PRIMARY, "AAPL", "buy", 1, 100.1, pos).ok


def test_a_pending_sell_is_not_counted_twice_as_reducing_in_reduce_only():
    """Reduce-only (the session soft stop): selling a long down is allowed; a second sell sent while the first is
    still in flight would open a short, so it must not pass as 'reducing'."""
    r = tf.FinaleRiskManager(RiskLimits(), team_id=SEAT)
    r.on_quote(PRIMARY, "AAPL", 99.9, 100.1, 100.0)
    r.reduce_only, r.reduce_only_reason = True, "session soft stop"
    pos = {PRIMARY: {"AAPL": 100}}
    assert r.check(PRIMARY, "AAPL", "sell", 100, 99.9, pos).qty == 100
    r.on_order_sent(PRIMARY, "AAPL", "sell", 100, 99.9)
    d = r.check(PRIMARY, "AAPL", "sell", 100, 99.9, pos)
    assert not d.ok and "reduce-only" in d.reason


def test_the_guard_runs_before_the_strategy(clock, market, portfolio):
    """Order of work in on_tick: books known -> guard -> strategy. An unmarked book stops it before signal logic."""
    s = Scripted(buy(), guard=RiskGuard(GuardLimits(), clock=clock))
    s.books_ready = False                                            # live: right after a reconnect
    assert s.on_tick(market, portfolio) is None and s.calls == 0
    s.books_ready = True
    assert s.on_tick(market, portfolio) is not None and s.calls == 1
    held_unmarked = FakePortfolio(positions={"ZZZ": 5})              # our fill in a symbol the market never priced
    assert s.on_tick(market, held_unmarked) is None and s.calls == 1  # equity unknown: the strategy is not asked


# ── 5. async: the live order paths obey the same switch ─────────────────────
class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def orders(self):
        return [o for o in self.sent if o.get("type") == "place_order"]


def live(owner):
    """trader_1's FinaleBot around `owner`, mid-session, no network (as in tests/test_finale_wk.py)."""
    owner.dlog = DecisionLog(None, tick=lambda: owner._n)
    b = tf.FinaleBot(owner, [])
    b._pending_news = deque()
    b._ws = _WS()
    b._session_open, b.auction = True, False
    b.portfolio.cash = 150_000.0
    owner.books_ready = True
    b.risk.on_connect(PRIMARY)
    b.risk.set_start_nw(150_000.0)
    return b


def _book(sym, bid, ask):
    return json.dumps({"type": "book_snapshot", "symbol": sym, "bids": [[bid, 50]] if bid else [],
                       "asks": [[ask, 50]] if ask else [], "mid_price": ((bid or 0) + (ask or 0)) / 2,
                       "spread": 0.2, "ref_price": 200.0, "asset_type": "equity"})


def _desk_print(sym, qty, i=0):
    return json.dumps({"type": "trade_execution", "trade_id": f"t{i}", "symbol": sym, "price": 200.0,
                       "quantity": qty, "buyer_id": DESK_ID, "seller_id": "mm", "aggressor": "buy", "fee": 0.0})


@pytest.mark.asyncio
@pytest.mark.parametrize("tripped", [False, True], ids=["armed", "tripped"])
async def test_async_desk_tell_path_obeys_the_guard(tripped):
    owner = ShippedFinaleTraderWK()
    b = live(owner)
    if tripped:
        owner.guard.trip("test: daily loss")                         # what pre_tick does on a breach
    await b.handle_frame(_book("AAPL", 199.9, 200.1))
    await b.handle_frame(_desk_print("AAPL", 3))                     # size 3, desk buys -> we buy 1
    await asyncio.sleep(0.3)                                         # the tell group closes
    sent = await b.finale_step()
    assert [(o["symbol"], o["side"], o["quantity"]) for o in b._ws.orders()] == \
        ([] if tripped else [("AAPL", "buy", 1)])
    assert sent == (0 if tripped else 1)


@pytest.mark.asyncio
async def test_async_finale_loop_generates_no_orders_while_killed(monkeypatch):
    owner = ShippedFinaleTraderWK()
    b = live(owner)
    monkeypatch.setattr(tf, "FINALE_LOOP_S", 0.01)
    owner.risk.kill("guard: daily loss", flatten=True, source="guard")
    called = {"step": 0}

    async def step(now=None):
        called["step"] += 1
        return 0
    b.finale_step = step
    await b.handle_frame(_book("AAPL", 199.9, 200.1))
    await b.handle_frame(_desk_print("AAPL", 3))
    task = asyncio.create_task(b._finale_loop())
    await asyncio.sleep(0.4)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert called["step"] == 0 and b._ws.orders() == []              # the loop checked the switch first


# ── 6. failure injection: the book disappears, then its prices turn invalid ─
class FlakyMarket(FakeMarket):
    """AAPL's book vanishes at tick 10, returns NaN/zero at 20, and the accessors raise at 30."""

    def __init__(self):
        self.n, self.raising = 0, False
        super().__init__({"AAPL": (199.9, 200.1), "MSFT": (399.9, 400.1)})

    def step(self):
        self.n += 1
        if self.n == 10:
            self.books = {}
        elif self.n == 20:
            self.books = {"AAPL": (NAN, NAN), "MSFT": (0.0, 400.1)}
        elif self.n == 30:
            self.raising = True

    def mid_price(self, s):
        if self.raising:
            raise KeyError(s)
        return super().mid_price(s)

    def best_bid(self, s):
        if self.raising:
            raise KeyError(s)
        return super().best_bid(s)


@pytest.mark.parametrize("make", [lambda: ShippedFinaleTraderWK(), lambda: Scripted(buy("AAPL", 5))],
                         ids=["finale-preset", "wants-to-buy"])
def test_failure_injection_book_vanishes_then_invalid_bot_returns_none(make):
    b, mkt = make(), FlakyMarket()
    pf = FakePortfolio(cash=100_000.0)
    assert b.on_tick(mkt, pf) is not None or isinstance(b, ShippedFinaleTraderWK)   # tick 0: opening book empty
    pf.fill("AAPL", "buy", 10, 200.0)                                # we hold (our own fill) the symbol that breaks
    out = []
    for _ in range(40):
        mkt.step()
        out.append(b.on_tick(mkt, pf))                               # must never raise
    assert out[9:] == [None] * 31
    assert not b.guard.tripped                                       # a missing price is not a loss
    assert b.guard.mark("AAPL") == pytest.approx(200.0)              # equity stays on the last good mark


@pytest.mark.asyncio
async def test_failure_injection_live_book_turns_one_sided_after_the_tell():
    b = live(ShippedFinaleTraderWK())
    await b.handle_frame(_book("AAPL", 199.9, 200.1))
    await b.handle_frame(_desk_print("AAPL", 3))
    await b.handle_frame(_book("AAPL", 199.9, None))                 # the ask side disappears
    await asyncio.sleep(0.3)
    assert await b.finale_step() == 0 and b._ws.orders() == [] and b.fin["no_quote"] == 1


# ── 7. inside the simulator ─────────────────────────────────────────────────
def run_sim(seed, ticks=400, bot=None, symbols=("AAPL",), team="my_bot"):
    return SimSession().run(n_ticks=ticks, seed=seed, verbose=False,
                            strategies=[(team, as_signal_fn(bot or ShippedFinaleTraderWK()))],
                            symbols=list(symbols))


def test_integration_the_shipped_trader_1_bot_runs_in_the_simulator():
    b = ShippedFinaleTraderWK()
    r = run_sim(seed=7, ticks=400, bot=b, symbols=("AAPL", "NVDA", "TSLA"))
    me = next(x for x in r.leaderboard if x["team_id"] == "my_bot")
    t = r.traders[0]
    assert len(t.pnl_curve) == 400 and all(math.isfinite(x) for x in t.pnl_curve)
    assert t.fills == [] and me["net_worth"] == 100_000.0           # no desk prints, no NEWS: no order
    assert b.strategy_errors == 0 and not b.guard.tripped and not b.risk.killed
    assert b._n == 400 * 3                                           # on_tick ran: once per symbol per tick


class Churn(Scripted):
    """Round-trips 5 AAPL at the market every call: loses the spread and the fee, steadily."""

    def __init__(self, **kw):
        super().__init__(lambda m, p: Signal(symbol="AAPL", side="sell" if p.positions.get("AAPL", 0) > 0
                                             else "buy", quantity=5, price=m.mid_price("AAPL")), **kw)


def test_integration_guard_stops_a_losing_strategy_inside_the_simulator():
    b = Churn(guard_limits=GuardLimits(max_daily_loss_usd=20.0))
    fn, tick, sent, trips = as_signal_fn(b), {"n": 0}, [], []
    cb = b.guard.on_trip
    b.guard.on_trip = lambda why: (trips.append(tick["n"]), cb(why))

    def rec(symbol, prices, history, book, portfolio):
        tick["n"] = len(history)
        s = fn(symbol, prices, history, book, portfolio)
        if s is not None:
            sent.append(tick["n"])
        return s
    r = SimSession().run(n_ticks=600, seed=3, verbose=False, symbols=["AAPL"], strategies=[("churn", rec)])
    assert b.guard.tripped and b.guard.done and len(trips) == 1 and b.risk.killed
    assert len([t for t in sent if t <= trips[0]]) > 10              # it traded before the trip ...
    assert len([t for t in sent if t > trips[0]]) <= b.guard.limits.flatten_tries   # ... then only closes
    assert max(sent) < trips[0] + 5                                   # ... and nothing for the rest of the run
    me = next(x for x in r.leaderboard if x["team_id"] == "churn")
    assert me["positions"] == {}                                     # flat at the end
    assert 100_000.0 - me["net_worth"] < 20.0 + 10.0                 # the stop held (one spread of slack)


def test_session_is_deterministic_under_a_seed():
    a, b = run_sim(seed=3).leaderboard, run_sim(seed=3).leaderboard
    assert [r["net_worth"] for r in a] == [r["net_worth"] for r in b]


def test_determinism_holds_for_a_bot_that_trades_and_the_path_seed_matters(monkeypatch):
    """Same inputs, same trades and the same equity path, even with the global RNG disturbed in between. The
    engine draws each price from random.Random(f"{symbol}:{tick}:{FUNDAMENTAL_SEED}"), so SimSession's `seed`
    (it seeds the global `random` only) does not move the path: the non-vacuity check varies FUNDAMENTAL_SEED."""
    import random

    import plugins.securities.defaults as px
    key = lambda r: ([(t.symbol, t.price, t.quantity, t.buyer_id, t.seller_id, t.aggressor, t.fee)
                      for t in r.exchange.trade_log], r.traders[0].pnl_curve)
    churn = lambda: Churn(guard_limits=GuardLimits(max_daily_loss_usd=1e9))
    a = run_sim(seed=5, ticks=300, bot=churn())
    random.seed(12345)
    [random.random() for _ in range(1000)]
    b = run_sim(seed=5, ticks=300, bot=churn())
    assert len(a.exchange.trade_log) > 50
    assert key(a) == key(b)
    assert run_sim(seed=6, ticks=300, bot=churn()).price_history == a.price_history   # the engine fact above
    monkeypatch.setattr(px, "FUNDAMENTAL_SEED", "another-session")
    c = run_sim(seed=5, ticks=300, bot=churn())
    assert c.price_history != a.price_history and key(c) != key(a)                    # the test is not vacuous


def test_shipped_and_unshipped_trader_1_bots_behave_identically_while_the_guard_is_idle():
    a = run_sim(seed=11, ticks=300, bot=tf.FinaleTrader(), symbols=("AAPL", "TSLA"))
    b = run_sim(seed=11, ticks=300, bot=ShippedFinaleTraderWK(), symbols=("AAPL", "TSLA"))
    assert [x["net_worth"] for x in a.leaderboard] == [x["net_worth"] for x in b.leaderboard]
    assert a.traders[0].pnl_curve == b.traders[0].pnl_curve


def test_offline_runs_never_write_the_live_kill_file(tmp_path):
    b = Churn(guard_limits=GuardLimits(max_daily_loss_usd=1.0))
    run_sim(seed=3, ticks=200, bot=b)
    assert b.guard.tripped and not b.risk.kill_file.exists()


def test_a_live_trip_writes_the_kill_file_so_a_restart_stays_stopped():
    b = ShippedFinaleTraderWK(persist_trip=True)
    b.guard.trip("daily loss $5,000.00 >= $5,000.00")
    assert "flatten" in b.risk.kill_file.read_text()
    restarted = ShippedFinaleTraderWK()
    restarted.risk.tick()                                            # its first risk tick reads the file
    assert restarted.risk.killed and restarted.risk.kill_flatten
