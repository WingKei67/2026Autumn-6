"""Offline tests for team/trader_w7.py: week 6's tests (on week 6's behaviour where w7
changed a default: FLAT_CORE off, the message bucket opened) + the week 7 features."""
import asyncio
import json
import pathlib

import pytest
from shared.messages import (
    ErrorMsg,
    IPOSubscribe,
    Leaderboard,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config

import team.trader_w7 as w6


@pytest.fixture(autouse=True)
def _week6_defaults(monkeypatch):
    """The inherited tests describe week 6's book: keep the granted inventory."""
    monkeypatch.setattr(w6.Week7Trader, "FLAT_CORE", False)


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

def test_ipo_bids_every_deal_small_at_the_bottom_of_the_range_within_the_caps():
    t, m = w6.Week7Trader(), Market()
    t.position_limit = 1000                                     # week 6: seat cap 1000 / 4 = 250
    assert t.on_ipo("VLTA", 36.0, 40.0, 5000, {}) == (50, 36.0)    # before any tick: IPO_MAX_QTY
    t.on_tick(m, Portfolio(cash=150_000.0))                     # net worth 200k (the fake adds 50k)
    assert t.on_ipo("VLTA", 36.0, 40.0, 5000, {}) == (50, 36.0)    # IPO_MAX_QTY binds
    assert t.on_ipo("VLTA", 3600.0, 4000.0, 5000, {}) == (5, 3600.0)  # 10 % of net worth binds
    assert t.on_ipo("VLTA", 36.0, 40.0, 20, {}) == (20, 36.0)       # the deal size binds
    t.on_tick(m, Portfolio(cash=1_720.0))
    assert t.on_ipo("VLTA", 36.0, 40.0, 5000, {}) == (20, 36.0)     # cash above the floor binds
    t.on_tick(m, Portfolio(cash=150_000.0, positions={"VLTA": 250}))
    assert t.on_ipo("VLTA", 36.0, 40.0, 5000, {}) is None           # already at the cap
    assert t.on_ipo("VLTA", 40.0, 36.0, 5000, {}) is None           # a malformed range


def test_ipo_symbols_stay_out_of_event_plans_and_keep_their_offer_price():
    t, m = w6.Week7Trader(), Market(symbols=("AAPL", "VLTA"))
    t.on_tick(m, Portfolio())
    t.on_event("IPO_PRICED", "", {"symbol": "VLTA", "offer_price": 38.5})
    assert t._ipo_px["VLTA"] == 38.5 and "VLTA" in t._ipo_symbols
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL", "VLTA"]})
    assert set(t.plans) == {"AAPL"}


def test_heartbeat_sends_one_buy_then_one_sell():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    sigs = []
    for _ in range(3000):                                       # 300 logical seconds
        sig = t.on_tick(m, pf)
        if sig is None:
            continue
        sigs.append(sig)
        t.on_fill(sig.side, sig.symbol, 1, sig.price)
        pf.positions[sig.symbol] = 1 if sig.side == "buy" else 0
    assert [s.side for s in sigs] == ["buy", "sell"]           # Oct 23: 16 sells stacked
    assert [s.price for s in sigs] == [m.ask, m.bid]           # IOCs that cross, so they fill


def test_market_move_in_granted_inventory_does_not_trip_the_kill_switch():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 400})
    pf.net_worth = lambda market: pf.cash + 400 * m.mid_price("AAPL")
    t.on_tick(m, pf)
    m.bid, m.ask = 80.0, 80.02                                  # -20 % on the core: not our P&L
    t.on_tick(m, pf)
    assert t.strategy_pnl(pf) == pytest.approx(0.0) and not t.halted


def test_strategy_loss_trips_the_kill_switch_and_stops_derisk_not_buybacks():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 100})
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
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 10})
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    assert "AAPL" in t.plans
    t.on_fill("buy", "AAPL", 16, 95.0)
    assert "AAPL" not in t._entry                               # Oct 23: GOOGL dumped at trough


def test_small_events_are_skipped_by_the_fee_gate():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.01, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    assert t.plans == {}


def test_sell_requires_entry_plus_fees():
    t = w6.Week7Trader()
    assert not t._covers_fees(100.0, 100.5)                    # +0.5 % < 0.6 % round trip
    assert t._covers_fees(100.0, 100.7)


def test_decisions_use_the_logical_clock():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    run_ticks(t, m, pf, 10)
    assert t.now() == pytest.approx(10 * config.TICK_INTERVAL_SEC)


def test_preopen_resets_open_play_state():
    t = w6.Week7Trader()
    t._heartbeat_sent, t._n = True, 500
    t.on_event("SESSION_PREOPEN", "", {})
    assert (t._heartbeat_sent, t._n) == (False, 0)


# ── plumbing ────────────────────────────────────────────────────────────────

@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(config, "TEAM_ID", "me")
    b = w6.W7Bot(w6.Week7Trader())
    b.sent = []
    monkeypatch.setattr(w6, "ORDER_BURST", 1e9)                  # the bucket has its own tests
    b._tokens = b._rate = 1e9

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
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="sell", quantity=10, price=99.0)))
    (msg,) = bot.sent
    assert isinstance(msg, PlaceOrder) and msg.order_type == "ioc" and msg.quantity == 4


