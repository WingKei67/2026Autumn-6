"""Finale: the tell rule, the news model, the overlay and the futures guard.

Run:  PYTHONPATH=engine:. pytest tests/test_trader_finale.py -v
"""
from __future__ import annotations

import asyncio
import time

import pytest
from shared.messages import BookSnapshot, SessionEvent, Signal, TradeExecution
from trader import config

import team.trader_finale as fin
from team.finale_news import NewsModel, lexicon_score, skeleton
from team.finale_tells import TellTracker, rule
from team.risk import PRIMARY


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


# ── the tell rule ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("qty,side,prev,want", [
    (1, 1, 1, 1), (1, 1, -1, -1), (8, -1, 1, 1),         # W = p
    (2, 1, 1, -1), (7, -1, -1, 1),                       # W = -p
    (3, 1, -1, 1), (3, 1, 1, 0),                         # q3: acts only against p, W = side
    (5, -1, 1, 1), (5, -1, -1, 0),                       # q5: acts only against p, W = -side
    (4, 1, 1, -1), (4, 1, -1, 0),                        # q4: acts only with p, W = -side
    (6, -1, -1, -1), (6, -1, 1, 0),                      # q6: acts only with p, W = side
    (1, 1, 0, -1), (2, 1, 0, 1), (3, 1, 0, 1), (4, 1, 0, 0),   # no previous tell: p = -side
    (9, 1, 1, 0),
])
def test_rule_table(qty, side, prev, want):
    assert rule(qty, side, prev) == want


def test_tracker_merges_one_order_and_keeps_history_per_symbol():
    tr = TellTracker()
    assert tr.on_print("AAPL", 1, 2, 10.0) == []
    assert tr.on_print("AAPL", 1, 1, 10.05) == []         # same order: 3 shares
    assert tr.poll(10.1) == []                             # not quiet yet
    (x,) = tr.poll(10.4)
    assert (x.qty, x.side, x.prev, x.direction) == (3, 1, -1, 1)
    tr.on_print("AAPL", 1, 12, 13.0)                       # the desk working: no tell, no history
    tr.on_print("AAPL", 1, 5, 13.02)                       # same order -> 17 shares
    assert tr.poll(14.0) == []
    tr.on_print("MSFT", -1, 1, 20.0)                       # another symbol: its own history
    (y,) = tr.poll(21.0)
    assert (y.symbol, y.prev, y.direction) == ("MSFT", 1, 1)
    tr.on_print("AAPL", -1, 1, 30.0)
    (z,) = tr.poll(31.0)
    assert (z.prev, z.direction) == (1, 1)                  # p = the 3-share buy
    tr.reset()
    tr.on_print("AAPL", -1, 1, 40.0)
    assert tr.poll(41.0)[0].prev == 1                       # fresh session: p = -side


def test_a_new_print_closes_the_quiet_order_first():
    tr = TellTracker()
    tr.on_print("AMD", 1, 4, 0.0)
    out = tr.on_print("AMD", 1, 6, 5.0)
    assert [t.qty for t in out] == [4]


# ── news ────────────────────────────────────────────────────────────────────
def test_skeleton_slots_and_self_other():
    assert skeleton("Tesla cuts capex plan; Meta seen losing orders", "META") == \
        "OTHER cuts capex plan SELF seen losing orders"
    assert skeleton("Apple Q2: revenue $4.9B vs $4.5B expected, EPS $1.17 misses", "AAPL") == \
        "SELF QN revenue N b vs N b expected eps N misses"
    assert skeleton("Halsted Securities moves AMD target to $601 from $629, keeps neutral", "AMD") == \
        "BROKER moves SELF target to N from N keeps neutral"


def test_table_scores_seen_skeletons_exactly():
    m = NewsModel()
    assert len(m.table) >= 150, "run scripts/finale_build_news.py first"
    assert m.score("Kinzie Research raises Amazon price target to $189, reiterates outperform",
                   "AMZN")[:2] == (1.0, "table")
    assert m.score("AMD beats on revenue, misses on margin, cuts guidance", "AMD")[:2] == (-1.0, "table")
    assert m.score("Netflix to hold investor day in Tel Aviv next month", "NFLX")[:2] == (0.0, "table")


@pytest.mark.parametrize("text,sym,sign", [
    ("Intel wins record government order, shares jump", "INTC", 1),
    ("Intel recalls laptops after fire; regulators open probe", "INTC", -1),
    ("Intel to hold annual meeting virtually on Monday", "INTC", 0),
    ("Fears of weak Intel margins prove unfounded", "INTC", 1),
    ("Intel tops estimates but profit warning overshadows", "INTC", -1),
])
def test_lexicon_fallback(text, sym, sign):
    s = lexicon_score(skeleton(text, sym))
    assert (s >= 0.5) - (s <= -0.5) == sign


