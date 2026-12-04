"""Offline tests for team/trader_w8.py: NBBO + fee routing, the lead-lag
detector, link mutes / cooldown / deadline, and the secondary venue client."""
import asyncio
import json
import time

import pytest
from shared.messages import BookSnapshot, ErrorMsg, Leaderboard, SessionEvent, TradeExecution
from trader import config

import team.trader_w8 as w8


def snap(sym, ref, bid=None, ask=None):
    bid = bid if bid is not None else ref * 0.999
    ask = ask if ask is not None else ref * 1.001
    return BookSnapshot(symbol=sym, bids=[[bid, 10]], asks=[[ask, 10]],
                        mid_price=(bid + ask) / 2, spread=ask - bid, ref_price=ref)


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def make_bot(n_venues=2, links=None):
    trader = w8.Week8Trader()
    bot = w8.W8Bot(trader, [f"ws://localhost:{8766 + i}" for i in range(n_venues)], links=links)
    bot._ws = FakeWS()
    bot._session_open = True
    bot.auction = False
    trader.books_ready = True
    trader.taker = 0.04                                   # the primary's 400 bp
    bot._open_t = time.monotonic() - 1000                 # warm-up done
    for i, v in enumerate(bot.venues):
        v.ws = FakeWS()
        v.connected = True
        v.taker = 0.0007 + 0.0001 * i
    return bot


def feed_quotes(bot, sym, bid, ask, primary=True):
    if primary:
        bot.market._books[sym] = {"bids": [[bid, 10]], "asks": [[ask, 10]],
                                  "mid": (bid + ask) / 2, "spread": ask - bid}
    for v in bot.venues:
        v.books[sym] = (bid, ask)


# ── pure helpers ─────────────────────────────────────────────────────────────
def test_route_picks_the_best_all_in_price():
    q = [("primary", 99.9, 100.0, 0.04), ("a", 99.9, 100.05, 0.0007), ("b", 99.9, 100.0, 0.0011)]
    assert w8.route("buy", q)[0] == "b"                   # 100.00 x 1.0011 < 100.05 x 1.0007
    q = [("primary", 100.1, 100.2, 0.04), ("a", 100.0, 100.2, 0.0007), ("b", 100.0, 100.2, 0.0011)]
    assert w8.route("sell", q)[0] == "a"                  # the primary's bid is higher, its fee is not
    assert w8.route("buy", [("a", None, 100.0, 0.001)]) == (None, None)   # one-sided book
    assert w8.route("buy", [("a", 100.0, 100.0, 0.001)]) == (None, None)  # locked book
    assert w8.route("buy", [("a", 99.0, 100.0, None)]) == (None, None)    # fees not known yet


def test_venue_url_hosted_and_local():
    assert w8.venue_url("8773", "wss://feed.algoarena-st.duckdns.org") == \
        "wss://feed-8773.algoarena-st.duckdns.org"
    assert w8.venue_url("8766", "ws://localhost:8765") == "ws://localhost:8766"
    assert w8.venue_url("ws://x:1", "ws://localhost:8765") == "ws://x:1"


def test_parse_links():
    lns = w8.parse_links("amd>googl:6:+, NFLX>AMZN:8:-")
    assert [(l.leader, l.follower, l.lag, l.sign) for l in lns] == \
        [("AMD", "GOOGL", 6, 1), ("NFLX", "AMZN", 8, -1)]


def test_detector_fires_on_a_big_move_only():
    d = w8.LinkDetector(w8.LINKS)
    t, px = 0.0, 100.0
    for i in range(200):                                  # 1 bp noise: under 3 x 2.6 bp
        px *= 1 + (1e-4 if i % 2 else -1e-4)
        t += 0.5
        assert d.update("AMD", px, t) == []
    hits = d.update("AMD", px * 1.0015, t + 0.5)          # +15 bp
    assert [(h[0].follower, h[1] > 0) for h in hits] == [("GOOGL", True)]
    assert d.update("AAPL", 1.0, t) == []                 # not a leader


def test_detector_ignores_the_jump_across_a_gap():
    d = w8.LinkDetector(w8.LINKS)
    d.update("AMD", 100.0, 0.0)
    assert d.update("AMD", 103.0, 0.0 + w8.STALE_S + 1) == []   # reconnect gap, not a move
    d.update("AMD", 100.0, 100.0)
    assert d.update("AMD", 100.0, 100.5) == []            # unchanged mark between ticks: no return