def test_nothing_sent_in_auction_or_after_reject_limit(bot):
    sig = w6.Signal(symbol="AAPL", side="buy", quantity=1, price=99.0)
    bot.auction = True
    asyncio.run(bot._place_order(sig))
    bot.auction = False
    for _ in range(w6.MAX_REJECTS):
        bot._on_reject(ErrorMsg(code="INVALID_PRICE", message="x"))
    asyncio.run(bot._place_order(sig))
    assert bot.sent == []
    bot._recent_rejects.clear()                                 # the window rolls on
    asyncio.run(bot._place_order(sig))
    assert len(bot.sent) == 1


def test_close_does_not_flatten(bot):
    bot.portfolio.positions = {"AAPL": 5}
    asyncio.run(bot.flatten_all_positions())
    assert bot.sent == []


def test_backoff_doubles_and_caps():
    d, seen = w6.BACKOFF_MIN_S, []
    for _ in range(8):
        seen.append(d)
        d = w6.next_backoff(d)
    assert seen[:4] == [1.0, 2.0, 4.0, 8.0] and max(seen) == w6.BACKOFF_MAX_S


def test_leaderboard_row_triggers_close_reconcile(bot):
    bot._closing = True
    bot._on_leaderboard(Leaderboard(tick=1, traders=[{"team_id": "me", "cash": 0.0,
                                                      "positions": {}}],
                                    brokers=[], exchange_fees=0.0))
    assert bot._closing is False


# ── tape ────────────────────────────────────────────────────────────────────

def test_tape_records_frames_and_orders_in_replay_format(bot, tmp_path):
    bot.tape = w6.Tape(tmp_path / "live.jsonl")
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
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="buy", quantity=2, price=100.02)))
    bot.tape.close()
    recs = [json.loads(line) for line in (tmp_path / "live.jsonl").read_text().splitlines()]
    assert [r["msg"]["type"] for r in recs] == ["book_snapshot", "order_cancel", "place_order"]
    assert all(isinstance(r["ts"], float) for r in recs)
    assert recs[-1]["out"] is True and "out" not in recs[0]       # replay skips our own orders
    assert bot.market.best_bid("AAPL") == 100.0                    # still dispatched as before


def test_tape_is_off_by_env_and_not_opened_by_the_constructor(bot, monkeypatch):
    assert bot.tape is None
    monkeypatch.setenv("TAPE", "0")
    assert w6.Tape.open_default("me") is None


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


# ── week 5: halts, position limit, no margin ────────────────────────────────

def test_halt_pauses_the_plan_and_trading_resumes_after():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 100})
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.08, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    t.on_event("TRADING_HALT", "", {"symbol": "AAPL", "duration": 300})
    age0 = t.now() - t.plans["AAPL"].t0
    assert run_ticks(t, m, pf, 200) == []                       # 20 s halted: nothing sent
    assert t.now() - t.plans["AAPL"].t0 == pytest.approx(age0)  # plan clock paused
    t.on_event("TRADING_RESUMED", "", {"symbol": "AAPL"})
    sigs = run_ticks(t, m, pf, 3)
    assert sigs and sigs[0].side == "sell"                      # derisk picks up where it was


def test_market_halt_and_missed_resume_lapse_at_the_deadline():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    t.on_event("MARKET_HALT", "", {"level": 1, "duration": 2})
    assert not t.tradeable("AAPL")
    run_ticks(t, m, pf, int(3.5 / config.TICK_INTERVAL_SEC))   # duration + 1 s grace
    assert t.tradeable("AAPL")


def test_halt_rejects_do_not_count_and_mark_the_symbol(bot):
    sig = w6.Signal(symbol="AAPL", side="buy", quantity=1, price=99.0)
    asyncio.run(bot._place_order(sig))
    for _ in range(20):
        bot._on_reject(ErrorMsg(code="SYMBOL_HALTED", message="AAPL trading is halted. Resume in 30s"))
    assert bot.rejects == 0 and not bot._rejects_paused()
    assert not bot._owner.tradeable("AAPL") and bot._owner.tradeable("MSFT")
    asyncio.run(bot._place_order(sig))
    assert len(bot.sent) == 1                                   # nothing sent into the halt


def test_buys_are_capped_at_our_seats_share_of_the_team_limit(bot):
    assert bot._owner.position_cap() == 100                     # before SESSION_OPEN: 400 / 4
    for limit, cap in ((600, 150), (800, 200), (400, 100)):     # limit / 4 seats
        asyncio.run(bot._on_session_event(SessionEvent(
            event="SESSION_OPEN", message="", data={"scenario": {"position_limit": limit}})))
        assert bot._owner.position_cap() == cap
    asyncio.run(bot._on_session_event(SessionEvent(
        event="SESSION_OPEN", message="", data={"scenario": {"position_limit": 800}})))
    bot.portfolio.cash, bot.portfolio.positions = 1e7, {"AAPL": 130}
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="buy", quantity=100, price=100.0)))
    assert bot.sent[-1].quantity == 70
    bot._pending.clear()
    bot.portfolio.positions = {"AAPL": 200}
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="buy", quantity=5, price=100.0)))
    assert len(bot.sent) == 1                                   # at the cap: nothing


