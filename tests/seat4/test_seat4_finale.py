"""Finale (week 10, Phase 5 Part A): futures flat, the NEWS tape, the house desk's tells,
and an unattended three-hour block (automatic trips clear, small signal orders survive
the soft stop). Payloads are the shapes the finale page documents.
"""

from __future__ import annotations

import pathlib

import pandas as pd
import pytest
from arena import Signal
from shared.messages import TradeExecution

from _seat4_fakes import Clock, FakeMarket, FakePortfolio, make_bot, make_risk, make_trader
from team.seat4.desk_tells import TellDetector
from team.seat4.news_model import NewsModel

PRACTICE = pathlib.Path(__file__).resolve().parents[2] / "finale_data" / "finale_headlines_practice.csv"   # not committed (course data)
QUOTES = {"AAPL": (199.9, 200.1), "AMD": (49.95, 50.05), "NVDA": (119.9, 120.1),
          "TSLA": (249.9, 250.1), "ARENA10": (299.9, 300.1)}


def sent(t, sigs: list) -> list:
    """What _Bot._place_order does for each order it really sends."""
    for sig in sigs:
        t.on_sent(sig)
        t._inflight.pop(sig.symbol, None)          # the IOC is answered at once in these tests
    return sigs


def news(sym: str, headline: str, nid: str = "n-1") -> dict:
    return {"symbol": sym, "headline": headline, "source": "Meridian Wire", "tick": 4210, "id": nid}


# ── futures: deliberately flat ───────────────────────────────────────────────

def test_futures_are_never_bought_or_sold_short(tmp_path):
    r = make_risk(tmp_path)
    marks = {"ARENA10": 300.0}
    assert r.check_order("ARENA10", "buy", 1, 300.0, {}, marks, 2e5).reason == "FUTURES_FLAT"
    assert r.check_order("ARENA10", "sell", 1, 300.0, {}, marks, 2e5).reason == "FUTURES_FLAT"
    assert r.check_order("ARENA10", "sell", 2, 300.0, {"ARENA10": 2}, marks, 2e5).qty == 2   # back to flat only


