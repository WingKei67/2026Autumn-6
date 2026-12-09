"""HW 9 — regression tests behind docs/RUNBOOK.md: one per live failure.

Failure 1  "my bot disconnected"          (RUNBOOK §1)
Failure 2  "the book disappeared / the price went stale"   (RUNBOOK §2)

Each test reproduces the failure offline and pins the behaviour the
run-book promises. No network: the websocket is a RecordingWS that drops.

Run:  PYTHONPATH=engine:. pytest tests/test_runbook.py -v
"""
from __future__ import annotations

import pytest
import websockets
from fakes import FakeClock, FakeMarket, FakePortfolio, RecordingWS, live_bot
from shared.messages import Signal
from trader import config

import team.trader_w4 as w4
from team.kill_switch import GuardLimits, RiskGuard
from team.risk import PRIMARY
from team.trader_shipped import ShippedTrader


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


@pytest.fixture
def clock():
    return FakeClock()


# ── 1. "my bot disconnected" ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_runbook_1_disconnect_kills_after_30s_and_clears_when_stable(clock):
    owner = ShippedTrader()
    bot = live_bot(owner, clock=clock)
    lim = bot.risk.limits
    drop = websockets.exceptions.ConnectionClosedError(None, None)
    bot._ws = RecordingWS(frames=[], error=drop)

    with pytest.raises(websockets.exceptions.ConnectionClosed):
        await bot.listen()                                    # the feed drops mid-session
    assert bot.risk.connected[PRIMARY] is False

    clock.advance(lim.disconnect_kill_s - 1)                  # a short blip: no kill
    bot.risk.tick()
    assert not bot.risk.killed
    clock.advance(2)                                          # down past disconnect_kill_s
    bot.risk.tick()
    assert bot.risk.killed and bot.risk.kill_auto_clear
    assert "disconnected" in bot.risk.kill_reason
    # while killed, no order that adds risk leaves any path
    assert not await bot._send_primary_ioc("AAPL", "buy", 5, 300.05, "test")

    bot.risk.on_connect(PRIMARY)                              # back ...
    clock.advance(lim.stable_s - 1)
    bot.risk.tick()
    assert bot.risk.killed                                    # ... but not stable yet
    clock.advance(2)
    bot.risk.tick()
    assert not bot.risk.killed                                # stable: the connectivity kill clears


def test_runbook_1_after_a_reconnect_no_order_until_books_resync():
    owner = ShippedTrader()
    mkt, pf = FakeMarket.two_sided(AAPL=200.0, MSFT=400.0), FakePortfolio()
    owner.books_ready = False                                 # what _run_forever sets on every connect
    assert all(owner.on_tick(mkt, pf) is None for _ in range(100))
    owner.books_ready = True                                  # _sync() has the exchange's books
    assert any(owner.on_tick(mkt, pf) is not None for _ in range(100))   # the heartbeat goes out


def test_runbook_1_a_guard_trip_survives_the_reconnect():
    """A reconnect must not re-arm a tripped daily-loss stop."""
    owner = ShippedTrader(guard=RiskGuard(GuardLimits(max_daily_loss_usd=100.0)))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(cash=10_000.0, positions={"AAPL": 10})
    owner.on_tick(mkt, pf)
    mkt.set("AAPL", 185.0, 185.1)                             # -$150
    sig = owner.on_tick(mkt, pf)
    assert owner.guard.tripped and sig.side == "sell"
    pf.fill("AAPL", "sell", 10, 185.0)
    owner.books_ready = False                                 # disconnect ...
    owner.books_ready = True                                  # ... reconnect and resync
    mkt.set("AAPL", 210.0, 210.1)
    assert [owner.on_tick(mkt, pf) for _ in range(50)] == [None] * 50


@pytest.mark.parametrize("delay,want", [(1.0, 2.0), (8.0, 16.0), (16.0, 30.0), (30.0, 30.0)])
def test_runbook_1_reconnect_backoff_doubles_and_caps(delay, want):
    assert w4.next_backoff(delay) == want == min(2 * delay, w4.BACKOFF_MAX_S)


# ── 2. "the book disappeared / the price went stale" ────────────────────────
class _Buyer(ShippedTrader):
    """The shipped trader with a strategy that always wants 5 AAPL."""

    def strategy(self, market, portfolio):
        ask = market.best_ask("AAPL")
        return Signal(symbol="AAPL", side="buy", quantity=5, price=ask) if ask is not None else \
            Signal(symbol="AAPL", side="buy", quantity=5, price=float("nan"))


def test_runbook_2_book_disappears_then_returns(clock):
    t = _Buyer(guard=RiskGuard(GuardLimits(), clock=clock))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(positions={"AAPL": 10})
    assert t.on_tick(mkt, pf) is not None                     # a normal tick trades
    mkt.drop("AAPL")                                          # the book is gone from the feed
    for _ in range(20):
        clock.advance(1)
        assert t.on_tick(mkt, pf) is None                     # no blind order, no exception
    assert not t.guard.tripped                                # and no false loss on the held 10
    assert t.guard.equity(pf) == pytest.approx(pf.cash + 10 * 200.0)
    mkt.set("AAPL", 201.0, 201.1)                             # the book comes back, a fresh price
    assert t.on_tick(mkt, pf).quantity == 5