def test_buys_never_borrow(bot):
    bot.portfolio.cash, bot.portfolio.positions = 3_000.0, {}
    assert bot.cap_order("buy", "AAPL", 100, 100.0) == 19       # (3000 - floor) / 100.4
    bot.portfolio.cash = 500.0
    assert bot.cap_order("buy", "AAPL", 1, 100.0) == 0


def test_margin_call_stops_buys(bot):
    bot._owner.on_event("MARGIN_CALL", "low", {})
    bot.portfolio.positions = {"AAPL": 5}
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="buy", quantity=1, price=99.0)))
    asyncio.run(bot._place_order(w6.Signal(symbol="AAPL", side="sell", quantity=1, price=99.0)))
    assert [o.side for o in bot.sent] == ["sell"]


def test_activity_resumes_after_trading_resumed():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 20})
    t._heartbeat_sent = True                                    # isolate the probe from the heartbeat
    t.on_tick(m, pf)
    t.on_event("TRADING_HALT", "", {"symbol": "AAPL", "duration": 300})
    assert run_ticks(t, m, pf, 50) == []
    t.on_event("TRADING_RESUMED", "", {"symbol": "AAPL"})
    sigs = []
    for _ in range(300):                                        # 30 logical seconds
        sig = t.on_tick(m, pf)
        if sig is None:
            continue
        sigs.append(sig)
        t.on_fill(sig.side, sig.symbol, sig.quantity, sig.price)
        pf.positions["AAPL"] += sig.quantity if sig.side == "buy" else -sig.quantity
    assert [(s.side, s.quantity, s.price) for s in sigs] == [("buy", 1, m.ask), ("sell", 1, m.bid)]
    assert pf.positions["AAPL"] == 20                           # core untouched


def test_resume_probe_waits_for_the_event_plan_and_gives_up_after_tries():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 20})
    t._heartbeat_sent = True
    t.on_tick(m, pf)
    t.plans["AAPL"] = w6.Plan("AAPL", "ride", 100.0, 0.05, 1.3, t.now(), 15.0, state="hold",
                              held=10, entry_px=100.01)        # holding, below its take
    t.on_event("TRADING_RESUMED", "", {"symbol": "AAPL"})
    assert not [s for s in run_ticks(t, m, pf, 30) if s.quantity == 1]   # plan owns AAPL
    t.plans.clear()
    sigs = run_ticks(t, m, pf, 400)                             # never fills: retries, then stops
    assert [s.side for s in sigs] == ["buy"] * w6.PROBE_TRIES


def test_leaderboard_prints_the_sdk_status_line(bot, capsys):
    bot._on_leaderboard(Leaderboard(tick=7, traders=[{"team_id": "me", "rank": 3, "cash": 0.0,
                                                      "positions": {}, "net_worth": 1234.5,
                                                      "realized_pnl": -9.0}],
                                    brokers=[], exchange_fees=0.0))
    out = capsys.readouterr().out
    assert "Tick 7" in out and "rank=#3" in out and "net_worth=$1,234.50" in out
    assert "realized_pnl=-9.00" in out


def test_orders_in_flight_count_so_slow_fills_cannot_oversell(bot):
    bot.portfolio.positions = {"NFLX": 34}
    sell = w6.Signal(symbol="NFLX", side="sell", quantity=26, price=859.78)
    for _ in range(6):                                          # Oct 29: six sells before any fill
        asyncio.run(bot._place_order(sell))
    assert sum(o.quantity for o in bot.sent) == 34              # never more than we hold
    bot._on_trade(trade("sell", 26, 860.0, sym="NFLX"))         # fills arrive: nothing more to sell
    asyncio.run(bot._place_order(sell))
    assert sum(o.quantity for o in bot.sent) == 34
    bot._pending.clear()                                        # TTL ran out on an unfilled remainder
    asyncio.run(bot._place_order(sell))
    assert bot.sent[-1].quantity == 8                           # the 8 really still held


def test_buys_in_flight_count_against_the_position_cap(bot):
    bot.portfolio.cash, bot.portfolio.positions = 1e7, {"AMD": 0}
    for _ in range(5):
        asyncio.run(bot._place_order(w6.Signal(symbol="AMD", side="buy", quantity=40, price=170.0)))
    assert sum(o.quantity for o in bot.sent) == bot._owner.position_cap()


def test_mid_session_join_trades_only_on_the_exchanges_books(bot):
    # Oct 29, 17:28: joined mid-session; no PortfolioUpdate for 75 s, so the SDK
    # portfolio held its defaults and the kill switch read +$120k and tripped.
    t, m = bot._owner, Market(symbols=("AAPL", "NFLX"))
    bot._resync, t.books_ready = True, False
    bot.portfolio.cash, bot.portfolio.positions = 100_000.0, {}
    assert t.on_tick(m, bot.portfolio) is None and t._start_cash is None   # nothing before the books
    bot._on_leaderboard(Leaderboard(tick=1, traders=[{
        "team_id": "me", "cash": 266_289.13, "positions": {"AAPL": 8, "NFLX": -68},
        "realized_pnl": -470.56, "avg_cost": {}, "total_fees_paid": 566.08}],
        brokers=[], exchange_fees=0.0))
    assert bot.portfolio.cash == 266_289.13                     # SDK portfolio adopted at once
    assert bot.portfolio.positions == {"AAPL": 8, "NFLX": -68}
    assert bot.cap_order("sell", "AAPL", 50, 100.0) == 8        # caps read the real position
    run_ticks(t, m, bot.portfolio, 3)
    assert t.strategy_pnl(bot.portfolio) == pytest.approx(0.0) and not t.halted


