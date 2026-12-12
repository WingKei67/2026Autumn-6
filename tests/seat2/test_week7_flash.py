"""
Week 7 (fast market): flashes, the message budget, an O(1) momentum read.

Trader
- the trade must beat two taker fees (house 200 bp: never → only the 1-share order)
- a drop → buy FLASH_SHARES at most half-way down, on the next tick; sell after it walks back
- a jump with shares held → sell them; with nothing held → a 1-share order that cannot fill
- pct may come as 0.02 or as 2.0 — both mean 2 %
- no order possible for FLASH_ACT_S → the flash is dropped (and logged as missed)
- momentum reads the live price deque in place: no list copy
Broker
- a FLASH stops requoting that symbol until the flash has walked back
- one requote (2 cancels + 2 orders) always fits in the budget
"""

from __future__ import annotations

import asyncio
import collections
import time

import pytest

import team.seat2.broker as tb
import team.seat2.trader as tt
from shared.messages import SessionEvent

from tests.seat2.test_trader import Clock, Market, Portfolio


# ── trader ──────────────────────────────────────────────────────────────────

@pytest.fixture
def bot():
    t = tt.EventTrader()
    t.now = Clock()
    return t


def _setup(bot, positions=None, taker=0.0014):
    """One normal tick first, so the bot knows the price before the flash.
    taker=0.0014 is a team venue's 14 bp; the house venue charges 0.02."""
    bot.on_event("FEE_SCHEDULE", "", {"taker": taker})
    market = Market({"AAPL": (99.95, 100.05)})
    pf = Portfolio(positions)
    bot._portfolio = pf
    assert bot.on_tick(market, pf) is None
    return market, pf


def test_drop_buys_then_sells_after_the_revert(bot):
    market, pf = _setup(bot)
    bot.on_event("FLASH", "", {"symbol": "AAPL", "pct": -0.02, "revert_ticks": 2})
    market.books["AAPL"] = (97.95, 98.05)                  # the flash hits the book

    bot.now.t += 0.5
    sig = bot.on_tick(market, pf)
    assert (sig.side, sig.quantity, sig.price) == ("buy", tt.FLASH_SHARES, 99.0)   # half-way down

    bot.on_sent(sig)                                       # the venue fills it at the ask
    bot.on_answer("AAPL")
    bot.on_fill("buy", "AAPL", sig.quantity, 98.05)
    pf.positions["AAPL"] = sig.quantity

    bot.now.t += 0.5
    assert bot.on_tick(market, pf) is None                 # not walked back yet: wait

    market.books["AAPL"] = (99.95, 100.05)                 # back to normal
    bot.now.t += 2.5
    sig = bot.on_tick(market, pf)
    assert (sig.side, sig.quantity) == ("sell", tt.FLASH_SHARES)
    bot.on_sent(sig)
    bot.on_answer("AAPL")
    bot.on_fill("sell", "AAPL", sig.quantity, 99.95)
    assert "AAPL" not in bot.flashes                       # round trip done


def test_jump_with_nothing_held_sends_a_one_share_order(bot):
    market, pf = _setup(bot)
    bot.on_event("FLASH", "", {"symbol": "AAPL", "pct": 0.02, "revert_ticks": 2})
    bot.now.t += 0.5
    sig = bot.on_tick(market, pf)
    assert (sig.side, sig.quantity) == ("buy", 1)
    assert sig.price < market.best_bid("AAPL") * 0.99      # far below: it cannot fill


def test_jump_with_shares_held_sells_them(bot):
    market, pf = _setup(bot, {"AAPL": 80})
    bot.on_event("FLASH", "", {"symbol": "AAPL", "pct": 2.0, "revert_ticks": 2})   # "2.0" = 2 %
    bot.now.t += 0.5
    sig = bot.on_tick(market, pf)
    assert (sig.side, sig.quantity, sig.price) == ("sell", tt.FLASH_SHARES, 101.0)  # half-way up


def test_house_fees_make_a_real_flash_trade_lose_so_only_one_share(bot):
    market, pf = _setup(bot, taker=0.02)                   # 2 × 2 % fees > the 1 % we can earn
    bot.on_event("FLASH", "", {"symbol": "AAPL", "pct": -0.02, "revert_ticks": 2,
                               "start_price": 100.0})
    bot.now.t += 0.5
    sig = bot.on_tick(market, pf)
    assert (sig.side, sig.quantity) == ("buy", 1)
    assert sig.price < market.best_bid("AAPL") * 0.99      # cannot fill: no fee paid


def test_flash_is_dropped_when_no_order_can_go_out(bot):
    market, pf = _setup(bot)
    bot.on_event("FLASH", "", {"symbol": "AAPL", "pct": -0.02, "revert_ticks": 2})
    bot.halt("AAPL", 60)                                   # halted: _check refuses every order
    bot.now.t += tt.FLASH_ACT_S + 0.1
    assert bot.on_tick(market, pf) is None
    assert "AAPL" not in bot.flashes


def test_momentum_reads_the_deque_without_copying():
    mo = tt.MomentumTrader()
    market = Market({"AAPL": (99.95, 100.05)})
    market.prices = None                                   # would crash if it were called
    market._price_history = {"AAPL": collections.deque([100.0] * 60 + [102.0], maxlen=200)}
    assert mo.momentum(market, "AAPL") == pytest.approx(0.02)


# ── broker ──────────────────────────────────────────────────────────────────

@pytest.fixture
def mm():
    b = tb._RiskBrokerBot(tb.MyBroker(), "ws://unused")
    b.sent = []

    async def _send(msg):
        b.sent.append(msg)
    b._send = _send
    b._session_open = True
    b.state.exchange_prices["NFLX"] = 100.0
    return b


def _orders(mm):
    return [o for o in mm.sent if getattr(o, "type", "") == "place_order"]


def test_broker_does_not_requote_during_a_flash(mm):
    ev = SessionEvent(event="FLASH", message="", data={"symbol": "NFLX", "pct": 0.02, "revert_ticks": 2})
    asyncio.run(mm._on_session_event(ev))
    asyncio.run(mm.quote_symbol("NFLX"))
    assert not _orders(mm)

    mm.flash_until["NFLX"] = time.time() - 1               # the flash is over
    asyncio.run(mm.quote_symbol("NFLX"))
    assert {o.side for o in _orders(mm)} == {"buy", "sell"}


def test_one_requote_fits_in_the_budget():
    assert tb._config.QUOTE_LEVELS == 1
    one_requote = 2 * tb._config.QUOTE_LEVELS * 2          # cancels + new orders, both sides
    assert one_requote <= tb.MSGS_BURST
    assert tb.MSGS_PER_S <= 8 / 2                          # half the week-7 team quota