@pytest.mark.parametrize("bid,ask", [(float("nan"), float("nan")), (0.0, 0.0), (None, 200.1), (199.9, None)],
                         ids=["nan", "zero", "ask-only", "bid-only"])
def test_runbook_2_bad_quotes_send_nothing(bid, ask):
    t = _Buyer()
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(positions={"AAPL": 10})
    assert t.on_tick(mkt, pf) is not None
    mkt.set("AAPL", bid, ask)
    assert t.on_tick(mkt, pf) is None                         # no new risk without a two-sided book
    assert t.guard.mark("AAPL") == pytest.approx(200.0)       # the last good mark stands
    assert not t.guard.tripped


def test_runbook_2_closing_is_still_allowed_on_a_one_sided_book():
    class Seller(ShippedTrader):
        def strategy(self, market, portfolio):
            return Signal(symbol="AAPL", side="sell", quantity=10, price=199.9)
    t = Seller()
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio(positions={"AAPL": 10})
    t.on_tick(mkt, pf)
    mkt.set("AAPL", 199.9, None)                              # the asks vanished
    assert t.on_tick(mkt, pf).quantity == 10                  # getting out is never blocked


def test_runbook_2_stale_price_blocks_new_risk_until_it_moves(clock):
    lim = GuardLimits(stale_s=30.0)
    t = _Buyer(guard=RiskGuard(lim, clock=clock))
    mkt, pf = FakeMarket.two_sided(AAPL=200.0), FakePortfolio()
    assert t.on_tick(mkt, pf) is not None
    for _ in range(int(lim.stale_s)):                         # the feed keeps sending the same quote
        clock.advance(1)
        t.on_tick(mkt, pf)
    clock.advance(1)
    assert t.on_tick(mkt, pf) is None and t.guard.stats["stale"] >= 1
    mkt.set("AAPL", 200.5, 200.6)                             # it moves: fresh again
    assert t.on_tick(mkt, pf) is not None


@pytest.mark.parametrize("asks,want", [([[300.05, 40]], 1), ([], 0)], ids=["two-sided", "asks-gone"])
def test_runbook_2_live_tell_overlay_needs_a_two_sided_book(asks, want, monkeypatch):
    """Live: the tell overlay prices off the primary touch. With the asks gone
    it sends nothing (and does not crash); with both sides it trades."""
    import asyncio
    import time

    from shared.messages import BookSnapshot, TradeExecution
    owner = ShippedTrader()
    owner.taker = 0.0001
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot = live_bot(owner)
    bot.market.update_book(BookSnapshot(symbol="AAPL", bids=[[299.95, 40]], asks=asks,
                                        mid_price=300.0, spread=0.1 if asks else 0.0, ref_price=300.0))
    bot._on_trade(TradeExecution(trade_id="d", symbol="AAPL", price=300.0, quantity=3,
                                 buyer_id="house_desk", seller_id="mm", aggressor="buy", fee=0.0,
                                 taker_id="house_desk", maker_id="mm"))
    asyncio.run(bot.finale_step(time.monotonic() + 0.3))
    assert len([o for o in bot._ws.orders() if o["side"] == "buy"]) == want


def test_runbook_1_a_guard_trip_survives_a_process_restart(tmp_path):
    """Live, the trip is written to the risk layer's kill file: a restarted
    process (a fresh trader) reads it and stays stopped until a human deletes it."""
    first = ShippedTrader(guard_limits=GuardLimits(max_daily_loss_usd=100.0), persist_trip=True)
    first.guard.trip("daily loss $150.00 >= $100.00")
    kill_file = tmp_path / "KILL_t3"
    assert kill_file.exists() and "flatten" in kill_file.read_text()

    restarted = ShippedTrader()                               # the same seat, a new process
    restarted.risk.tick()                                     # its first risk tick reads the file
    assert restarted.risk.killed and restarted.risk.kill_flatten
    mkt, pf = FakeMarket.two_sided(AAPL=200.0, MSFT=400.0), FakePortfolio()
    assert [restarted.on_tick(mkt, pf) for _ in range(100)] == [None] * 100   # past the heartbeat

    kill_file.unlink()                                        # a human decides to trade again
    restarted.risk._kill_file_t = float("-inf")
    restarted.risk.tick()
    assert not restarted.risk.killed


def test_offline_runs_never_write_the_live_kill_file(tmp_path):
    t = ShippedTrader()                                       # persist_trip defaults to False
    t.guard.trip("offline test")
    assert t.risk.killed and not (tmp_path / "KILL_t3").exists()
