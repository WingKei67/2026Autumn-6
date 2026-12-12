"""Phase 3 — robustness of the risk layer across state changes.

- kill-switch commands act once; a stale `off` cannot reset a later trip
- a flatten is not done until the strategy book is flat, even through a halt and a reset
- account position/gross/net limits apply to every order, exits included
- halt state (market-wide too) survives a restart and a reconnect
- after a resume, new risk needs a valid, fresh, two-sided book
"""

from __future__ import annotations

import time

from arena import Signal

from _seat4_fakes import Clock, FakeMarket, FakePortfolio, make_bot, make_risk, make_trader, place

MARK = {"AAPL": 100.0, "INTC": 20.0, "MSFT": 400.0}
GOOD = (99.95, 100.05)


def cmd(r, text: str, written: float | None = None) -> None:
    r.control_path.write_text(f"{text} {written if written is not None else time.time()}\n")


# ── single-use commands ─────────────────────────────────────────────────────────────────────

def test_commands_are_single_use_and_cycles_work(tmp_path):
    r = make_risk(tmp_path)
    for _ in range(3):                                            # halt → off, three times
        cmd(r, "halt"); assert r.poll_control() == "halt" and r.kill.tripped
        assert not r.control_path.exists()                        # consumed
        cmd(r, "off"); assert r.poll_control() == "off" and not r.kill.tripped
    assert r.poll_control() is None                               # nothing left to re-apply


def test_a_stale_off_cannot_reset_a_later_automatic_trip(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, reject_storm=3)
    written_before = time.time() - 60                             # an `off` from a minute ago
    for _ in range(3):
        r.on_reject("PRICE_BAND", "AAPL")                         # automatic trip now
    assert r.kill.tripped
    cmd(r, "off", written_before)
    r.poll_control()
    assert r.kill.tripped and any("stale 'off' ignored" in w for _, w in r.events)
    cmd(r, "off")                                                 # a fresh off works
    r.poll_control()
    assert not r.kill.tripped


def test_latch_and_cycles_across_restarts(tmp_path):
    r = make_risk(tmp_path, reject_storm=3)
    for _ in range(3):
        r.on_reject("PRICE_BAND", "AAPL")
    r.save()
    cmd(r, "off", time.time() - 3600)                             # stale off left on disk
    r2 = make_risk(tmp_path); r2.load()
    r2.poll_control()
    assert r2.kill.tripped                                        # the automatic latch holds
    cmd(r2, "off"); r2.poll_control(); r2.save()
    r3 = make_risk(tmp_path); r3.load()
    assert not r3.kill.tripped
    cmd(r3, "halt"); r3.poll_control(); r3.save()
    r4 = make_risk(tmp_path); r4.load()
    assert r4.kill.tripped and not r4.control_path.exists()


# ── flatten until flat ─────────────────────────────────────────────────────────────────────

def test_intc_flatten_survives_a_halt_and_a_reset(tmp_path):
    """The stress-run case: flatten while INTC is halted, operator resets, INTC resumes."""
    clock = Clock()
    m = FakeMarket({"INTC": (19.98, 20.02)})
    t = make_trader(tmp_path, clock)
    pf = FakePortfolio({"INTC": 150}, market=m)
    t._refs["INTC"] = 20.0
    t.on_fill("buy", "INTC", 130, 20.0)
    t.on_event("TRADING_HALT", "halted", {"symbol": "INTC", "duration": 300, "resume_at": clock() + 300})
    cmd(t.risk, "flatten"); t.risk.poll_control()
    assert t.signals(m, pf) == []                                 # halted: the exit waits
    cmd(t.risk, "off"); t.risk.poll_control()                     # the operator resets meanwhile
    assert not t.risk.kill.tripped and t.risk.forced_exits() == {"INTC": -130}
    clock.advance(300)
    t.on_event("TRADING_RESUMED", "resumed", {"symbol": "INTC"})
    assert t.signals(m, pf) == []                                 # resume grace
    clock.advance(6)
    out = t.signals(m, pf)
    assert [(s.side, s.symbol, s.quantity) for s in out] == [("sell", "INTC", 130)]
    t.on_fill("sell", "INTC", 130, 19.99)
    assert t.risk.forced_exits() == {} and t.risk.book.qty == {}


def test_flatten_complete_only_when_flat(tmp_path):
    r = make_risk(tmp_path)
    r.on_fill("buy", "AAPL", 50, 100.0)
    r.on_fill("sell", "MSFT", 10, 400.0)
    cmd(r, "flatten"); r.poll_control()
    assert not r.flatten_complete
    r.on_fill("sell", "AAPL", 50, 100.0)
    assert not r.flatten_complete                                 # MSFT still open
    r.on_fill("buy", "MSFT", 10, 400.0)
    assert r.flatten_complete
    assert any("FLATTEN COMPLETE" in w for _, w in r.events)


# ── account limits on every order ─────────────────────────────────────────────────────────────────────