def test_reconnect_stops_orders_until_the_books_are_resynced(bot):
    bot._owner.books_ready = True
    bot._owner.on_event("SESSION_PREOPEN", "", {})               # a fresh block keeps readiness
    assert bot._owner.books_ready
    bot._owner.books_ready = False                              # what run() does on (re)connect
    assert bot._owner.on_tick(Market(), bot.portfolio) is None
    bot._sync("PortfolioUpdate", {"cash": 1000.0, "positions": {"AAPL": 3}, "realized_pnl": 0.0})
    assert bot._owner.books_ready and bot.portfolio.positions == {"AAPL": 3}


# ── week 6: the Oct 29 post-mortem ──────────────────────────────────────────

def _fade(t, pct=-0.083):
    t.on_event("CALENDAR_EVENT", "", {"pct": pct, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL"]})
    return t.plans["AAPL"]


def test_breaker_scenario_skips_the_pre_halt_derisk_on_a_big_drop():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 8})
    t.on_tick(m, pf)
    assert _fade(t).state == "derisk"                   # no breakers: week 5's fade
    t.plans.clear()
    t.breakers_on = True
    assert _fade(t).state == "wait"                     # -8.3 % halts before the derisk floor
    t.plans.clear()
    assert _fade(t, pct=-0.03).state == "derisk"        # a 3 % move does not halt: derisk as before


def test_session_open_reads_the_breaker_flag(bot):
    asyncio.run(bot._on_session_event(SessionEvent(event="SESSION_OPEN", message="", data={
        "scenario": {"position_limit": 1000, "flags": {"circuit_breakers": True}}})))
    assert bot._owner.breakers_on and bot._owner.position_cap() == 250


def test_a_short_position_is_reported_once(caplog):
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": -68})
    with caplog.at_level("ERROR"):
        run_ticks(t, m, pf, 5)
    assert sum("SHORT AAPL -68" in r.getMessage() for r in caplog.records) == 1


def test_plans_survive_a_restart(bot, tmp_path):
    bot.state_path = tmp_path / "me.json"
    t, m, pf = bot._owner, Market(), Portfolio(positions={"AAPL": 8})
    t.books_ready = True
    run_ticks(t, m, pf, 10)
    p = _fade(t)
    p.core0, p.core_sold, p.state = 8, 8, "wait"         # sold the core, waiting for the trough
    t.halt("AAPL", 300)
    run_ticks(t, m, pf, 20)                              # 2 s pass
    age = t.now() - p.t0
    bot.save_plans()

    fresh = w6.W7Bot(w6.Week7Trader())                   # a new process
    fresh.state_path = bot.state_path
    fresh._sync("leaderboard", {"cash": 1e5, "positions": {"AAPL": 0}, "realized_pnl": 0.0})
    q = fresh._owner.plans["AAPL"]
    assert (q.state, q.core_sold, q.pct) == ("wait", 8, p.pct)   # it still owes the 8 shares back
    assert fresh._owner.now() - q.t0 == pytest.approx(age, abs=1.0)
    assert not fresh._owner.tradeable("AAPL")            # and still knows AAPL is halted


def test_an_old_or_finished_state_file_is_not_resumed(bot, tmp_path):
    bot.state_path = tmp_path / "me.json"
    t = bot._owner
    t.books_ready = True
    t.on_tick(Market(), Portfolio(positions={"AAPL": 8}))
    _fade(t)
    d = t.state_dict(wall_now=0.0)                       # saved "long ago"
    bot.state_path.write_text(json.dumps(d))
    fresh = w6.W7Bot(w6.Week7Trader())
    fresh.state_path = bot.state_path
    assert fresh.resume_plans() == 0 and not fresh._owner.plans
    t.plans.clear()
    bot.save_plans()                                     # nothing live: the file goes away
    assert not bot.state_path.exists()


def test_preopen_clears_the_state_file(bot, tmp_path):
    bot.state_path = tmp_path / "me.json"
    bot.state_path.write_text("{}")
    asyncio.run(bot._on_session_event(SessionEvent(event="SESSION_PREOPEN", message="", data={})))
    assert not bot.state_path.exists()


def test_watchdog_alerts_then_reconnects_a_silent_feed(bot, caplog):
    closed = []

    class WS:
        async def close(self):
            closed.append(True)

    bot._ws = WS()
    t0 = bot._last_frame
    with caplog.at_level("ERROR"):
        asyncio.run(bot.check_feed(t0 + 10))
        asyncio.run(bot.check_feed(t0 + 31))
        asyncio.run(bot.check_feed(t0 + 45))             # alerted once, not every check
        assert closed == []
        asyncio.run(bot.check_feed(t0 + 61))
    assert closed == [True]
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("NO DATA from the exchange" in x for x in msgs) == 1 and any("reconnect" in x for x in msgs)


