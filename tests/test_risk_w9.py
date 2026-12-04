"""The risk layer wired into the real bot (team/trader_w9.py): each guard
fires on the actual order paths — primary strategy orders, link orders,
venue event trades, the IPO bid — and nothing reaches the (fake) socket.

Run:  PYTHONPATH=engine:. pytest tests/test_risk_w9.py -v
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from shared.messages import BookSnapshot, ErrorMsg, SessionEvent, Signal, TradeExecution
from trader import config

import team.trader_w9 as w9
from team.risk import PRIMARY, RiskLimits


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def _risk_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


def make_bot(n_venues=1, **limits):
    trader = w9.Week9Trader(RiskLimits(**limits))
    clk = Clock()
    trader.risk.clock = clk
    bot = w9.W9Bot(trader, [f"ws://localhost:{8766 + i}" for i in range(n_venues)])
    bot._ws = FakeWS()
    bot._session_open = True
    bot.auction = False
    bot.portfolio.cash = 200_000.0
    trader.books_ready = True
    trader.taker = 0.0005                                 # a cheap primary, so its paths are live
    bot._open_t = time.monotonic() - 1000
    bot.risk.on_connect(PRIMARY)
    for i, v in enumerate(bot.venues):
        v.ws = FakeWS()
        v.connected = True
        v.taker = 0.0007
        v.cash = 50_000.0
        bot.risk.on_event(v.name, "FEE_SCHEDULE", {"taker": 0.0007})
    return bot, clk


def quote(bot, sym, bid, ask, ref=None):
    bot.market._books[sym] = {"bids": [[bid, 10]], "asks": [[ask, 10]],
                              "mid": (bid + ask) / 2, "spread": ask - bid}
    bot._on_primary_snapshot(BookSnapshot(symbol=sym, bids=[[bid, 10]], asks=[[ask, 10]],
                                          mid_price=(bid + ask) / 2, spread=ask - bid,
                                          ref_price=ref or (bid + ask) / 2))
    for v in bot.venues:
        v.books[sym] = (bid, ask)                         # _QuoteBook: also feeds the risk layer


def orders(bot):
    return [m for m in bot._ws.sent if m.get("type") == "place_order"]


def place(bot, sym, side, qty, px):
    asyncio.run(bot._place_order(Signal(symbol=sym, side=side, quantity=qty, price=px)))


# ── limits on the primary strategy path ─────────────────────────────────────
def test_w9_primary_order_is_cut_to_the_position_limit_before_it_is_sent():
    bot, _ = make_bot(max_pos_shares=30, max_pos_usd=1e9)
    quote(bot, "NVDA", 49.95, 50.05)
    bot.portfolio.positions = {"NVDA": 20}
    place(bot, "NVDA", "buy", 25, 50.05)
    assert [o["quantity"] for o in orders(bot)] == [10]   # 20 + 10 = the cap
    bot.portfolio.positions = {"NVDA": 30}
    bot._tokens = 5
    place(bot, "NVDA", "buy", 25, 50.05)
    assert len(orders(bot)) == 1                          # at the cap: nothing on the wire


def test_w9_luld_collar_blocks_an_order_the_venue_would_reject():
    bot, _ = make_bot()
    asyncio.run(bot._on_session_event(SessionEvent(
        event="SESSION_OPEN", message="", data={"scenario": {"config": {"LULD_BAND_PCT": 0.08},
                                                             "position_limit": 1000}})))
    quote(bot, "AAPL", 99.95, 100.05, ref=100.0)
    place(bot, "AAPL", "buy", 5, 109.0)
    assert orders(bot) == []
    assert bot.risk.n_blocked.get("LULD collar") == 1


# ── halts through the on_event hook ─────────────────────────────────────────
def test_w9_halt_via_on_event_hook_no_orders_no_reject_storm_then_deliberate_reentry():
    bot, clk = make_bot()
    quote(bot, "AAPL", 99.95, 100.05)
    bot._owner.on_event("TRADING_HALT", "halted", {"symbol": "AAPL", "duration": 300})
    for _ in range(100):                                  # the strategy keeps asking
        bot._tokens = 5
        place(bot, "AAPL", "buy", 5, 100.05)
    assert orders(bot) == []                              # nothing sent, so nothing rejected
    bot._owner.on_event("TRADING_RESUMED", "resumed", {"symbol": "AAPL"})
    bot._tokens = 5
    place(bot, "AAPL", "buy", 6, 100.05)
    assert orders(bot) == []                              # not at the first tick
    clk.t += 5.0
    bot._tokens = 5
    place(bot, "AAPL", "buy", 6, 100.05)
    assert [o["quantity"] for o in orders(bot)] == [3]    # sane book, half size during the ramp


def test_w9_venue_halt_blocks_event_trades_on_that_venue_only():
    bot, _ = make_bot(n_venues=2)
    quote(bot, "MSFT", 399.9, 400.1)
    v0, v1 = bot.venues
    v0._on_event(SessionEvent(event="TRADING_HALT", message="", data={"symbol": "MSFT", "duration": 300}))
    v1.taker = 0.0009                                     # dearer than v0, but v0 is halted
    bot.risk.taker[v1.name] = 0.0009
    n = asyncio.run(bot.event_trade({"symbol": "MSFT", "pct": 0.04, "ramp_ticks": 15}))
    assert n == 1 and not v0.ws.sent and v1.ws.sent[0]["symbol"] == "MSFT"


# ── stops and the kill switch on the real paths ────────────────────────────
def test_w9_position_stop_flattens_the_venue_fill_through_the_risk_loop():
    bot, clk = make_bot(pos_stop_pct=0.03)
    v = bot.venues[0]
    quote(bot, "AAPL", 99.95, 100.05)
    v.positions = {"AAPL": 4}                             # the venue's grant
    v._on_fill(TradeExecution(trade_id="x1", aggressor="buy", buyer_id="t3", seller_id="mm", symbol="AAPL", price=100.0,
                              quantity=40, taker_id="t3", maker_id="mm", fee=2.8, maker_rebate=0.0))
    clk.t += 10
    quote(bot, "AAPL", 96.4, 96.5)                        # -3.5 % on our 40
    v._tokens = 5
    sent = asyncio.run(bot.risk_step())
    assert sent == 1
    o = v.ws.sent[-1]
    assert (o["side"], o["quantity"]) == ("sell", 40)     # our fills, never the grant's 4


def test_w9_kill_switch_stops_every_path():
    bot, _ = make_bot()
    v = bot.venues[0]
    quote(bot, "MSFT", 399.9, 400.1)
    bot.risk.kill("test", source="human")
    place(bot, "MSFT", "buy", 5, 400.1)                                   # strategy
    ok = asyncio.run(bot._send_primary_ioc("MSFT", "buy", 5, 399.9, "link"))   # link on primary
    n = asyncio.run(bot.event_trade({"symbol": "MSFT", "pct": 0.04}))     # venue event trade
    wish = bot._owner.on_ipo("VLTA", 30.0, 34.0, 3500, {})                # IPO bid
    assert orders(bot) == [] and not ok and n == 0 and not v.ws.sent and wish is None


def test_w9_human_kill_file_mid_session(tmp_path):
    bot, clk = make_bot()
    quote(bot, "MSFT", 399.9, 400.1)
    (tmp_path / "KILL_t3").touch()
    asyncio.run(bot.risk_step())
    assert bot.risk.killed and bot.risk.kill_source == "human"
    place(bot, "MSFT", "buy", 5, 400.1)
    assert orders(bot) == []
    (tmp_path / "KILL_t3").unlink()
    clk.t += 1.0
    asyncio.run(bot.risk_step())
    assert not bot.risk.killed


def test_w9_reject_storm_on_a_venue_trips_the_error_rate_kill():
    bot, _ = make_bot(reject_min=6, reject_rate=0.25)
    v = bot.venues[0]
    for _ in range(6):
        v._last_symbol = "AAPL"
        bot.risk.on_order_sent(v.name, "AAPL", "buy", 1, 100.0)
        v._on_reject(ErrorMsg(code="INVALID_PRICE", message="bad tick"))
    assert bot.risk.killed and "error rate" in bot.risk.kill_reason


def test_w9_primary_disconnect_kill_via_listen_hooks():
    bot, clk = make_bot(disconnect_kill_s=30)

    class Dead:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    bot._ws = Dead()
    asyncio.run(bot.listen())                             # the socket closes
    clk.t += 31
    bot.risk.tick()
    assert bot.risk.killed and bot.risk.kill_auto_clear


def test_w9_ipo_bid_is_clipped_by_the_notional_limit():
    bot, _ = make_bot(max_pos_usd=200.0)
    bot._owner._last_nw, bot._owner._last_cash = 300_000.0, 200_000.0
    wish = bot._owner.on_ipo("VLTA", 30.0, 34.0, 3500, {})
    assert wish == (6, 30.0)                              # $200 / $30 = 6 of the 10 we wanted
