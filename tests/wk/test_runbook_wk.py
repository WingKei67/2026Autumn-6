"""HW 9, seat 6_rings_trader_1: the regression tests behind docs/wk/RUNBOOK_wk.md, one block per failure.

Failure A  "my bot disconnected"                              (RUNBOOK_wk.md, A)
Failure B  "the book disappeared / the price went stale"      (RUNBOOK_wk.md, B)

Each test reproduces the failure offline against trader_1's real code (team/trader_finale_wk.py on Yiran Shao's
week-7..10 plumbing and team/risk.py) and pins what the run-book promises. No network: the websocket is a recorder
that drops, the clock is injected.

Run:  PYTHONPATH=engine:. python -m pytest tests/wk/test_runbook_wk.py -v
"""
from __future__ import annotations

import asyncio
import json
import random
from collections import deque

import pytest
import websockets
from fakes import FakeClock, FakeMarket, FakePortfolio, RecordingWS
from shared.messages import Signal
from trader import config

import team.trader_finale_wk as tf
import team.trader_w7 as w7
from team.decision_log import DecisionLog
from team.finale_wk import DESK_ID
from team.kill_switch import GuardLimits, RiskGuard
from team.risk import PRIMARY, RiskLimits
from team.trader_shipped_wk import ShippedFinaleTraderWK

SEAT = "seat1_runbook"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", SEAT)


@pytest.fixture
def clock():
    return FakeClock()


class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def orders(self):
        return [o for o in self.sent if o.get("type") == "place_order"]


def live(owner, clock=None):
    owner.dlog = DecisionLog(None, tick=lambda: owner._n)
    b = tf.FinaleBot(owner, [])
    if clock is not None:
        b.risk.clock = clock
    b._pending_news = deque()
    b._ws = _WS()
    b._session_open, b.auction = True, False
    b.portfolio.cash = 150_000.0
    owner.books_ready = True
    b._resync = False
    b.risk.on_connect(PRIMARY)
    b.risk.set_start_nw(150_000.0)
    return b


def book(sym, bid, ask):
    return json.dumps({"type": "book_snapshot", "symbol": sym, "bids": [[bid, 50]] if bid else [],
                       "asks": [[ask, 50]] if ask else [], "mid_price": ((bid or 0) + (ask or 0)) / 2,
                       "spread": 0.2, "ref_price": 200.0, "asset_type": "equity"})


def tell(sym, qty=3, i=0):
    return json.dumps({"type": "trade_execution", "trade_id": f"t{i}", "symbol": sym, "price": 200.0,
                       "quantity": qty, "buyer_id": DESK_ID, "seller_id": "mm", "aggressor": "buy", "fee": 0.0})


async def tell_and_step(b, sym="AAPL"):
    await b.handle_frame(tell(sym))
    await asyncio.sleep(0.3)                                           # the desk's print group closes
    return await b.finale_step()


# ── A. "my bot disconnected" ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_runbook_A_primary_drop_kills_after_30s_blocks_orders_and_clears_when_stable(clock):
    b = live(ShippedFinaleTraderWK(), clock)
    lim = b.risk.limits
    b._ws = RecordingWS(frames=[book("AAPL", 199.9, 200.1)],
                        error=websockets.exceptions.ConnectionClosedError(None, None))
    with pytest.raises(websockets.exceptions.ConnectionClosed):
        await b.listen()                                               # the feed drops mid-session
    assert b.risk.connected[PRIMARY] is False
    clock.advance(lim.disconnect_kill_s - 1)
    b.risk.tick()
    assert not b.risk.killed                                           # a blip is not a kill
    clock.advance(2)
    b.risk.tick()
    assert b.risk.killed and b.risk.kill_auto_clear and "disconnected" in b.risk.kill_reason
    b._ws = _WS()
    assert await tell_and_step(b) == 0 and b._ws.orders() == []        # no order while the link is down
    b.risk.on_connect(PRIMARY)
    clock.advance(lim.stable_s - 1)
    b.risk.tick()
    assert b.risk.killed                                               # back, not yet stable
    clock.advance(2)
    b.risk.tick()
    assert not b.risk.killed                                           # stable for 30 s: the kill clears