def test_startup_names_the_code_that_runs():
    v = w6.code_version()
    assert v.startswith("trader_w7.py sha256 ") and "git " in v


def test_ipo_open_sends_the_indication_and_tapes_it(bot, tmp_path):
    bot._owner.position_limit, bot._owner.books_ready = 1000, True    # synced, as at t150 live
    bot._owner.on_tick(Market(), Portfolio(cash=150_000.0))
    asyncio.run(bot._on_session_event(SessionEvent(event="IPO_OPEN", message="", data={
        "symbol": "VLTA", "name": "Volta", "shares": 5000, "offer_range": [36.0, 40.0],
        "window": [150, 420], "list_tick": 520, "state": "open", "offer_price": None})))
    (sub,) = [m for m in bot.sent if isinstance(m, IPOSubscribe)]
    assert (sub.symbol, sub.quantity, sub.max_price) == ("VLTA", 50, 36.0)

    sent = []

    class WS:
        async def send(self, raw):
            sent.append(raw)

    bot.tape, bot._ws = w6.Tape(tmp_path / "t.jsonl"), WS()
    asyncio.run(w6.W7Bot._send(bot, sub))
    bot.tape.close()
    rec = json.loads((tmp_path / "t.jsonl").read_text())
    assert rec["out"] and rec["msg"]["type"] == "ipo_subscribe" and len(sent) == 1


def test_an_allocation_that_lands_before_ipo_priced_is_booked_at_the_offer(bot):
    bot._ipo_bid_syms.add("VLTA")                               # we sent an indication
    bot.ledger.cash = 100_000.0
    bot._on_portfolio(PortfolioUpdate(team_id="me", cash=96_400.0, positions={"VLTA": 100},
                                      realized_pnl=0.0, unrealized_pnl=0.0,
                                      total_fees_paid=0.0, net_worth=100_000.0))
    assert bot.ledger.positions.get("VLTA", 0) == 0             # held, not "unexplained"
    asyncio.run(bot._on_session_event(SessionEvent(event="IPO_PRICED", message="", data={
        "symbol": "VLTA", "offer_price": 36.0})))
    assert bot.ledger.positions["VLTA"] == 100 and bot.ledger.avg_entry["VLTA"] == 36.0
    assert bot.ledger.cash == pytest.approx(96_400.0)


# ── fade short (Nov 6: shorting is allowed; the plan covers what it sells) ───

def _apply(t, pf, sig, m):
    px = m.bid if sig.side == "sell" else m.ask
    d = sig.quantity if sig.side == "buy" else -sig.quantity
    pf.positions[sig.symbol] = pf.positions.get(sig.symbol, 0) + d
    pf.cash -= d * px
    t.on_fill(sig.side, sig.symbol, sig.quantity, px)


def _quote(m, bid):
    m.bid, m.ask = bid, bid + 0.02
    m._books = {s: {"bids": [[m.bid, 50]], "asks": [[m.ask, 50]]} for s in m._symbols}


def test_fade_sells_short_beyond_the_core_and_buys_every_share_back():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 8})
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15,
                                       "overshoot": 1.3, "affected": ["AAPL"]})
    low = 8
    for _ in range(60):                                         # the derisk window (< ramp / 2)
        sig = t.on_tick(m, pf)
        if sig is not None:
            assert sig.side == "sell"
            _apply(t, pf, sig, m)
            low = min(low, pf.positions["AAPL"])
    assert low == -50 == -t.plans["AAPL"].short_qty             # core 8 + short 50 (half of 100)
    _quote(m, 92.0)                                             # the overshoot trough
    for _ in range(600):
        sig = t.on_tick(m, pf)
        if sig is not None:
            _apply(t, pf, sig, m)
        if "AAPL" not in t.plans:
            break
    assert pf.positions["AAPL"] >= 8                            # the short and the core are back


def test_no_fade_short_when_switched_off_or_the_kill_switch_is_on():
    for off in ("knob", "halted"):
        t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 8})
        if off == "knob":
            t.FADE_SHORT = False
        t.on_tick(m, pf)
        if off == "halted":
            pf.cash -= 0.04 * t._start_nw
            t.on_tick(m, pf)
        t.on_event("CALENDAR_EVENT", "", {"pct": -0.06, "ramp_ticks": 15,
                                           "overshoot": 1.3, "affected": ["AAPL"]})
        for _ in range(60):
            sig = t.on_tick(m, pf)
            if sig is not None:
                _apply(t, pf, sig, m)
        assert pf.positions["AAPL"] >= 0, off


def test_all_fade_shorts_together_stay_within_the_gross_budget():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()          # net worth 200k at ~100
    t.on_tick(m, pf)
    assert t._short_size(100.0, 200_000.0, 0) == 50             # half of a 100-share entry
    t.plans["MSFT"] = w6.Plan("MSFT", "fade", 100.0, -0.03, 1.3, 0.0, 15.0, short_qty=490)
    t._mids["MSFT"] = 100.0                                     # $49k of the $50k budget is used
    assert t._short_size(100.0, 200_000.0, 0) == 5