def test_closing_a_strategy_short_cannot_breach_account_gross(tmp_path):
    """Strategy short 100 AAPL, but the account is long 200 AAPL (the grant) and near the
    gross limit: buying back the short adds account exposure, so it is limited."""
    r = make_risk(tmp_path, max_position=10_000, venue_limit=10_000, max_net_frac=10)
    r.on_fill("sell", "AAPL", 100, 100.0)                         # strategy −100
    held = {"AAPL": 200, "MSFT": 650}                             # 20k + 260k = 280k = 1.4 × 200k
    d = r.check_order("AAPL", "buy", 100, 100.0, held, MARK, 200_000)
    assert (d.qty, d.reason) == (0, "GROSS_NOTIONAL")
    assert r.check_order("AAPL", "sell", 100, 100.0, held, MARK, 200_000).qty == 100   # reduces: fine


def test_reducing_gross_but_pushing_net_past_its_limit_is_limited(tmp_path):
    """Selling a long when the account is already net short makes net worse."""
    r = make_risk(tmp_path, max_position=10_000, venue_limit=10_000)
    held = {"AAPL": 100, "MSFT": -600}                            # net 10k − 240k = −230k (limit 220k)
    d = r.check_order("AAPL", "sell", 50, 100.0, held, MARK, 200_000)
    assert (d.qty, d.reason) == (0, "NET_NOTIONAL")
    assert r.check_order("MSFT", "buy", 50, 400.0, held, MARK, 200_000).qty == 50     # genuinely reduces


def test_a_flip_starts_the_new_side_at_the_cap(tmp_path):
    r = make_risk(tmp_path, max_position=150)
    d = r.check_order("AAPL", "sell", 500, 100.0, {"AAPL": 200}, MARK, 1e7)
    assert (d.qty, d.reason) == (350, "POSITION_LIMIT")           # 200 down to 0, then −150


# ── halts across restart and reconnect ─────────────────────────────────────────────────────────────────────

def test_market_halt_survives_a_restart_and_expires(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock)
    r.on_halt(None, 900)                                          # MARKET_HALT, 15 min
    r.save()
    r2 = make_risk(tmp_path, clock); r2.load()                    # restart mid-halt
    assert r2.check_order("AAPL", "buy", 1, 100.0, {}, MARK, 2e5, *GOOD).reason == "MARKET_HALT"
    clock.advance(901)
    r2.evaluate({})                                               # the venue never re-sends the resume
    assert r2.check_order("AAPL", "buy", 1, 100.0, {}, MARK, 2e5, *GOOD).reason == "RESUME_GRACE"
    clock.advance(6)
    assert r2.check_order("AAPL", "buy", 1, 100.0, {}, MARK, 2e5, *GOOD).qty == 1


def test_trader_restores_market_halt_from_its_session_state(tmp_path):
    clock = Clock()
    t = make_trader(tmp_path, clock)
    t.on_event("MARKET_HALT", "L1", {"level": 1, "reason": "−7%", "duration": 900})
    saved = t.session_state()
    t2 = make_trader(tmp_path, clock)
    t2.load_session_state(saved)
    assert t2._market_halt


def test_halt_holds_through_a_reconnect(tmp_path):
    clock = Clock()
    m = FakeMarket({"TSLA": (199.9, 200.1)})
    bot, sent = make_bot(tmp_path, clock, m, {"TSLA": 10})
    bot._owner.on_event("TRADING_HALT", "halted", {"symbol": "TSLA", "duration": 300, "resume_at": clock() + 300})
    bot._owner.risk.on_disconnect(); bot._owner.on_reconnect(); bot._owner.risk.on_connect()
    place(bot, Signal(symbol="TSLA", side="sell", quantity=10, price=199.5))
    assert sent.orders == []


def test_nothing_is_sent_before_the_bot_has_resynced(tmp_path):
    clock = Clock()
    m = FakeMarket({"AAPL": GOOD})
    bot, sent = make_bot(tmp_path, clock, m, {})
    bot._resync = True                                            # reconnected, no venue snapshot yet
    place(bot, Signal(symbol="AAPL", side="buy", quantity=1, price=100.1))
    assert sent.orders == []


# ── post-resume book ─────────────────────────────────────────────────────────────────────

def test_post_resume_book_validation(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock)
    r.on_halt("AAPL", 300); r.on_resume("AAPL"); clock.advance(6)
    q = lambda bid, ask, age=0.5: r.check_order("AAPL", "buy", 1, 100.0, {}, MARK, 2e5, bid, ask,
                                                book_age=age).reason
    assert q(None, 100.05) == "RESUME_ONE_SIDED_BOOK"
    assert q(float("nan"), 100.05) == "RESUME_INVALID_BOOK"
    assert q(0.0, 100.05) == "RESUME_INVALID_BOOK"
    assert q(100.10, 100.05) == "RESUME_CROSSED_BOOK"
    assert q(97.0, 103.0) == "RESUME_WIDE_SPREAD"
    assert q(99.95, 100.05, age=12.0) == "RESUME_STALE_BOOK"
    assert q(99.95, 100.05) is None
    clock.advance(61)                                             # outside the post-resume window
    assert q(None, None) is None