@pytest.mark.asyncio
async def test_runbook_A_reconnect_waits_double_to_30s_with_jitter(monkeypatch):
    b = live(ShippedFinaleTraderWK())
    b._ws = None
    waits, real_sleep = [], asyncio.sleep

    async def refused():
        raise OSError("connection refused")

    class Stop(Exception):
        pass

    async def fake_sleep(s, *a, **k):
        if s > 0.05:                                                   # the reconnect wait (not a test yield)
            waits.append(s)
            if len(waits) == 8:
                raise Stop
        await real_sleep(0)
    monkeypatch.setattr(b, "connect", refused)
    monkeypatch.setattr(w7.asyncio, "sleep", fake_sleep)
    random.seed(7)
    with pytest.raises(Stop):
        await b._run_forever()
    caps = [1, 2, 4, 8, 16, 30, 30, 30]                                # BACKOFF_MIN_S doubling, BACKOFF_MAX_S cap
    assert all(0.5 * c <= w <= c for w, c in zip(waits, caps, strict=True))
    assert len({round(w / c, 6) for w, c in zip(waits, caps, strict=True)}) > 1  # jittered, not a fixed fraction


@pytest.mark.asyncio
async def test_runbook_A_after_a_reconnect_no_order_until_the_exchange_books_are_adopted():
    owner = ShippedFinaleTraderWK()
    b = live(owner)
    await b.handle_frame(book("AAPL", 199.9, 200.1))
    owner.books_ready, b._resync = False, True                         # what _run_forever sets on every connect
    assert owner.on_tick(FakeMarket.two_sided(AAPL=200.0), FakePortfolio()) is None
    assert await tell_and_step(b) == 0 and b.fin["not_ready"] == 1     # the desk path waits too
    pu = {"type": "portfolio_update", "team_id": SEAT, "cash": 149_800.0, "positions": {"AAPL": 1},
          "realized_pnl": 0.0, "unrealized_pnl": 0.0, "total_fees_paid": 0.02, "net_worth": 150_000.0}
    await b.handle_frame(json.dumps(pu))                               # the exchange's books
    assert owner.books_ready and b.portfolio.positions == {"AAPL": 1} and b.portfolio.cash == 149_800.0
    assert await tell_and_step(b) == 1                                 # reconciled: orders resume


def test_runbook_A_a_drop_forgets_in_flight_orders_on_that_venue_only():
    r = tf.FinaleRiskManager(RiskLimits(), team_id=SEAT)
    r.on_order_sent(PRIMARY, "AAPL", "buy", 5, 200.0)
    r.on_order_sent("feed-8773", "AAPL", "buy", 5, 180.0)
    r.on_disconnect("feed-8773")                                       # an IOC cannot outlive its socket
    assert [(e[1], e[2]) for e in r.in_flight] == [(PRIMARY, "AAPL")]


def test_runbook_A_flapping_primary_kills_even_if_each_drop_is_short(clock):
    r = tf.FinaleRiskManager(RiskLimits(), team_id=SEAT, clock=clock)
    for _ in range(r.limits.flap_count):
        r.on_connect(PRIMARY)
        clock.advance(5)
        r.on_disconnect(PRIMARY)
    assert r.killed and "flapping" in r.kill_reason


def test_runbook_A_an_automatic_trip_survives_the_reconnect_and_a_restart(clock):
    owner = ShippedFinaleTraderWK(persist_trip=True)
    b = live(owner, clock)
    owner.guard.trip("daily loss $5,000.00 >= $5,000.00")
    b.risk.on_disconnect(PRIMARY)
    b.risk.on_connect(PRIMARY)
    clock.advance(b.risk.limits.stable_s + 1)
    b.risk.tick()
    assert b.risk.killed and b.risk.kill_source == "guard"             # stable link does not re-arm it
    restarted = ShippedFinaleTraderWK()
    restarted.risk.tick()
    assert restarted.risk.killed                                       # the kill file holds it across a restart