def test_sells_go_below_zero_only_while_a_fade_plan_derisks(bot):
    bot.portfolio.positions = {"AAPL": 8}
    sell = w6.Signal(symbol="AAPL", side="sell", quantity=100, price=99.0)
    asyncio.run(bot._place_order(sell))
    assert bot.sent[-1].quantity == 8                           # no plan: long-only
    bot._pending.clear()
    p = w6.Plan("AAPL", "fade", 100.0, -0.06, 1.3, 0.0, 15.0, state="derisk", short_qty=30)
    bot._owner.plans["AAPL"] = p
    asyncio.run(bot._place_order(sell))
    assert bot.sent[-1].quantity == 38                          # core 8 + short 30
    bot._pending.clear()
    p.state = "wait"
    asyncio.run(bot._place_order(sell))
    assert bot.sent[-1].quantity == 8                           # derisk over: long-only again


def test_ssr_reject_stops_shorting_and_does_not_count(bot):
    p = w6.Plan("AAPL", "fade", 100.0, -0.06, 1.3, 0.0, 15.0, state="derisk",
                short_qty=100, core0=8, core_sold=20)
    bot._owner.plans["AAPL"] = p
    bot._last_symbol = "AAPL"
    bot._on_reject(ErrorMsg(code="SSR_RESTRICTED", message="AAPL is under the short-sale rule"))
    assert bot.rejects == 0
    assert p.short_qty == 12                                    # what was already sold short: bought back
    assert bot._owner.short_room("AAPL") == 0


def test_a_planned_fade_short_is_not_reported(caplog):
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": -30})
    t.plans["AAPL"] = w6.Plan("AAPL", "fade", 100.0, -0.06, 1.3, 0.0, 15.0, state="wait",
                              short_qty=40, core0=8)
    with caplog.at_level("ERROR"):
        t._check_long_only(pf)
        pf.positions["AAPL"] = -50                              # beyond the plan: an oversell
        t._check_long_only(pf)
    assert [r.getMessage().split(" outside")[0] for r in caplog.records] == ["SHORT AAPL -50"]


# ── seat limits (course rule): $150k and 1000 shares, all symbols, long + short ──

def test_orders_stay_within_the_seats_1000_share_budget(bot):
    bot._owner.position_limit = 1e9                             # the venue's per-symbol cap out of the way
    bot.portfolio.cash = 1e7
    bot.portfolio.positions = {"AAPL": 400, "MSFT": -350, "NVDA": 200}   # 950 shares gross
    assert bot.cap_order("buy", "INTC", 100, 20.0) == 50
    assert bot.cap_order("buy", "MSFT", 400, 20.0) == 350 + 50  # covering the short is free
    assert bot.cap_order("sell", "AAPL", 500, 20.0) == 400      # long-only outside a plan


def test_orders_stay_within_the_seats_150k_budget(bot):
    bot._owner.position_limit = 1e9
    bot.portfolio.cash = 1e7
    bot._owner._mids.update({"AAPL": 200.0, "MSFT": 400.0})
    bot.portfolio.positions = {"AAPL": 300, "MSFT": -200}       # $60k + $80k = $140k gross
    assert bot.cap_order("buy", "NVDA", 100, 500.0) == 20       # $10k left at $500
    assert bot.cap_order("buy", "MSFT", 300, 400.0) == 200 + 25  # cover free, then $10k more
    asyncio.run(bot._place_order(w6.Signal(symbol="NVDA", side="buy", quantity=20, price=500.0)))
    assert bot.cap_order("buy", "INTC", 10, 20.0) == 0          # the order in flight used the rest


def test_strategy_sizes_inside_both_seat_budgets():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"MSFT": 900})
    t.position_limit = 1e9
    t._mids["MSFT"] = 100.0
    t.on_tick(m, pf)                                            # 900 shares, $90k gross
    assert t._size(100.0, 1e7, 0) == 100                        # MAX_SHARES per event
    assert t._size(1000.0, 1e7, 0) == 60                        # $60k left at $1000
    pf.positions["MSFT"] = 960
    t.on_tick(m, pf)
    assert t._size(10.0, 1e7, 0) == 40                          # 40 shares left
    assert t._short_size(10.0, 1e7, 8) == 24                    # selling the core frees 8; half of 48



def test_every_portfolio_update_prints_the_exchanges_numbers(bot, capsys):
    bot._last_row, bot._lb_tick = {"rank": 3}, 7
    bot._on_portfolio(PortfolioUpdate(team_id="me", cash=1_000.0, positions={"AAPL": 10},
                                      realized_pnl=-9.0, unrealized_pnl=5.0, net_worth=2_000.0,
                                      total_fees_paid=1.5, total_rebates_earned=0.5))
    out = capsys.readouterr().out
    assert "Tick 7" in out and "rank=#3" in out and "net_worth=$2,000.00" in out
    assert "realized_pnl=-9.00" in out and "fees=1.00" in out