def test_a_market_wide_event_never_rides_the_future(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    t.signals(m, FakePortfolio({}, market=m))
    t.on_event("CALENDAR_EVENT", "Econ print", {"pct": -0.03, "affected": list(QUOTES), "market_wide": True,
                                                 "ramp_ticks": 15, "overshoot": 1.3})
    assert "ARENA10" not in t.rides and t.rides


# ── NEWS ─────────────────────────────────────────────────────────────────────

@pytest.mark.skipif(not PRACTICE.exists(), reason="finale practice headlines are course data, not in git")
def test_news_model_on_the_practice_set():
    df = pd.read_csv(PRACTICE)
    m = NewsModel()
    tone = df.tone.map({"negative": -1, "neutral": 0, "positive": 1})
    sides = [m.decide(h, s).side for h, s in zip(df.headline, df.symbol, strict=True)]
    d = pd.DataFrame({"tone": tone, "side": sides})
    directional = d[d.tone != 0]
    traded = directional[directional.side != 0]
    assert len(traded) / len(directional) > 0.95
    assert (traded.side == traded.tone).mean() > 0.98
    assert (d[d.tone == 0].side != 0).mean() < 0.05            # bar: trade < 40% of neutral headlines


def test_a_directional_headline_trades_and_locks_the_stock(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    pf = FakePortfolio({}, market=m)
    t.on_event("NEWS", "", news("NVDA", "NVIDIA misses Q3 estimates as revenue falls 12%"))
    out = sent(t, t.signals(m, pf))
    assert [(s.symbol, s.side) for s in out] == [("NVDA", "sell")]
    # for the next minute nothing else on NVDA may buy
    t._strategy_signals = lambda market, portfolio: [Signal(symbol="NVDA", side="buy", quantity=5, price=120.2)]
    clock.advance(1)
    assert t.signals(m, pf) == []
    clock.advance(61)
    assert [s.side for s in t.signals(m, pf)] == ["buy"]


def test_a_neutral_headline_is_not_traded(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    for h in ("Apple to change ticker display on exchange website",
              "Apple board declares regular quarterly dividend, unchanged",
              "Apple to report results Thursday; analysts expect a beat and a miss in equal measure"):
        t.on_event("NEWS", "", news("AAPL", h))
    assert t.signals(m, FakePortfolio({}, market=m)) == []


def test_one_share_when_fees_are_high(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    t.taker = 0.04
    t.on_event("NEWS", "", news("AMD", "AMD wins $4.2 billion multi-year cloud contract"))
    assert [(s.side, s.quantity) for s in t.signals(m, FakePortfolio({}, market=m))] == [("buy", 1)]


# ── the desk's tells ─────────────────────────────────────────────────────────

def test_tell_rule_and_aggregation():
    d = TellDetector()
    d.on_desk_print("AMD", +1, 3, 0.0)      # follow → buy
    d.on_desk_print("NVDA", +1, 4, 0.0)     # fade → sell
    d.on_desk_print("TSLA", -1, 7, 0.0)     # nothing to read
    d.on_desk_print("AAPL", +1, 10, 0.0)    # a 17-lot printed as 10 + 7: not a tell
    d.on_desk_print("AAPL", +1, 7, 0.05)
    assert d.poll(0.1) == []                # still aggregating
    got = {(t.symbol, t.direction) for t in d.poll(0.2)}
    assert got == {("AMD", +1), ("NVDA", -1)} and d.seen == 3 and d.readable == 2


def test_a_tell_trades_on_the_cheap_names_inside_its_window(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    t._tell_syms = None
    pf = FakePortfolio({}, market=m)
    t.on_desk_print("AMD", -1, 5)            # desk sells 5 → the desk will BUY: we buy
    clock.advance(0.2)
    out = sent(t, t.signals(m, pf))
    assert [(s.symbol, s.side) for s in out][:1] == [("AMD", "buy")]
    assert "ARENA10" not in t._tell_syms
    t.on_desk_print("AMD", +1, 3)            # a second tell inside TELL_MIN_GAP_S: skipped
    clock.advance(0.2)
    assert all(s.symbol != "AMD" for s in t.signals(m, pf))


def test_a_tell_never_trades_against_a_headline(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    t._tell_syms = {"AMD"}
    pf = FakePortfolio({}, market=m)
    t.on_event("NEWS", "", news("AMD", "AMD cuts long-term margin target at investor day"))
    sent(t, t.signals(m, pf))                 # the news sell goes out
    t.on_desk_print("AMD", +1, 3)             # tell says buy
    clock.advance(0.2)
    assert all(not (s.symbol == "AMD" and s.side == "buy") for s in t.signals(m, pf))


def test_desk_prints_reach_the_detector_from_the_feed(tmp_path):
    clock = Clock()
    m = FakeMarket(QUOTES)
    bot, _ = make_bot(tmp_path, clock, m, {})
    bot._on_trade(TradeExecution(trade_id="t1", symbol="AMD", price=50.05, quantity=6,
                                 buyer_id="house_desk", seller_id="mm_1", aggressor="buy", fee=0.0))
    clock.advance(0.2)
    assert [(x.symbol, x.direction) for x in bot._owner.tells.poll(clock())] == [("AMD", +1)]


# ── unattended block ─────────────────────────────────────────────────────────

def test_automatic_trips_clear_after_the_cooldown_manual_ones_latch(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, auto_trip_cooldown_s=120, reject_storm=3)
    for _ in range(3):
        r.on_reject("PRICE_BAND", "AAPL")
    assert r.kill.tripped and r.kill.auto
    clock.advance(121)
    r.evaluate({})
    assert not r.kill.tripped                                     # trading resumes on its own
    r.control_path.write_text("halt\n")
    r.evaluate({})
    clock.advance(1000)
    r.evaluate({})
    assert r.kill.tripped                                         # a human's halt stays


def test_small_signal_orders_pass_the_soft_stop(tmp_path):
    r = make_risk(tmp_path, probe_notional=1500, session_soft_frac=0.01, position_stop_usd=1e9,
                  position_stop_pct=1.0)
    r.start_session(200_000)
    r.on_fill("buy", "AMD", 100, 150.0)
    r.on_fill("sell", "AMD", 100, 120.0)                          # −3,000 → exits only
    r.evaluate({})
    assert r.soft_stopped
    assert r.check_order("AMD", "buy", 1, 50.0, {}, {"AMD": 50.0}, 2e5).qty == 1        # $50 probe
    assert r.check_order("AMD", "buy", 100, 50.0, {}, {"AMD": 50.0}, 2e5).reason == "SESSION_SOFT_STOP"


def test_an_order_the_send_path_held_back_is_retried_not_lost(tmp_path):
    """Token bucket empty / auction / resync: _place_order sends nothing and on_sent is not
    called. The headline's order stays queued and goes out on a later pass, within its TTL."""
    clock = Clock()
    m = FakeMarket(QUOTES)
    t = make_trader(tmp_path, clock)
    pf = FakePortfolio({}, market=m)
    t.on_event("NEWS", "", news("TSLA", "Tesla plunges after court blocks flagship device"))
    assert [s.side for s in t.signals(m, pf)] == ["sell"]      # emitted, but held back by the send path
    clock.advance(1)
    out = sent(t, t.signals(m, pf))                           # emitted again, and this time sent
    assert [s.side for s in out] == ["sell"] and t.finale_stats["news_orders"] == 1
    clock.advance(1)
    assert t.signals(m, pf) == []                             # settled: never sent twice
    t.on_event("NEWS", "", news("TSLA", "Tesla subscriber numbers decline for the first time", "n-2"))
    clock.advance(21)                                         # nothing could go out for 21 s
    t._inflight["TSLA"] = ["sell", 1, clock(), None, 0]
    assert t.signals(m, pf) == [] and t.finale_stats["news_expired"] == 1


def test_an_empty_book_side_still_gets_a_directional_order(tmp_path):
    clock = Clock()
    m = FakeMarket({"AMD": (None, None)})
    t = make_trader(tmp_path, clock)
    t._refs["AMD"] = 150.0
    sig = t._signal_order(m, "AMD", -1, 1000.0)
    assert sig.side == "sell" and sig.price == round(150.0 * 0.99, 2)


def test_tell_names_are_the_cheapest_the_desk_actually_trades(tmp_path):
    clock = Clock()
    m = FakeMarket({"INTC": (21.9, 22.1), "AMD": (49.9, 50.1), "NVDA": (119.9, 120.1),
                    "TSLA": (249.9, 250.1), "AAPL": (199.9, 200.1), "META": (699, 701)})
    t = make_trader(tmp_path, clock)
    for sym in ("AMD", "NVDA", "TSLA", "AAPL", "META"):          # the desk never prints INTC
        t.on_desk_print(sym, +1, 12)
    assert t._tell_symbols(m) == {"AMD", "NVDA", "AAPL", "TSLA"}