# ── the bot ──────────────────────────────────────────────────────────────────
def test_same_and_opposite_links_queue_the_predicted_side():
    bot = make_bot()
    for sym, base in (("AMD", 100.0), ("NFLX", 400.0)):
        bot._on_primary_snapshot(snap(sym, base))
        bot._on_primary_snapshot(snap(sym, base * 1.003))  # up 30 bp
    sides = {ln.follower: side for _, ln, _, side in bot._link_q}
    assert sides == {"GOOGL": "buy", "AMZN": "sell"}       # AMD->GOOGL same, NFLX->AMZN opposite


def test_calendar_event_mutes_the_link_and_market_wide_mutes_all():
    bot = make_bot()
    bot._owner.on_event("CALENDAR_EVENT", "GOOGL earnings",
                        {"symbol": "GOOGL", "affected": ["GOOGL"], "market_wide": False, "pct": 0.05})
    bot._on_primary_snapshot(snap("AMD", 100.0))
    bot._on_primary_snapshot(snap("AMD", 100.5))
    bot._on_primary_snapshot(snap("NFLX", 400.0))
    bot._on_primary_snapshot(snap("NFLX", 402.0))
    assert [ln.follower for _, ln, _, _ in bot._link_q] == ["AMZN"]
    assert bot.stats["muted"] == 1
    bot._owner.on_event("CALENDAR_EVENT", "econ", {"market_wide": True, "affected": [], "pct": -0.02})
    bot._link_q.clear()
    bot._last_link.clear()
    bot._on_primary_snapshot(snap("NFLX", 400.0))
    assert not bot._link_q


def test_cooldown_and_warmup():
    bot = make_bot()
    bot._on_primary_snapshot(snap("AMD", 100.0))
    bot._on_primary_snapshot(snap("AMD", 100.5))
    bot._on_primary_snapshot(snap("AMD", 100.0))          # a second move inside the cooldown
    assert len(bot._link_q) == 1 and bot.stats["cooldown"] == 1
    bot2 = make_bot()
    bot2._open_t = time.monotonic()                       # just opened
    bot2._on_primary_snapshot(snap("AMD", 100.0))
    bot2._on_primary_snapshot(snap("AMD", 100.5))
    assert not bot2._link_q


def test_link_routes_to_the_cheap_venue_at_our_own_touch():
    bot = make_bot()
    feed_quotes(bot, "GOOGL", 160.00, 160.25)
    ln = w8.LINKS[0]
    assert asyncio.run(bot.send_link(ln, 0.001, "buy"))
    v0 = bot.venues[0]                                    # 7 bp beats 8 bp and the primary's 400
    assert len(v0.ws.sent) == 1 and not bot.venues[1].ws.sent and not bot._ws.sent
    o = v0.ws.sent[0]
    assert (o["side"], o["symbol"], o["order_type"], o["price"], o["quantity"]) == \
        ("buy", "GOOGL", "ioc", 160.00, w8.LINK_QTY)       # at the bid: takes nothing
    assert asyncio.run(bot.send_link(ln, -0.001, "sell"))
    assert v0.ws.sent[-1]["price"] == 160.25               # a sell at the ask
    assert bot.stats["by_venue"] == {v0.name: 2}


def test_fee_war_reroutes():
    bot = make_bot()
    feed_quotes(bot, "GOOGL", 160.00, 160.25)
    bot.venues[0].taker = 0.0030                          # venue 0 re-prices mid-block
    assert asyncio.run(bot.send_link(w8.LINKS[0], 0.001, "buy"))
    assert bot.venues[1].ws.sent and not bot.venues[0].ws.sent


def test_no_venue_when_all_are_down_or_in_auction():
    bot = make_bot()
    feed_quotes(bot, "GOOGL", 160.00, 160.25, primary=False)
    for v in bot.venues:
        v.auction = True
    assert not asyncio.run(bot.send_link(w8.LINKS[0], 0.001, "buy"))
    assert bot.stats["no_venue"] == 1


def test_primary_link_sell_needs_inventory():
    bot = make_bot(n_venues=0)
    feed_quotes(bot, "GOOGL", 160.00, 160.25)
    bot.portfolio.positions = {}
    assert not asyncio.run(bot.send_link(w8.LINKS[0], -0.001, "sell"))
    bot.portfolio.positions = {"GOOGL": 50}
    assert asyncio.run(bot.send_link(w8.LINKS[0], -0.001, "sell"))
    assert bot._ws.sent[-1]["price"] == 160.25