def test_an_unplanned_short_is_bought_back_after_the_open_and_before_t950():
    t, m, pf = w6.Week7Trader(), Market(bid=830.0, ask=830.5, symbols=("NFLX",)), \
        Portfolio(cash=300_000.0, positions={"NFLX": -63})
    w6.HEARTBEAT_SEC, old_hb = 1e9, w6.HEARTBEAT_SEC
    try:
        assert not run_ticks(t, m, pf, int(w6.COVER_AFTER_SEC / config.TICK_INTERVAL_SEC) - 5)
        bought = []
        for _ in range(2000):
            sig = t.on_tick(m, pf)
            if sig is not None:
                assert sig.side == "buy" and sig.quantity <= w6.COVER_CHUNK
                _apply(t, pf, sig, m)
                bought.append(sig.quantity)
        assert pf.positions["NFLX"] == 0 and sum(bought) == 63    # flat, never long
        assert "NFLX" not in t._entry                              # no quiet exit to sell it again
    finally:
        w6.HEARTBEAT_SEC = old_hb


def test_a_cover_waits_for_a_tight_spread_until_the_deadline():
    t, m, pf = w6.Week7Trader(), Market(bid=830.0, ask=835.0, symbols=("NFLX",)), \
        Portfolio(cash=300_000.0, positions={"NFLX": -63})
    t._heartbeat_sent = True
    t._n = int(w6.COVER_AFTER_SEC / config.TICK_INTERVAL_SEC) + 1
    assert not run_ticks(t, m, pf, 50)                          # 0.6 % wide: wait
    t._n = int(w6.COVER_BY_SEC / config.TICK_INTERVAL_SEC)
    sig = t.on_tick(m, pf)
    assert sig.side == "buy" and sig.price == round(835.0 * 1.003, 2)   # deadline: cross


# ── week 7 ──────────────────────────────────────────────────────────────────

