"""Phase 3 guard 1 — hard pre-trade limits (team/risk.py: RiskManager.check_order).

Each test shows the trigger and the resulting behaviour. The integration tests go
through the bot's real send path (_Bot._place_order) with the wire replaced by a
recorder: an order that would breach a limit must never reach it.
"""

from __future__ import annotations

from arena import Signal

from _seat4_fakes import Clock, FakeMarket, FakePortfolio, make_bot, make_risk, make_trader, place

MARKS = {"AAPL": 100.0, "MSFT": 400.0}
NW = 200_000.0


def test_position_limit_clips_an_order_to_what_fits(tmp_path):
    r = make_risk(tmp_path, max_position=150)
    d = r.check_order("AAPL", "buy", 500, 100.0, {"AAPL": 20}, MARKS, NW)
    assert (d.qty, d.reason) == (130, "POSITION_LIMIT")          # 20 held + 130 = the 150 cap


def test_short_side_has_the_same_cap(tmp_path):
    r = make_risk(tmp_path, max_position=150)
    d = r.check_order("AAPL", "sell", 500, 100.0, {"AAPL": -100}, MARKS, NW)
    assert (d.qty, d.reason) == (50, "POSITION_LIMIT")


def test_orders_in_flight_count_toward_the_limit(tmp_path):
    """Two orders sent before either fills must not add up past the cap."""
    r = make_risk(tmp_path, max_position=150)
    d = r.check_order("AAPL", "buy", 100, 100.0, {"AAPL": 0}, MARKS, NW, pending={"AAPL": 120})
    assert (d.qty, d.reason) == (30, "POSITION_LIMIT")


def test_gross_notional_limit(tmp_path):
    """Gross = Σ|position| × mark ≤ 1.4 × net worth = $280k. $270k is held."""
    r = make_risk(tmp_path, max_position=10_000, venue_limit=10_000, max_net_frac=10)
    held = {"MSFT": 600, "AAPL": -300}                           # 240k + 30k gross
    d = r.check_order("AAPL", "sell", 500, 100.0, held, MARKS, NW)
    assert (d.qty, d.reason) == (100, "GROSS_NOTIONAL")          # only $10k of room


def test_net_notional_limit(tmp_path):
    """Net = |Σ position × mark| ≤ 1.1 × net worth = $220k. +$200k is held."""
    r = make_risk(tmp_path, max_position=10_000, venue_limit=10_000)
    d = r.check_order("AAPL", "buy", 1000, 100.0, {"MSFT": 500}, MARKS, NW)
    assert (d.qty, d.reason) == (200, "NET_NOTIONAL")


def test_an_order_that_reduces_exposure_is_never_blocked(tmp_path):
    """Over every limit at once, selling down is still allowed — a stop can always exit.
    (Only the per-order fat-finger cap still applies: a big exit goes out in chunks.)"""
    r = make_risk(tmp_path, max_position=100, max_gross_frac=0.1, max_net_frac=0.1)
    d = r.check_order("MSFT", "sell", 100, 400.0, {"MSFT": 500}, MARKS, NW)
    assert (d.qty, d.reason) == (100, None)


def test_price_collar_blocks_a_fat_finger_price(tmp_path):
    r = make_risk(tmp_path)
    assert r.check_order("AAPL", "buy", 10, 108.0, {}, MARKS, NW).reason == "PRICE_COLLAR"
    assert r.check_order("AAPL", "buy", 10, 106.0, {}, MARKS, NW).qty == 10    # inside 7%


def test_one_order_notional_cap(tmp_path):
    r = make_risk(tmp_path, max_position=10_000, venue_limit=10_000, max_order_notional=60_000)
    d = r.check_order("MSFT", "buy", 1000, 400.0, {}, MARKS, 1e9)
    assert (d.qty, d.reason) == (150, "ORDER_NOTIONAL")


def test_breaching_order_never_reaches_the_wire(tmp_path):
    """Through _Bot._place_order: at the cap, a buy sends nothing; below it, only what fits."""
    clock = Clock()
    m = FakeMarket({"AAPL": (99.95, 100.05)})
    bot, sent = make_bot(tmp_path, clock, m, {"AAPL": 150}, max_position=150)
    place(bot, Signal(symbol="AAPL", side="buy", quantity=50, price=100.10))
    assert sent.orders == []                                      # at the cap: never sent

    bot, sent = make_bot(tmp_path, clock, m, {"AAPL": 120}, max_position=150)
    place(bot, Signal(symbol="AAPL", side="buy", quantity=50, price=100.10))
    assert [o.quantity for o in sent.orders] == [30]              # clipped to the cap, IOC
    assert sent.orders[0].order_type == "ioc"


def test_strategy_signals_are_checked_before_they_are_emitted(tmp_path):
    """MyTrader.signals() itself clips: the backtester and the live bot see the same limit."""
    clock = Clock()
    m = FakeMarket({"AAPL": (99.95, 100.05)})
    t = make_trader(tmp_path, clock, max_position=150)
    pf = FakePortfolio({"AAPL": 100}, market=m)
    t._refs["AAPL"] = 100.0
    t._strategy_signals = lambda market, portfolio: [
        Signal(symbol="AAPL", side="buy", quantity=400, price=100.10)]
    out = t.signals(m, pf)
    assert [(s.symbol, s.quantity) for s in out] == [("AAPL", 50)]


def test_a_market_wide_shock_is_sized_as_one_market_event(tmp_path):
    """Found by the stress run: an 11-symbol SHOCK was sized as 11 single-name events
    (11 × 30% of net worth). It now shares the market budget (60%) across the names."""
    import team.seat4.trader as T
    clock = Clock()
    syms = ["AAPL", "MSFT", "NVDA", "TSLA"]
    m = FakeMarket({s: (99.95, 100.05) for s in syms})
    t = make_trader(tmp_path, clock)
    t.signals(m, FakePortfolio({}, market=m))                    # learns mids/refs
    for s in syms:
        t._refs[s] = 100.0
    t.on_event("SHOCK", "Flash crash", {"shock_id": "flash_crash", "affected": syms,
                                         "prices": {s: 95.0 for s in syms}})
    assert {s: r.risk_frac for s, r in t.rides.items()} == {s: T.RIDE_RISK_MARKET / 4 for s in syms}