def test_late_links_are_dropped():
    bot = make_bot()
    feed_quotes(bot, "GOOGL", 160.00, 160.25)
    ln = w8.LINKS[0]
    bot._link_q.append((time.monotonic() - ln.lag, ln, 0.001, "buy"))

    async def one_pass():
        task = asyncio.create_task(bot._link_loop())
        await asyncio.sleep(0.05)
        bot._link_evt.set()
        await asyncio.sleep(0.05)
        task.cancel()
    asyncio.run(one_pass())
    assert bot.stats["late"] == 1 and not bot.venues[0].ws.sent


# ── the venue client ─────────────────────────────────────────────────────────
def test_venue_client_reads_fees_auction_fills_and_closes_strays(monkeypatch):
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v.taker = None
    v._on_event(SessionEvent(event="FEE_SCHEDULE", message="",
                             data={"port": 8767, "taker": 0.0007, "rebate": 0.0005}))
    assert v.taker == 0.0007 and v.port == 8767 and v.ready()
    v._on_event(SessionEvent(event="SESSION_PREOPEN", message="", data={}))
    assert not v.ready()
    v._on_event(SessionEvent(event="AUCTION_RESULT", message="", data={}))
    assert v.ready()
    me = config.TEAM_ID
    v._on_fill(TradeExecution(trade_id="t", symbol="GOOGL", price=160.0, quantity=5, buyer_id=me,
                              seller_id="mm", aggressor="sell", fee=0.1, maker_rebate=0.05,
                              taker_id="mm", maker_id=me))
    assert v.link_net == {"GOOGL": 5} and "GOOGL" in v.stray
    v.books["GOOGL"] = (160.0, 160.3)
    asyncio.run(v.close_strays(hold_s=0.0))
    o = v.ws.sent[-1]
    assert (o["side"], o["quantity"]) == ("sell", 5) and o["price"] == pytest.approx(160.0 * 0.998, abs=0.01)
    v._on_reject(ErrorMsg(code="SSR_RESTRICTED", message="no"))
    assert "GOOGL" in v.no_short


def test_stray_close_never_sells_the_venue_grant():
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v.positions = {"META": 100}                           # granted on this venue
    v.books["META"] = (580.0, 580.5)
    feed_quotes(bot, "META", 580.0, 580.5)
    me = config.TEAM_ID
    v._on_fill(TradeExecution(trade_id="t", symbol="META", price=580.5, quantity=5, buyer_id=me,
                              seller_id="mm", aggressor="buy", fee=0.4, taker_id=me, maker_id="mm"))
    asyncio.run(v.close_strays(hold_s=0.0))
    assert v.ws.sent[-1]["quantity"] == 5                 # our 5, not the 105 on the venue's book
    # and the grant does not count against LINK_MAX_POS: a buy on META still routes here
    v.link_net.clear()
    assert asyncio.run(bot.send_link(w8.Link("X", "META", 3, 1, 0.3, 0.0, 3.0), 0.001, "buy"))
    assert v.ws.sent[-1]["side"] == "buy"


# ── the 400 bp primary ───────────────────────────────────────────────────────
class Book:
    def __init__(self, quotes):
        self.q = quotes

    def symbols(self):
        return list(self.q)

    def best_bid(self, s):
        return self.q[s][0]

    def best_ask(self, s):
        return self.q[s][1]

    def mid_price(self, s):
        return sum(self.q[s]) / 2


class Pf:
    cash = 100_000.0
    positions = {}

    def can_buy(self, *a):
        return True

    def can_sell(self, *a):
        return True


def test_heartbeat_is_a_free_order_on_a_dear_primary():
    t = w8.Week8Trader()
    t.taker = 0.04
    t._n = 1000                                            # past HEARTBEAT_SEC
    book = Book({"NFLX": (710.0, 710.2), "INTC": (30.00, 30.03), "AMD": (180.0, 180.1)})
    sig = t._quiet(book, Pf())
    assert (sig.symbol, sig.side, sig.quantity, sig.price) == ("INTC", "buy", 1, 30.00)  # at the bid
    assert "INTC" not in t._heartbeat                      # nothing to sell back
    assert t._quiet(book, Pf()) is None                    # once