def test_the_new_gate_trades_what_nov_6_skipped_at_40_bps():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 16})
    t.taker = 0.004
    t.on_tick(m, pf)
    t.on_event("CALENDAR_EVENT", "", {"pct": 0.0307, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL"]})        # MSFT on Nov 6
    assert t.plans["AAPL"].mode == "ride"
    t.plans.clear()
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.0225, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL"]})        # the econ print
    assert t.plans["AAPL"].mode == "fade"
    t.plans.clear()
    t.on_event("CALENDAR_EVENT", "", {"pct": -0.01, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL"]})        # still too small
    assert t.plans == {}


def test_a_flash_is_faded_within_seconds_and_bought_back_once_home():
    t, m, pf = w6.Week7Trader(), Market(bid=100.0, ask=100.02), Portfolio(positions={})
    t._heartbeat_sent = True
    run_ticks(t, m, pf, 30)                                     # the EWMA settles at ~100.01
    _quote(m, 102.0)                                            # +2 % flash
    t.on_event("FLASH", "", {"symbol": "AAPL", "pct": 0.02, "revert_ticks": 2, "tick": 99})
    sig = t.on_tick(m, pf)
    assert (sig.side, sig.symbol) == ("sell", "AAPL") and sig.price == round(100.01 * 1.008, 2)
    assert 0 < sig.quantity <= w6.FLASH_QTY_MAX
    assert t.short_room("AAPL") == sig.quantity                 # the venue may take us short
    _apply(t, pf, sig, m)                                       # filled at the flashed bid
    assert pf.positions["AAPL"] == -sig.quantity
    _quote(m, 100.0)                                            # it walks back
    out = []
    for _ in range(60):
        s2 = t.on_tick(m, pf)
        if s2 is not None:
            out.append(s2)
            _apply(t, pf, s2, m)
    assert [o.side for o in out] == ["buy"] and pf.positions["AAPL"] == 0
    assert t.flashes_seen == t.flashes_sent == 1


def test_an_unfilled_flash_fade_sends_nothing_more():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    t._heartbeat_sent = True
    run_ticks(t, m, pf, 30)
    t.on_event("FLASH", "", {"symbol": "AAPL", "pct": -0.02, "revert_ticks": 2})
    first = t.on_tick(m, pf)
    assert first.side == "buy" and first.price < 100.0          # below the reference: it reverted
    assert run_ticks(t, m, pf, 100) == []                       # no fill, no exit


def test_a_flash_on_a_symbol_in_an_event_plan_is_left_to_the_plan():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 16})
    run_ticks(t, m, pf, 5)
    t.on_event("CALENDAR_EVENT", "", {"pct": 0.06, "ramp_ticks": 15, "overshoot": 1.3,
                                       "affected": ["AAPL"]})
    t.on_event("FLASH", "", {"symbol": "AAPL", "pct": 0.02})
    assert "AAPL" not in t._flash and t.flashes_seen == 1


def test_the_message_bucket_paces_our_seat_and_quota_rejects_slow_it(bot, monkeypatch):
    monkeypatch.setattr(w6, "ORDER_BURST", 2.0)
    bot._tokens, bot._rate = 2.0, 1.0
    bot.portfolio.cash, bot.portfolio.positions = 1e6, {}
    buy = w6.Signal(symbol="AAPL", side="buy", quantity=1, price=100.0)
    for _ in range(5):
        asyncio.run(bot._place_order(buy))
    assert len(bot.sent) == 2 and bot.throttled == 3 and not bot._owner.send_ok()
    bot._tok_t -= 1.0                                           # one second later
    assert bot._owner.send_ok()
    bot._on_reject(ErrorMsg(code="RATE_LIMITED", message="message quota exceeded"))
    assert bot.quota_rejects == 1 and bot.rejects == 0 and bot._rate == 0.5


def test_a_spent_budget_holds_every_decision_for_a_later_tick():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    t._heartbeat_sent = True
    t.send_ok = lambda: False
    run_ticks(t, m, pf, 30)
    t.on_event("FLASH", "", {"symbol": "AAPL", "pct": 0.02})
    ticks = int(2.0 / config.TICK_INTERVAL_SEC)                 # 2 s without budget
    assert run_ticks(t, m, pf, ticks) == []
    assert t._flash["AAPL"]["state"] == "new"                   # still queued, not lost
    t.send_ok = lambda: True
    assert t.on_tick(m, pf).side == "sell"
    t2 = w6.Week7Trader()
    t2._heartbeat_sent, t2.send_ok = True, (lambda: False)
    run_ticks(t2, m, pf, 30)
    t2.on_event("FLASH", "", {"symbol": "AAPL", "pct": 0.02})
    run_ticks(t2, m, pf, int(4.5 / config.TICK_INTERVAL_SEC))
    t2.send_ok = lambda: True
    assert t2.on_tick(m, pf) is None and t2._flash["AAPL"]["state"] == "done"   # 4 s: too late


def test_flat_core_sells_the_grant_in_tight_chunks(monkeypatch):
    monkeypatch.setattr(w6.Week7Trader, "FLAT_CORE", True)
    t, m, pf = w6.Week7Trader(), Market(bid=100.0, ask=100.5), Portfolio(positions={"AAPL": 45})
    t._heartbeat_sent = True
    assert run_ticks(t, m, pf, 400) == []                       # 0.5 % wide: over the limit, wait
    _quote(m, 100.0)                                            # 0.02 % wide
    sold = []
    for _ in range(400):
        sig = t.on_tick(m, pf)
        if sig is not None:
            assert sig.side == "sell" and sig.quantity <= w6.FLAT_CHUNK
            _apply(t, pf, sig, m)
            sold.append(sig.quantity)
    assert pf.positions["AAPL"] == 0 and sold == [20, 20, 5]


def test_a_probe_exit_that_misses_is_retried_lower_then_given_up():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    sigs = []
    for _ in range(3000):
        sig = t.on_tick(m, pf)
        if sig is None:
            continue
        sigs.append(sig)
        if sig.side == "buy":                                   # the buy fills, no sell ever does
            t.on_fill("buy", sig.symbol, 1, sig.price)
            pf.positions[sig.symbol] = 1
    assert [s.side for s in sigs] == ["buy", "sell", "sell", "sell"]
    prices = [s.price for s in sigs[1:]]
    assert prices == sorted(prices, reverse=True) and prices[0] == m.bid


def test_a_probe_is_not_resent_while_its_ack_is_slow():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio(positions={"AAPL": 20})
    t._heartbeat_sent = True
    t.on_tick(m, pf)
    t.on_event("TRADING_HALT", "", {"symbol": "AAPL", "duration": 300})
    t.on_event("TRADING_RESUMED", "", {"symbol": "AAPL"})
    buys = [s for s in run_ticks(t, m, pf, int(9 / config.TICK_INTERVAL_SEC)) if s.side == "buy"]
    assert len(buys) == 1                                       # Nov 6: TSLA bought twice


def test_ipo_exit_is_for_this_blocks_allocation_only():
    t, m, pf = w6.Week7Trader(), Market(symbols=("ORCA",)), Portfolio(positions={"ORCA": 8})
    t._heartbeat_sent = True
    t._ipo_symbols.add("ORCA")                                  # an old deal, now just a grant
    assert run_ticks(t, m, pf, 7000) == []                      # Nov 6 sold it after 600 s
    t2, m2 = w6.Week7Trader(), Market(symbols=("VLTA",))
    pf2 = Portfolio(positions={"VLTA": 4})                      # 4 granted before the deal
    t2._heartbeat_sent = True
    t2.on_tick(m2, pf2)
    t2.on_event("IPO_PRICED", "", {"symbol": "VLTA", "offer_price": 100.0})
    pf2.positions["VLTA"] = 54                                  # + 50 allocated
    sells = [s for s in run_ticks(t2, m2, pf2, 7000) if s.side == "sell"]
    assert sells and sells[0].quantity == 50


def test_latency_is_measured_per_tick_and_reported():
    t, m, pf = w6.Week7Trader(), Market(), Portfolio()
    run_ticks(t, m, pf, 50)
    assert len(t._lat) == 50
    line = t.latency_line()
    assert "p50=" in line and "p99=" in line and "budget 100,000us" in line


def test_session_open_logs_the_limits_without_a_logging_error(bot, caplog):
    with caplog.at_level("INFO"):
        asyncio.run(bot._on_session_event(SessionEvent(event="SESSION_OPEN", message="", data={
            "scenario": {"position_limit": 1000, "flags": {"circuit_breakers": True}}})))
    assert any("gross cap $150,000 / 1000 shares" in r.getMessage() for r in caplog.records)
