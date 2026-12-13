"""Phase 3 guard 2 — stop-loss: per position and per session (team/risk.py).

The stops act on the STRATEGY book (positions our own fills created), not on the
granted starting shares the team keeps through the close.
"""

from __future__ import annotations

from arena import Signal

from _seat4_fakes import Clock, FakeMarket, FakePortfolio, make_risk, make_trader


def test_position_stop_on_an_adverse_move_flattens_and_closes_the_symbol(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, position_stop_pct=0.04, position_stop_usd=1e9)
    r.on_fill("buy", "NFLX", 100, 500.0)
    assert r.evaluate({"NFLX": 485.0}) == []                      # −3%: inside the stop
    fired = r.evaluate({"NFLX": 479.0})                           # −4.2%: stop
    assert fired and "POSITION STOP NFLX" in fired[0]
    assert r.forced_exits() == {"NFLX": -100}                     # sell the 100 back
    # new entries on NFLX are refused for the cooldown, exits are not
    assert r.check_order("NFLX", "buy", 10, 480.0, {"NFLX": 100}, {"NFLX": 479.0}, 2e5).reason == "STOPPED_SYMBOL"
    assert r.check_order("NFLX", "sell", 100, 478.0, {"NFLX": 100}, {"NFLX": 479.0}, 2e5).qty == 100
    r.on_fill("sell", "NFLX", 100, 478.0)
    assert r.forced_exits() == {}
    clock.advance(301)                                            # cooldown over
    assert r.check_order("NFLX", "buy", 10, 480.0, {}, {"NFLX": 479.0}, 2e5).qty == 10


def test_position_stop_on_dollars_lost(tmp_path):
    r = make_risk(tmp_path, position_stop_pct=1.0, position_stop_usd=2_000)
    r.on_fill("sell", "TSLA", 150, 200.0)                         # short 150
    assert r.evaluate({"TSLA": 213.0}) == []                      # −1,950
    assert r.evaluate({"TSLA": 213.5})                            # −2,025 → stop
    assert r.forced_exits() == {"TSLA": 150}                      # buy back the short


def test_granted_shares_are_never_stopped(tmp_path):
    """A −10% market drop marks the grant down; no fill of ours → nothing to stop."""
    r = make_risk(tmp_path)
    r.start_session(200_000)
    assert r.evaluate({"AAPL": 90.0, "MSFT": 360.0}, 180_000) == []
    assert r.forced_exits() == {} and r.allows_new_risk()


def test_session_soft_stop_means_exits_only(tmp_path):
    r = make_risk(tmp_path, session_soft_frac=0.01, session_hard_frac=0.02, position_stop_pct=1.0,
                  position_stop_usd=1e9)
    r.start_session(200_000)
    r.on_fill("buy", "AMD", 100, 150.0)
    r.on_fill("sell", "AMD", 100, 130.0)                          # realized −2,000 = −1%
    fired = r.evaluate({})
    assert fired and "SESSION SOFT STOP" in fired[0]
    assert not r.allows_new_risk() and not r.kill.tripped
    assert r.check_order("AAPL", "buy", 10, 100.0, {}, {"AAPL": 100.0}, 2e5).reason == "SESSION_SOFT_STOP"
    assert r.check_order("AAPL", "sell", 10, 100.0, {"AAPL": 20}, {"AAPL": 100.0}, 2e5).qty == 10   # reduces


def test_session_hard_stop_trips_the_kill_switch_and_flattens(tmp_path):
    r = make_risk(tmp_path, session_soft_frac=0.01, session_hard_frac=0.02, position_stop_pct=1.0,
                  position_stop_usd=1e9)
    r.start_session(200_000)
    r.on_fill("buy", "AMD", 100, 150.0)
    r.on_fill("sell", "META", 10, 600.0)
    fired = r.evaluate({"AMD": 110.0, "META": 600.0})            # −4,000 = −2%
    assert any("SESSION HARD STOP" in f for f in fired)
    assert r.kill.tripped and r.kill.flatten
    assert r.forced_exits() == {"AMD": -100, "META": 10}         # every strategy position


def test_a_stop_takes_the_symbol_over_from_the_ride(tmp_path):
    """MyTrader: once the stop fires, the ride on that symbol ends and the exit goes out."""
    clock = Clock()
    m = FakeMarket({"NFLX": (478.9, 479.1)})
    t = make_trader(tmp_path, clock, position_stop_pct=0.04, position_stop_usd=1e9)
    pf = FakePortfolio({"NFLX": 100}, market=m)
    t._refs["NFLX"] = 479.0
    t.on_fill("buy", "NFLX", 100, 500.0)
    t.rides["NFLX"] = object.__new__(type("R", (), {}))           # stand-in ride
    t.rides["NFLX"].state, t.rides["NFLX"].done_at = "hold", None
    t._strategy_signals = lambda market, portfolio: [
        Signal(symbol="NFLX", side="buy", quantity=50, price=480.0)]   # the ride would add
    t.risk.evaluate({"NFLX": 479.0})
    out = t.signals(m, pf)
    assert [(s.side, s.symbol, s.quantity) for s in out] == [("sell", "NFLX", 100)]
    assert "NFLX" not in t.rides
    assert out[0].price >= 479.0 * (1 - 0.03)                     # within the 3% stop cap
