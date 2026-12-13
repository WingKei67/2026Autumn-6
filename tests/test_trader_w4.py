"""Offline tests for team/trader_w4.py: Phase 1 requirements + the Oct 23 bugs."""
import asyncio
import json
import pathlib

import pytest
from shared.messages import (
    Leaderboard,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config

import team.trader_w4 as w4


class Market:
    def __init__(self, bid=100.0, ask=100.02, symbols=("AAPL",)):
        self.bid, self.ask, self._symbols = bid, ask, list(symbols)
        self._books = {s: {"bids": [[bid, 50]], "asks": [[ask, 50]]} for s in symbols}

    def symbols(self):
        return self._symbols

    def prices(self, symbol):
        return [self.mid_price(symbol)] * 20

    def mid_price(self, symbol):
        return (self.bid + self.ask) / 2

    def best_bid(self, symbol):
        return self.bid

    def best_ask(self, symbol):
        return self.ask


class Portfolio:
    def __init__(self, cash=150_000.0, positions=None):
        self.cash, self.positions = cash, dict(positions or {})

    def can_buy(self, symbol, qty, price):
        return self.cash >= qty * price

    def can_sell(self, symbol, qty):
        return self.positions.get(symbol, 0) >= qty

    def net_worth(self, market):
        return self.cash + 50_000.0


def run_ticks(trader, market, pf, n):
    out = []
    for _ in range(n):
        sig = trader.on_tick(market, pf)
        if sig is not None:
            out.append(sig)
    return out


# ── strategy ────────────────────────────────────────────────────────────────

def test_ipo_bid_is_reasoned_and_bounded():
    t = w4.Week4Trader()
    assert t.on_ipo("ORCA", 24.0, 28.0, 4000, {}) == (100, 27.0)
    assert t.on_ipo("ORCA", 28.0, 30.0, 4000, {}) is None      # range above our cap
    assert t.on_ipo("OTHER", 24.0, 28.0, 4000, {}) is None


def test_heartbeat_sends_one_buy_then_one_sell():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio()
    sigs = []
    for _ in range(3000):                                       # 300 logical seconds
        sig = t.on_tick(m, pf)
        if sig is None:
            continue
        sigs.append(sig)
        if sig.side == "buy":
            t.on_fill("buy", sig.symbol, 1, sig.price)
            pf.positions[sig.symbol] = 1
    assert [s.side for s in sigs] == ["buy", "sell"]           # Oct 23: 16 sells stacked
    assert [s.price for s in sigs] == [m.ask, m.bid]           # IOCs that cross, so they fill


def test_market_move_in_granted_inventory_does_not_trip_the_kill_switch():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio(positions={"AAPL": 400})
    pf.net_worth = lambda market: pf.cash + 400 * m.mid_price("AAPL")
    t.on_tick(m, pf)
    m.bid, m.ask = 80.0, 80.02                                  # -20 % on the core: not our P&L
    t.on_tick(m, pf)
    assert t.strategy_pnl(pf) == pytest.approx(0.0) and not t.halted


def test_strategy_loss_trips_the_kill_switch_and_stops_derisk_not_buybacks():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio(positions={"AAPL": 100})
    t.on_tick(m, pf)
    pf.cash -= 0.04 * t._start_nw                               # strategy lost 4 % of start
    t.on_tick(m, pf)
    assert t.halted
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    sigs = run_ticks(t, m, pf, 5)
    assert not [s for s in sigs if s.side == "sell"]            # core kept while halted
    p = t.plans["AAPL"]
    p.core_sold, p.state = 20, "restore"                        # core already sold before the halt
    assert t._step(p, m, pf, 0.0, True)[0].side == "buy"        # buying it back still allowed


def test_event_plan_fills_are_not_handed_to_the_quiet_exit():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio(positions={"AAPL": 10})
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    assert "AAPL" in t.plans
    t.on_fill("buy", "AAPL", 16, 95.0)
    assert "AAPL" not in t._entry                               # Oct 23: GOOGL dumped at trough


def test_small_events_are_skipped_by_the_fee_gate():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio()
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.01, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    assert t.plans == {}


def test_sell_requires_entry_plus_fees():
    t = w4.Week4Trader()
    assert not t._covers_fees(100.0, 100.5)                    # +0.5 % < 0.6 % round trip
    assert t._covers_fees(100.0, 100.7)


def test_decisions_use_the_logical_clock():
    t, m, pf = w4.Week4Trader(), Market(), Portfolio()
    run_ticks(t, m, pf, 10)
    assert t.now() == pytest.approx(10 * config.TICK_INTERVAL_SEC)


def test_preopen_resets_open_play_state():
    t = w4.Week4Trader()
    t._heartbeat_sent, t._n = True, 500
    t.on_event("SESSION_PREOPEN", "", {})
    assert (t._heartbeat_sent, t._n) == (False, 0)


# ── plumbing ────────────────────────────────────────────────────────────────

@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(config, "TEAM_ID", "me")
    b = w4.W4Bot(w4.Week4Trader())
    b.sent = []

    async def send(msg):
        b.sent.append(msg)

    b._send = send
    b._session_open = True
    b._resync = False
    return b


def trade(side, qty, price, fee=0.3, sym="AAPL"):
    me_buy = side == "buy"
    return TradeExecution(trade_id="t", symbol=sym, price=price, quantity=qty,
                          buyer_id="me" if me_buy else "x", seller_id="x" if me_buy else "me",
                          aggressor=side, fee=fee, taker_id="me")


def test_fills_drive_position_entry_and_realized(bot):
    bot._on_trade(trade("buy", 10, 100.0))
    bot._on_trade(trade("buy", 10, 110.0))
    bot._on_trade(trade("sell", 5, 120.0))
    assert bot.ledger.positions["AAPL"] == 15
    assert bot.ledger.avg_entry["AAPL"] == pytest.approx(105.0)
    assert bot.ledger.realized_pnl == pytest.approx(75.0)
    assert bot.ledger.fees == pytest.approx(0.9)
    assert bot.portfolio.positions["AAPL"] == 15                # SDK view patched at once


def test_reconcile_at_close_ok_and_mismatch(bot):
    bot._on_trade(trade("buy", 10, 100.0, fee=0.0))
    row = {"team_id": "me", "cash": bot.ledger.cash, "positions": {"AAPL": 10},
           "realized_pnl": 0.0, "avg_cost": {"AAPL": 100.0}, "total_fees_paid": 0.0,
           "unrealized_pnl": 20.0, "unrealized_by_sym": {"AAPL": 20.0}}
    assert bot.reconcile_close(row) == []
    assert bot.reconcile_close({**row, "positions": {"AAPL": 9}})   # a mismatch is reported


def test_resync_adopts_the_exchange_after_reconnect(bot):
    bot._resync = True
    bot._on_portfolio(PortfolioUpdate(team_id="me", cash=1000.0, positions={"AAPL": 3},
                                      realized_pnl=5.0, unrealized_pnl=0.0,
                                      total_fees_paid=0.0, net_worth=1300.0))
    assert (bot.ledger.cash, bot.ledger.positions) == (1000.0, {"AAPL": 3})
    assert bot._resync is False


def test_ipo_allocation_booked_at_the_offer(bot):
    asyncio.run(bot._on_session_event(SessionEvent(
        event="IPO_PRICED", message="", data={"symbol": "ORCA", "offer_price": 26.0})))
    bot._book_non_trade({"ORCA": 100})
    assert bot.ledger.positions["ORCA"] == 100
    assert bot.ledger.avg_entry["ORCA"] == 26.0
    assert bot.ledger.cash == -2600.0


def test_orders_are_typed_ioc_and_sells_capped(bot):
    bot.portfolio.positions = {"AAPL": 4}
    asyncio.run(bot._place_order(w4.Signal(symbol="AAPL", side="sell", quantity=10, price=99.0)))
    (msg,) = bot.sent
    assert isinstance(msg, PlaceOrder) and msg.order_type == "ioc" and msg.quantity == 4


def test_nothing_sent_in_auction_or_after_reject_limit(bot):
    sig = w4.Signal(symbol="AAPL", side="buy", quantity=1, price=99.0)
    bot.auction = True
    asyncio.run(bot._place_order(sig))
    bot.auction, bot.rejects = False, w4.MAX_REJECTS
    asyncio.run(bot._place_order(sig))
    assert bot.sent == []


def test_close_does_not_flatten(bot):
    bot.portfolio.positions = {"AAPL": 5}
    asyncio.run(bot.flatten_all_positions())
    assert bot.sent == []


def test_backoff_doubles_and_caps():
    d, seen = w4.BACKOFF_MIN_S, []
    for _ in range(8):
        seen.append(d)
        d = w4.next_backoff(d)
    assert seen[:4] == [1.0, 2.0, 4.0, 8.0] and max(seen) == w4.BACKOFF_MAX_S


def test_leaderboard_row_triggers_close_reconcile(bot):
    bot._closing = True
    bot._on_leaderboard(Leaderboard(tick=1, traders=[{"team_id": "me", "cash": 0.0,
                                                      "positions": {}}],
                                    brokers=[], exchange_fees=0.0))
    assert bot._closing is False


# ── tape ────────────────────────────────────────────────────────────────────

def test_tape_records_frames_and_orders_in_replay_format(bot, tmp_path):
    bot.tape = w4.Tape(tmp_path / "live.jsonl")
    book = ('{"type":"book_snapshot","symbol":"AAPL","bids":[[100.0,5]],'
            '"asks":[[100.02,5]],"mid_price":100.01,"spread":0.02}')

    class WS:
        def __aiter__(self):
            async def gen():
                for raw in (book, '{"type":"order_cancel","order_id":"x"}', "not json"):
                    yield raw
            return gen()

    bot._ws = WS()
    asyncio.run(bot.listen())
    asyncio.run(bot._place_order(w4.Signal(symbol="AAPL", side="buy", quantity=2, price=100.02)))
    bot.tape.close()
    recs = [json.loads(line) for line in (tmp_path / "live.jsonl").read_text().splitlines()]
    assert [r["msg"]["type"] for r in recs] == ["book_snapshot", "order_cancel", "place_order"]
    assert all(isinstance(r["ts"], float) for r in recs)
    assert recs[-1]["out"] is True and "out" not in recs[0]       # replay skips our own orders
    assert bot.market.best_bid("AAPL") == 100.0                    # still dispatched as before


def test_tape_is_off_by_env_and_not_opened_by_the_constructor(bot, monkeypatch):
    assert bot.tape is None
    monkeypatch.setenv("TAPE", "0")
    assert w4.Tape.open_default("me") is None


def test_markout_splits_fees_slippage_and_markout(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "markout", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "markout.py")
    mo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mo)

    def book(ts, bid, ask):
        return {"ts": ts, "msg": {"type": "book_snapshot", "symbol": "AAPL",
                                  "bids": [[bid, 5]] if bid else [], "asks": [[ask, 5]] if ask else []}}
    lines = [book(0.0, 99.9, 100.1),
             {"ts": 0.5, "msg": {"type": "session_event", "event": "CALENDAR_EVENT",
                                 "data": {"kind": "earnings", "pct": 0.05}}},
             book(0.9, 100.0, None),                   # one-sided: not a quote
             {"ts": 1.0, "msg": {"type": "trade_execution", "symbol": "AAPL", "price": 100.1,
                                 "quantity": 10, "buyer_id": "me", "seller_id": "x",
                                 "aggressor": "buy", "fee": 1.5, "taker_id": "me", "maker_id": "x"}},
             book(2.0, 100.9, 101.1),
             book(70.0, 98.9, 99.1)]
    path = tmp_path / "tape.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    rows = mo.markout(*mo.load(path, "me"), window=60.0)
    (r,) = rows.to_dict("records")
    assert r["window"] == "event earnings +5.0%"
    assert r["mid"] == pytest.approx(100.0)                     # prevailing two-sided quote
    assert r["slip"] == pytest.approx(1.0) and r["fee"] == 1.5  # paid half the spread on 10
    assert r["mo1"] == pytest.approx(9.0)                       # 101.0 at t+1
    assert r["mo60"] == pytest.approx(-11.0)                    # 99.0 by t+60
