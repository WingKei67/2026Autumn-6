"""Phase 3 role specifics — the broker (6_rings_broker traded 953 times in Session 6).

The broker is Jiacheng Li's team/broker.py (from the jiacheng branch). These tests
show each Phase 3 broker control firing:
  * quote skew: long inventory shades both quotes down, short shades them up
  * widening: the spread scales with realized volatility, capped at 2% of price
  * hard inventory limits: position + same-side resting ≤ cap, team limit, equity floor
  * halts: quotes cancelled on TRADING_HALT / MARKET_HALT, nothing until resumed
  * message budget: requotes never exceed the team's share of the venue quota
"""

from __future__ import annotations

import asyncio

import pytest

import team.broker as tb
from shared.messages import SessionEvent


@pytest.fixture
def mm():
    b = tb._RiskBrokerBot(tb.MyBroker(), "ws://unused")
    b.sent = []

    async def _send(msg):
        b.sent.append(msg)
    b._send = _send
    b._session_open = True
    b.state.exchange_prices.update({"NFLX": 100.0, "AMD": 50.0})
    return b


def _ev(event: str, **data) -> SessionEvent:
    return SessionEvent(event=event, message="", data=data)


def test_skew_shades_quotes_against_inventory():
    br = tb.MyBroker()
    br.prices = {"NFLX": 100.0}
    half = tb.INVENTORY_CAP // 2
    long_skew = br.skew("NFLX", half)
    assert long_skew == pytest.approx(-0.5 * 100.0 * tb.SKEW_AT_CAP_BPS / 1e4)   # long → quote lower
    assert br.skew("NFLX", -half) == pytest.approx(-long_skew)                    # short → quote higher
    assert br.skew("NFLX", 10 * tb.INVENTORY_CAP) == pytest.approx(-100.0 * tb.SKEW_AT_CAP_BPS / 1e4)  # capped
    assert br.skew("NFLX", 0) is None


def test_spread_widens_with_volatility_and_is_capped():
    br = tb.MyBroker()
    calm = [100.0 + 0.001 * (i % 2) for i in range(tb.VOL_WINDOW + 5)]
    wild = [100.0 + 0.5 * (i % 2) for i in range(tb.VOL_WINDOW + 5)]
    crazy = [100.0 + 5.0 * (i % 2) for i in range(tb.VOL_WINDOW + 5)]
    s_calm, s_wild, s_crazy = (br.spread("NFLX", 100.0, h) for h in (calm, wild, crazy))
    assert s_wild > s_calm
    assert s_wild == pytest.approx(tb.VOL_MULT * 0.5)                             # 4 × mean move
    assert s_crazy == pytest.approx(100.0 * tb.MAX_SPREAD_FRAC)                  # never wider than 2%


def test_inventory_limits_and_equity_floor(mm):
    mm.state.positions["NFLX"] = tb.INVENTORY_CAP - 10
    buy, sell = mm.room("NFLX")
    assert buy == 10 and sell == 2 * tb.INVENTORY_CAP - 10                       # nearly full long
    mm.start_nw, mm.nw = 100_000.0, 60_000.0                                      # below the 70% floor
    buy, sell = mm.room("NFLX")
    assert buy == 0 and sell == tb.INVENTORY_CAP - 10                            # only the side that flattens


def test_halt_cancels_quotes_and_blocks_until_resume(mm):
    mm.state.resting_orders["NFLX"] = {"buy_id": None, "buy_qty": 10, "sell_id": None, "sell_qty": 10,
                                       "buy_ids": ["b1"], "sell_ids": ["s1"]}
    asyncio.run(mm._on_session_event(_ev("TRADING_HALT", symbol="NFLX", duration=300, reason="velocity")))
    assert mm.is_halted("NFLX") and not mm.is_halted("AMD")
    assert {getattr(m, "order_id", None) for m in mm.sent if getattr(m, "type", "") == "cancel_order"} == {"b1", "s1"}
    asyncio.run(mm._on_session_event(_ev("TRADING_RESUMED", symbol="NFLX")))
    assert not mm.is_halted("NFLX")
    asyncio.run(mm._on_session_event(_ev("MARKET_HALT", level=1, duration=900)))
    assert mm.is_halted("AMD") and mm.is_halted("NFLX")


def test_message_budget_caps_requotes(mm):
    mm._tokens = tb.MSGS_PER_S
    taken = sum(mm._take(1) for _ in range(int(tb.MSGS_PER_S) * 3))
    assert taken == int(tb.MSGS_PER_S)                                            # the rest wait for refill
    assert not mm._take(1)