def test_no_resume_probe_and_small_ipo_bid_on_a_dear_primary():
    t = w8.Week8Trader()
    t.taker = 0.04
    t.resume("GOOGL")
    assert not t._probe
    t._last_nw, t._last_cash = 100_000.0, 90_000.0
    qty, px = t.on_ipo("LUNA", 45.0, 52.0, 3000, {})
    assert qty == w8.IPO_QTY_W8 and px == 45.0
    t._ipo_live.add("LUNA")
    t._quiet(Book({"INTC": (30.0, 30.03)}), Pf())
    assert "LUNA" not in t._ipo_live                       # the allocation is held


def test_cheap_primary_keeps_week7_behaviour():
    t = w8.Week8Trader()
    t.taker = 0.0007
    t.resume("GOOGL")
    assert "GOOGL" in t._probe                             # a cheap venue: probes as in week 7


def test_link_sell_is_sized_to_the_venue_inventory_never_a_short():
    bot = make_bot(n_venues=2)
    feed_quotes(bot, "AMZN", 200.0, 200.3)
    bot.portfolio.positions = {}                           # nothing on the primary
    bot.venues[0].positions = {"AMZN": 4}                  # the hosted grant: 4 a symbol
    bot.venues[1].positions = {}
    bot.venues[1].no_short.add("AMZN")
    assert asyncio.run(bot.send_link(w8.LINKS[1], 0.001, "sell"))
    o = bot.venues[0].ws.sent[-1]
    assert (o["side"], o["quantity"]) == ("sell", 4)
    assert not bot.venues[1].ws.sent and not bot._ws.sent


def test_ssr_on_marks_the_symbol_and_preopen_clears_it():
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v._on_event(SessionEvent(event="SSR_ON", message="", data={"symbol": "GOOGL"}))
    assert "GOOGL" in v.no_short
    v._on_event(SessionEvent(event="SSR_OFF", message="", data={"symbol": "GOOGL"}))
    assert "GOOGL" not in v.no_short
    v.no_short.add("NFLX")
    v._on_event(SessionEvent(event="SESSION_PREOPEN", message="", data={}))
    assert not v.no_short


def test_venue_positions_come_from_our_leaderboard_row():
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v._on_leaderboard(Leaderboard(tick=5, exchange_fees=0.0, traders=[
        {"team_id": "someone", "positions": {"GOOGL": 99}},
        {"team_id": config.TEAM_ID, "cash": 37500.0, "positions": {"GOOGL": 4, "AMD": 0}}], brokers=[]))
    assert v.positions == {"GOOGL": 4} and v.cash == 37500.0
    feed_quotes(bot, "GOOGL", 160.0, 160.3)
    bot.portfolio.positions = {}
    assert asyncio.run(bot.send_link(w8.LINKS[0], -0.001, "sell"))
    assert v.ws.sent[-1]["quantity"] == 4


def test_no_heartbeat_inside_the_opening_auction():
    t = w8.Week8Trader()
    t.taker = 0.04
    t._n = 1000
    t.in_auction = True
    book = Book({"INTC": (30.00, 30.03)})
    assert t._quiet(book, Pf()) is None and not t._heartbeat_sent
    t.in_auction = False
    assert t._quiet(book, Pf()).symbol == "INTC"


def test_a_venue_halt_takes_that_venue_out_of_the_route():
    bot = make_bot(n_venues=2)
    feed_quotes(bot, "GOOGL", 160.0, 160.3)
    v0, v1 = bot.venues
    v0._on_event(SessionEvent(event="TRADING_HALT", message="", data={"symbol": "GOOGL"}))
    assert asyncio.run(bot.send_link(w8.LINKS[0], 0.001, "buy"))
    assert not v0.ws.sent and v1.ws.sent                  # 7 bp venue halted: the 8 bp one gets it
    v0._on_event(SessionEvent(event="TRADING_RESUMED", message="", data={"symbol": "GOOGL"}))
    bot._last_link.clear()
    assert asyncio.run(bot.send_link(w8.LINKS[0], 0.001, "buy"))
    assert v0.ws.sent


def test_primary_link_sells_count_what_is_in_flight():
    bot = make_bot(n_venues=0)
    feed_quotes(bot, "TSLA", 255.0, 255.6)
    bot.portfolio.positions = {"TSLA": 8}
    assert asyncio.run(bot.send_link(w8.LINKS[2], 0.001, "sell"))
    assert bot._ws.sent[-1]["quantity"] == 5
    bot._last_link.clear()
    assert asyncio.run(bot.send_link(w8.LINKS[2], 0.001, "sell"))
    assert bot._ws.sent[-1]["quantity"] == 3              # 8 held, 5 already in flight


