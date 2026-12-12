"""Phase 3 guard 4 — graceful degradation under halts and shocks.

When a symbol is halted: stop sending, do not spam rejects, and re-enter
deliberately on resume (after a grace period, into a sane book) rather than at
the first tick. Event payloads are the ones engine/exchange/server.py broadcasts.
"""

from __future__ import annotations

from arena import Signal

from _seat4_fakes import Clock, FakeMarket, FakePortfolio, make_bot, make_risk, make_trader, place

HALT = {"symbol": "TSLA", "reason": "TSLA velocity halt: 6.5% move in 60s (threshold 5.0%)",
        "duration": 300, "halt_num": 1}


def _halt(clock):
    return dict(HALT, resume_at=clock() + 300)


def test_no_order_reaches_the_wire_while_a_symbol_is_halted(tmp_path):
    clock = Clock()
    m = FakeMarket({"TSLA": (199.9, 200.1), "AAPL": (99.95, 100.05)})
    bot, sent = make_bot(tmp_path, clock, m, {"TSLA": 50})
    bot._owner.on_event("TRADING_HALT", "Trading halted on TSLA", _halt(clock))
    place(bot, Signal(symbol="TSLA", side="sell", quantity=50, price=199.0))   # even an exit
    assert sent.orders == []
    place(bot, Signal(symbol="AAPL", side="buy", quantity=5, price=100.10))    # others trade on
    assert [o.symbol for o in sent.orders] == ["AAPL"]


def test_re_entry_waits_for_the_resume_grace(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, resume_grace_s=5.0)
    r.on_halt("TSLA", 300)
    clock.advance(300)
    r.on_resume("TSLA")
    args = ("TSLA", "buy", 10, 200.0, {}, {"TSLA": 200.0}, 2e5, 199.9, 200.1)
    assert r.check_order(*args).reason == "RESUME_GRACE"         # first ticks after the resume
    clock.advance(4.9)
    assert r.check_order(*args).reason == "RESUME_GRACE"
    clock.advance(0.2)
    assert r.check_order(*args).qty == 10                        # deliberate re-entry


def test_after_the_grace_new_risk_needs_a_sane_spread(tmp_path):
    """The reopening book is thin: a 3% spread blocks new entries, not exits."""
    clock = Clock()
    r = make_risk(tmp_path, clock, resume_grace_s=5.0, resume_max_spread=0.015)
    r.on_halt("TSLA", 300); r.on_resume("TSLA"); clock.advance(6)
    wide = (197.0, 203.0)
    assert r.check_order("TSLA", "buy", 10, 200.0, {}, {"TSLA": 200.0}, 2e5, *wide).reason == "RESUME_WIDE_SPREAD"
    assert r.check_order("TSLA", "sell", 10, 199.0, {"TSLA": 10}, {"TSLA": 200.0}, 2e5, *wide).qty == 10
    assert r.check_order("TSLA", "buy", 10, 200.0, {}, {"TSLA": 200.0}, 2e5, 199.9, 200.1).qty == 10


def test_market_wide_halt_blocks_everything_until_resumed(tmp_path):
    clock = Clock()
    t = make_trader(tmp_path, clock)
    t.on_event("MARKET_HALT", "Level 1 circuit breaker", {"level": 1, "reason": "−7%", "duration": 900})
    r = t.risk
    assert r.check_order("AAPL", "buy", 1, 100.0, {}, {"AAPL": 100.0}, 2e5).reason == "MARKET_HALT"
    t.on_event("MARKET_RESUMED", "resumed", {"level": 1})
    assert r.check_order("AAPL", "buy", 1, 100.0, {}, {"AAPL": 100.0}, 2e5).reason == "RESUME_GRACE"
    clock.advance(6)
    assert r.check_order("AAPL", "buy", 1, 100.0, {}, {"AAPL": 100.0}, 2e5, 99.95, 100.05).qty == 1


def test_a_halt_reject_is_learned_so_it_does_not_repeat(tmp_path):
    """Reconnected mid-halt (the venue never re-sends TRADING_HALT): the first order is
    rejected SYMBOL_HALTED, the next one is held locally instead of rejected again."""
    clock = Clock()
    r = make_risk(tmp_path, clock)
    r.on_reject("SYMBOL_HALTED", "NVDA")
    for _ in range(10):
        assert r.check_order("NVDA", "buy", 1, 100.0, {}, {"NVDA": 100.0}, 2e5).reason == "HALTED"
    assert not r.kill.tripped                                     # one reject, no storm
    clock.advance(301)
    r.evaluate({})                                                # the assumed 300 s halt expires
    clock.advance(6)
    assert r.check_order("NVDA", "buy", 1, 100.0, {}, {"NVDA": 100.0}, 2e5, 99.95, 100.05).qty == 1


def test_the_reaction_order_after_a_resume_waits_for_the_grace(tmp_path):
    """MyTrader re-arms its reaction order on TRADING_RESUMED; the risk layer holds it
    for the grace period instead of letting it go out at the first tick."""
    clock = Clock()
    m = FakeMarket({"TSLA": (199.9, 200.1)})
    t = make_trader(tmp_path, clock, resume_grace_s=5.0)
    pf = FakePortfolio({}, cash=1e6, market=m)
    t.signals(m, pf)                                              # learns mids
    t.on_event("TRADING_HALT", "halted", _halt(clock))
    t._unanswered.append((t._venue_tick - 100, {"TSLA"}))
    assert t.signals(m, pf) == []
    clock.advance(300)
    t.on_event("TRADING_RESUMED", "Trading resumed on TSLA", {"symbol": "TSLA"})
    assert t.signals(m, pf) == []                                 # first tick after the resume
    clock.advance(5.5)
    out = t.signals(m, pf)
    assert [s.symbol for s in out] == ["TSLA"]                    # now, deliberately