# ── B. "the book disappeared / the price went stale" ───────────────────────
@pytest.mark.asyncio
async def test_runbook_B_empty_book_refuses_the_tell_then_a_fresh_snapshot_recovers():
    b = live(ShippedFinaleTraderWK())
    await b.handle_frame(book("AAPL", None, None))                     # the book is gone
    assert await tell_and_step(b) == 0 and b.fin["no_quote"] == 1
    await b.handle_frame(book("AAPL", 199.9, 200.1))                   # a fresh two-sided snapshot
    assert await tell_and_step(b) == 1
    assert [(o["side"], o["price"], o["quantity"]) for o in b._ws.orders()] == [("buy", 199.9, 1)]


@pytest.mark.asyncio
async def test_runbook_B_stale_book_refuses_the_tell_then_a_fresh_snapshot_recovers():
    b = live(ShippedFinaleTraderWK())
    await b.handle_frame(book("AAPL", 199.9, 200.1))
    b.book_t["AAPL"] -= tf.BOOK_STALE_S + 1                            # the feed for AAPL stopped 11 s ago
    assert await tell_and_step(b) == 0 and b.fin["stale"] == 1
    await b.handle_frame(book("AAPL", 199.9, 200.1))
    assert await tell_and_step(b) == 1


def test_runbook_B_secondary_venue_without_its_own_fresh_mark_fails_closed_then_recovers(clock):
    """Dec 6, 12:12: orders priced off the wrong reference were rejected (PRICE_BAND) until the reject-rate
    check killed the bot. Since 3c1927e a secondary-venue order needs that venue's own mark, at most 5 s old."""
    r = tf.FinaleRiskManager(RiskLimits(), team_id=SEAT, clock=clock)
    r.on_quote("feed-8773", "AAPL", 179.9, 180.1, None)
    assert r.check("feed-8773", "AAPL", "buy", 1, 180.1, {}).reason == "no fresh venue reference"
    r.set_venue_ref("feed-8773", "AAPL", 180.0)
    assert r.check("feed-8773", "AAPL", "buy", 1, 180.1, {}).ok
    clock.advance(r.VENUE_REF_MAX_AGE_S + 0.1)                          # the venue's mark goes stale
    assert r.check("feed-8773", "AAPL", "buy", 1, 180.1, {}).reason == "no fresh venue reference"
    r.set_venue_ref("feed-8773", "AAPL", 180.2)                         # a fresh snapshot
    assert r.check("feed-8773", "AAPL", "buy", 1, 180.3, {}).ok


def test_runbook_B_on_tick_adds_no_risk_on_a_vanished_or_frozen_price(clock):
    class Wants(ShippedFinaleTraderWK):
        def strategy(self, m, p):                                       # stand-in signal source (guard test)
            return Signal(symbol="AAPL", side="buy", quantity=5, price=200.05)
    s = Wants(guard=RiskGuard(GuardLimits(stale_s=60.0), clock=clock))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio()
    assert s.on_tick(mkt, pf) is not None
    mkt.drop("AAPL")                                                    # the book disappears
    assert s.on_tick(mkt, pf) is None and s.guard.stats["no_book"] == 1
    mkt.set("AAPL", 199.95, 200.05)                                     # back, but the same mid ...
    clock.advance(61)                                                   # ... for over a minute: frozen
    assert s.on_tick(mkt, pf) is None and s.guard.stats["stale"] == 1
    mkt.set("AAPL", 199.97, 200.07)                                     # a fresh, moving price
    assert s.on_tick(mkt, pf) is not None
    assert not s.guard.tripped                                          # no false loss from any of it