# ── event trades on the cheap venue ──────────────────────────────────────────
def test_event_buy_on_the_cheapest_venue_then_exit_after_the_ramp():
    bot = make_bot(n_venues=2)
    for v in bot.venues:
        v.cash = 37_500.0
    feed_quotes(bot, "NFLX", 500.0, 500.4)
    n = asyncio.run(bot.event_trade({"symbol": "NFLX", "affected": ["NFLX"], "pct": 0.06,
                                     "ramp_ticks": 10, "market_wide": False}))
    v0 = bot.venues[0]
    assert n == 1 and len(v0.ws.sent) == 1 and not bot.venues[1].ws.sent
    o = v0.ws.sent[0]
    assert (o["side"], o["symbol"]) == ("buy", "NFLX") and o["price"] == pytest.approx(500.4 * 1.003, abs=0.01)
    assert o["quantity"] == int(5000 / (500.4 * (1 + 0.003 + v0.taker)))
    me = config.TEAM_ID
    v0._on_fill(TradeExecution(trade_id="t", symbol="NFLX", price=500.5, quantity=o["quantity"], buyer_id=me,
                               seller_id="mm", aggressor="buy", fee=1.0, taker_id=me, maker_id="mm"))
    asyncio.run(v0.close_strays(hold_s=0.0))
    assert len(v0.ws.sent) == 1                            # still inside the ramp: hold
    v0.stray["NFLX"]["at"] -= 10 * w8.EVENT_TICK_S + 1
    v0.books["NFLX"] = (530.0, 530.4)
    asyncio.run(v0.close_strays(hold_s=0.0))
    assert v0.ws.sent[-1]["side"] == "sell" and v0.ws.sent[-1]["quantity"] == o["quantity"]


def test_event_sell_only_what_the_venue_holds_and_market_wide_caps(monkeypatch):
    monkeypatch.setattr(w8, "EVENT_SHORTS", False)
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v.cash = 37_500.0
    syms = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "NFLX"]
    for s in syms:
        feed_quotes(bot, s, 100.0, 100.05)
    v.positions = {s: 4 for s in syms}
    v._tokens = 10.0
    n = asyncio.run(bot.event_trade({"affected": syms, "pct": -0.025, "ramp_ticks": 15, "market_wide": True}))
    assert n == w8.EVENT_MAX_SYMS
    assert all(o["side"] == "sell" and o["quantity"] == 4 for o in v.ws.sent)


def test_event_too_small_for_the_cost_is_skipped():
    bot = make_bot(n_venues=1)
    bot.venues[0].cash = 37_500.0
    feed_quotes(bot, "AAPL", 100.0, 101.0)                 # 1 % spread
    assert asyncio.run(bot.event_trade({"symbol": "AAPL", "affected": ["AAPL"], "pct": 0.015})) == 0


def test_event_trades_follow_each_venues_own_calendar():
    bot = make_bot(n_venues=2)
    for v in bot.venues:
        v.cash = 37_500.0
    feed_quotes(bot, "NFLX", 500.0, 500.4)
    v0, v1 = bot.venues
    v1._on_event(SessionEvent(event="CALENDAR_EVENT", message="NFLX +6%",
                              data={"symbol": "NFLX", "affected": ["NFLX"], "pct": 0.06, "ramp_ticks": 10}))
    (venue, d), = list(bot._event_q)
    assert venue is v1
    bot._event_q.clear()
    assert asyncio.run(bot.event_trade(d, only=v1)) == 1
    assert v1.ws.sent and not v0.ws.sent                   # v0 is cheaper, but its event has not fired


def test_event_sell_may_go_short_unless_the_venue_has_ssr():
    bot = make_bot(n_venues=1)
    v = bot.venues[0]
    v.cash = 37_500.0
    feed_quotes(bot, "AAPL", 100.0, 100.05)
    feed_quotes(bot, "MSFT", 100.0, 100.05)
    v.positions = {"AAPL": 4, "MSFT": 4}
    v.no_short.add("MSFT")
    v._tokens = 10.0
    asyncio.run(bot.event_trade({"affected": ["AAPL", "MSFT"], "pct": -0.025, "market_wide": True}))
    q = {o["symbol"]: o["quantity"] for o in v.ws.sent}
    assert q["AAPL"] == int(4000 / 100.0) and q["MSFT"] == 4