def test_scoring_is_fast():
    m = NewsModel()
    t0 = time.perf_counter()
    for _ in range(1000):
        m.score("Microsoft guidance tops Street view as orders accelerate", "MSFT")
    assert (time.perf_counter() - t0) / 1000 < 1e-3


# ── the bot ─────────────────────────────────────────────────────────────────
class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(raw)


def _bot(holdings=None):
    owner = fin.FinaleTrader()
    bot = fin.FinaleBot(owner, [])
    bot._ws = _WS()
    bot._session_open, bot.auction = True, False
    bot._open_t = time.monotonic() - 1000
    bot.portfolio.cash = 300_000.0
    bot.portfolio.positions = dict(holdings or {"AAPL": 50, "MSFT": 50})
    owner.books_ready = True
    bot.risk.on_connect(PRIMARY)
    bot.risk.set_start_nw(300_000.0)
    for sym, mid in (("AAPL", 300.0), ("MSFT", 480.0), ("ARENA10", 5000.0)):
        snap = BookSnapshot(symbol=sym, bids=[[mid - 0.05, 40]], asks=[[mid + 0.05, 40]],
                            mid_price=mid, spread=0.1, ref_price=mid)
        bot.market.update_book(snap)
        bot.risk.on_quote(PRIMARY, sym, mid - 0.05, mid + 0.05, mid)
    bot._tokens = 10.0
    return bot, owner


def _orders(bot):
    import json
    return [json.loads(r) for r in bot._ws.sent if '"place_order"' in r]


def _desk(sym, side, qty, price=300.0):
    buy = side > 0
    return TradeExecution(trade_id="d", symbol=sym, price=price, quantity=qty,
                          buyer_id="house_desk" if buy else "mm", seller_id="mm" if buy else "house_desk",
                          aggressor="buy" if buy else "sell", fee=0.0, taker_id="house_desk", maker_id="mm")


def _fill(sym, side, qty, price):
    buy = side == "buy"
    return TradeExecution(trade_id="f", symbol=sym, price=price, quantity=qty,
                          buyer_id="t3" if buy else "mm", seller_id="mm" if buy else "t3",
                          aggressor=side, fee=0.0, taker_id="t3", maker_id="mm")


def test_tell_is_traded_then_closed(monkeypatch):
    bot, owner = _bot()
    owner.taker = 0.0001                                  # a cheap venue: take the edge
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot._on_trade(_desk("AAPL", 1, 3))                    # q3, no history: desk BUYS in 3 ticks
    t0 = time.monotonic()
    asyncio.run(bot.finale_step(t0 + 0.3))
    (o,) = _orders(bot)
    assert (o["symbol"], o["side"], o["quantity"], o["order_type"]) == ("AAPL", "buy", fin.TELL_QTY, "ioc")
    assert o["price"] >= 300.05
    bot._on_trade(_fill("AAPL", "buy", fin.TELL_QTY, 300.05))
    assert bot.ov_net["AAPL"] == fin.TELL_QTY
    asyncio.run(bot.finale_step(t0 + 1.0))
    assert len(_orders(bot)) == 1                          # holding
    asyncio.run(bot.finale_step(t0 + 0.3 + fin.TELL_HOLD_S + 0.1))
    o2 = _orders(bot)[-1]
    assert (o2["side"], o2["quantity"]) == ("sell", fin.TELL_QTY)
    bot._on_trade(_fill("AAPL", "sell", fin.TELL_QTY, 299.95))
    assert bot.ov_net["AAPL"] == 0
    assert bot.fstats["tell_sent"] == 1 and bot.fstats["taken"] == 1


def test_tell_is_only_shown_when_the_taker_fee_eats_the_edge(monkeypatch):
    bot, owner = _bot(holdings={})                        # no inventory: a shown sell still goes out
    owner.taker = 0.04                                    # the hosted primary: 400 bp
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot._on_trade(_desk("AAPL", -1, 3))                   # q3 sell, no history: desk SELLS
    t0 = time.monotonic()
    asyncio.run(bot.finale_step(t0 + 0.3))
    (o,) = _orders(bot)
    assert (o["side"], o["quantity"], o["order_type"]) == ("sell", fin.TELL_QTY, "ioc")
    assert o["price"] > 300.05                            # behind our own touch: cannot fill
    assert not bot.ov_legs and bot.fstats["shown"] == 1
    asyncio.run(bot.finale_step(t0 + 0.3 + fin.TELL_HOLD_S + 1))
    assert len(_orders(bot)) == 1                         # nothing to close


def test_no_view_tell_is_not_traded(monkeypatch):
    bot, owner = _bot()
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot._on_trade(_desk("AAPL", 1, 4))                    # q4 with no history: means nothing
    asyncio.run(bot.finale_step(time.monotonic() + 0.3))
    assert _orders(bot) == [] and bot.fstats["tells"] == 1


def test_strategy_fills_do_not_count_as_overlay():
    bot, _ = _bot()
    bot._on_trade(_fill("AAPL", "buy", 5, 300.0))
    assert bot.ov_net.get("AAPL", 0) == 0


@pytest.mark.parametrize("taker,shown", [(0.0005, False), (0.04, True)])
def test_news_on_the_primary_trades_its_direction_and_skips_neutral(taker, shown):
    bot, owner = _bot()
    owner.taker = taker
    ev = SessionEvent(event="NEWS", message="x", data={
        "symbol": "MSFT", "headline": "Microsoft cuts full-year guidance after weak Q3",
        "source": "Meridian Wire", "id": "n-1"})
    asyncio.run(bot._on_session_event(ev))
    asyncio.run(bot._on_session_event(ev))                 # a repeat of the same id is ignored
    neutral = SessionEvent(event="NEWS", message="y", data={
        "symbol": "AAPL", "headline": "Apple names new CFO", "id": "n-2"})
    asyncio.run(bot._on_session_event(neutral))
    asyncio.run(bot.finale_step())
    (o,) = _orders(bot)
    assert (o["symbol"], o["side"], o["quantity"]) == ("MSFT", "sell", fin.NEWS_QTY)
    assert (o["price"] > 480.05) == shown                 # shown: behind the ask; taken: at the bid
    assert bot.fstats["news"] == 2 and bot.fstats["news_dir"] == 1


def test_futures_never_leave_the_bot():
    bot, owner = _bot()
    assert not owner.tradeable("ARENA10")
    asyncio.run(bot._place_order(Signal(symbol="ARENA10", side="buy", quantity=1, price=5000.05)))
    assert not asyncio.run(bot._send_primary_ioc("ARENA10", "buy", 1, 5000.05, "test"))
    bot._on_trade(_desk("ARENA10", 1, 3, 5000.0))          # desk prints on the future: ignored
    news = SessionEvent(event="NEWS", message="x", data={"symbol": "ARENA10",
                        "headline": "Index futures jump on strong demand", "id": "n-9"})
    asyncio.run(bot._on_session_event(news))
    asyncio.run(bot.finale_step(time.monotonic() + 0.5))
    assert _orders(bot) == []
    v = fin.FinaleVenueClient("ws://localhost:8773", bot)
    assert not asyncio.run(v.send_ioc("ARENA10", "buy", 1, 5000.0, "test"))


def test_a_shown_buy_is_not_blocked_by_the_exposure_limits(monkeypatch):
    bot, owner = _bot(holdings={"AAPL": 400, "MSFT": 300})      # ~$264k long: above max net
    owner.taker = 0.04
    monkeypatch.setattr(owner, "muted", lambda *a, **k: False)
    bot._on_trade(_desk("AAPL", 1, 3))                    # desk BUYS
    asyncio.run(bot.finale_step(time.monotonic() + 0.3))
    (o,) = _orders(bot)
    assert (o["side"], o["quantity"]) == ("buy", fin.TELL_QTY) and o["price"] < 299.95
    bot.risk.killed = True                                # the kill switch still stops it
    bot._on_trade(_desk("MSFT", 1, 3, 480.0))
    asyncio.run(bot.finale_step(time.monotonic() + 0.3))
    assert len(_orders(bot)) == 1


def test_lead_lag_links_are_off_in_the_finale():
    bot, _ = _bot()
    ln = bot.links[0]
    assert not asyncio.run(bot.send_link(ln, 0.001, "sell"))
    assert _orders(bot) == []


class _NoQuoteVenue:
    """A venue that cannot carry the view: no quote for the symbol."""
    name, halted, no_short, positions = "feed-8767", set(), set(), {}

    def ready(self): return True
    def has_token(self): return True
    def quote(self, sym): return None, None


def test_venue_news_it_cannot_carry_is_shown_on_the_primary_and_blocks_nothing():
    bot, owner = _bot()
    owner.taker = 0.04
    t = time.monotonic()
    bot._news_q.append((t, _NoQuoteVenue(), "AAPL", "sell", -1.0, "Apple cuts outlook"))
    bot._news_q.append((t, None, "MSFT", "buy", 1.0, "Microsoft beats"))
    asyncio.run(bot.finale_step(t + 0.1))
    got = sorted((o["symbol"], o["side"]) for o in _orders(bot))
    assert got == [("AAPL", "sell"), ("MSFT", "buy")]
    assert bot.fstats["news_sent"] == 2 and not bot._news_q


def test_flash_fades_are_skipped_on_a_dear_venue(monkeypatch):
    bot, owner = _bot()
    seen = []
    monkeypatch.setattr(fin.Week10Trader, "on_flash", lambda self, data: seen.append(data["symbol"]))
    owner.taker = 0.04                                    # the hosted primary: 400 bp
    owner.on_flash({"symbol": "AAPL", "pct": 0.015, "revert_ticks": 3})
    assert seen == []
    owner.taker = 0.001                                   # a cheap venue: week 7's fade runs
    owner.on_flash({"symbol": "AAPL", "pct": 0.015, "revert_ticks": 3})
    assert seen == ["AAPL"]
