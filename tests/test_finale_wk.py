"""Finale (Phase 5 Part A): desk tells, the NEWS tape, the ARENA-10 flat policy, and the real bot's order path.

Run:  PYTHONPATH=engine:. pytest tests/test_finale_wk.py -v      (offline: no exchange, no network)
"""
from __future__ import annotations

import asyncio
import json
from collections import deque

import pytest
from trader import config

import team.trader_finale_wk as tf
from team.decision_log import DecisionLog
from team.finale_wk import (
    DESK_ID,
    DeskTellModel,
    DeskTellTracker,
    FinaleBrain,
    FinaleConfig,
    NewsDeduper,
    NewsModel,
    is_future,
)
from team.risk import PRIMARY, RiskLimits

RULE = {1: 0, 2: 0, 3: 1, 4: -1, 5: -1, 6: 1, 7: 0, 8: 0}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "fin_seat")


@pytest.fixture(scope="module")
def news() -> NewsModel:
    return NewsModel.load()


# ── the desk model and tracker ──────────────────────────────────────────────
def test_shipped_desk_model_is_the_size_rule():
    m = DeskTellModel.load()
    assert m.rule == RULE and m.max_qty == 8
    assert m.confidence(3) > 0.8 and m.confidence(1) < 0.55


@pytest.mark.parametrize("qty,side,expected", [
    (3, 1, 1), (6, 1, 1), (3, -1, -1),          # same direction
    (4, 1, -1), (5, 1, -1), (5, -1, 1),         # opposite direction
    (1, 1, 0), (2, -1, 0), (7, 1, 0), (8, -1, 0),   # no usable view
    (9, 1, 0), (0, 1, 0), (3, 0, 0),            # not a tell / bad side
])
def test_desk_predict(qty, side, expected):
    assert DeskTellModel(RULE).predict(qty, side) == expected


def test_tracker_sums_split_fills_and_ignores_large_orders_and_others():
    tr = DeskTellTracker(group_s=0.15)
    tr.on_print("v", "AAPL", DESK_ID, "mm", 3, now=10.00)      # one desk buy walking two levels: 3 + 2 = 5
    tr.on_print("v", "AAPL", DESK_ID, "mm", 2, now=10.01)
    tr.on_print("v", "MSFT", "mm", DESK_ID, 13, now=10.00)     # a working order: not a tell
    tr.on_print("v", "NFLX", "a", "b", 4, now=10.00)          # not the desk
    tr.on_print("v", "META", DESK_ID, DESK_ID, 3, now=10.00)  # a self-cross is not a signal
    assert tr.flush(now=10.10) == []                          # groups still open
    tells = tr.flush(now=10.20)
    assert [(t.symbol, t.side, t.qty, t.n_prints) for t in tells] == [("AAPL", 1, 5, 2)]


def test_tracker_separates_venues_sides_and_later_ticks():
    tr = DeskTellTracker(group_s=0.15)
    tr.on_print("v1", "AMD", DESK_ID, "mm", 3, now=1.0)
    tr.on_print("v2", "AMD", DESK_ID, "mm", 3, now=1.0)
    tr.on_print("v1", "AMD", "mm", DESK_ID, 4, now=1.0)
    tr.on_print("v1", "AMD", DESK_ID, "mm", 6, now=2.0)        # a new tick: a new group (the old one closes first)
    got = sorted((t.venue, t.side, t.qty) for t in tr.flush(now=3.0))
    assert got == [("v1", -1, 4), ("v1", 1, 3), ("v1", 1, 6), ("v2", 1, 3)]


def test_brain_turns_tells_into_actions_with_deadlines(news):
    b = FinaleBrain(FinaleConfig(desk_deadline_s=1.5), DeskTellModel(RULE), news)
    for qty, buyer, seller in ((3, DESK_ID, "mm"), (4, DESK_ID, "mm"), (1, DESK_ID, "mm")):
        b.on_print("primary", {3: "AAPL", 4: "MSFT", 1: "TSLA"}[qty], buyer, seller, qty, now=5.0)
    acts = {a.symbol: a for a in b.poll(now=5.3)}
    assert acts["AAPL"].side == "buy" and acts["MSFT"].side == "sell" and "TSLA" not in acts
    assert acts["AAPL"].deadline == pytest.approx(6.5) and acts["AAPL"].mode == "take"
    assert b.stats["desk_tells"] == 3 and b.stats["desk_views"] == 2 and b.stats["desk_abstain"] == 1


def test_desk_prints_on_a_future_are_ignored(news):
    b = FinaleBrain(FinaleConfig(), DeskTellModel(RULE), news)
    b.on_print("primary", "ARENA10", DESK_ID, "mm", 3, now=1.0)
    assert b.poll(now=2.0) == []


# ── news ────────────────────────────────────────────────────────────────────
def test_news_template_lexicon_and_abstain(news):
    assert news.direction("Netflix opens new office in Austin")[0] == 0           # practice template: neutral
    assert news.direction("AMD raises full-year guidance after strong Q4")[0] == 1
    assert news.direction("Tesla operating income drops 3.2%, missing every estimate")[0] == -1
    d, conf, tier = news.direction("Nvidia faces regulatory probe over chip exports")
    assert d == -1 and tier in ("lexicon+model", "template")
    assert news.direction("")[0] == 0 and news.direction("   ")[0] == 0


def test_news_masks_company_names(news):
    assert news.normalize("Netflix's margin") == news.normalize("Tesla margin")


def test_dedup_by_id_and_by_text():
    d = NewsDeduper(window_s=60)
    assert not d.seen("v", "n1", "AAPL", "x", 0.0)
    assert d.seen("v", "n1", "AAPL", "y", 1.0)                    # same id
    assert d.seen("v", "n2", "AAPL", "x", 2.0)                    # same symbol + text
    assert not d.seen("w", "n1", "AAPL", "x", 3.0)                # another venue's tape
    assert not d.seen("v", "n3", "AAPL", "x", 100.0)              # outside the window


def test_brain_news_throttle_dup_bad_and_futures(news):
    b = FinaleBrain(FinaleConfig(news_max_per_min=2), DeskTellModel(RULE), news)
    hd = "AMD raises full-year guidance after strong Q4"
    assert b.on_news("primary", {"symbol": "AMD", "headline": hd, "id": "1"}, now=0.0).side == "buy"
    assert b.on_news("primary", {"symbol": "AMD", "headline": hd, "id": "1"}, now=0.1) is None
    assert b.on_news("primary", {"symbol": "ARENA10", "headline": hd, "id": "2"}, now=0.2) is None
    assert b.on_news("primary", {"symbol": "", "headline": hd, "id": "3"}, now=0.3) is None
    assert b.on_news("primary", {"symbol": "TSLA", "headline": "Tesla raises full-year guidance", "id": "4"},
                     now=0.4) is not None
    assert b.on_news("primary", {"symbol": "NVDA", "headline": "Nvidia raises full-year guidance", "id": "5"},
                     now=0.5) is None                              # 2 per minute
    assert b.stats["news_dup"] == 1 and b.stats["news_bad"] == 2 and b.stats["news_throttled"] == 1


def test_config_from_env():
    c = FinaleConfig.from_env({"FINALE_DESK_QTY": "2", "FINALE_NEWS_ON": "0", "FINALE_DESK_MODE": "take"})
    assert c.desk_qty == 2 and c.news_on is False and c.desk_mode == "take"


def test_is_future():
    assert is_future("ARENA10") and not is_future("AAPL")
    assert is_future("XFUT", {"XFUT": "future"}) and not is_future("MSFT", {"MSFT": "equity"})


# ── ARENA-10: flat ──────────────────────────────────────────────────────────
def _risk():
    r = tf.FinaleRiskManager(RiskLimits(), team_id="fin_seat")
    r.on_connect(PRIMARY)
    r.set_start_nw(150_000.0)
    r.on_quote(PRIMARY, "ARENA10", 99.9, 100.1, 100.0)
    r.on_quote(PRIMARY, "AAPL", 199.9, 200.1, 200.0)
    return r


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_futures_flat_policy_blocks_opening(side):
    d = _risk().check(PRIMARY, "ARENA10", side, 1, 100.0, {PRIMARY: {}})
    assert not d.ok and d.reason == "futures flat policy"


def test_futures_flat_policy_allows_only_reducing_to_flat():
    r = _risk()
    assert r.check(PRIMARY, "ARENA10", "sell", 5, 99.9, {PRIMARY: {"ARENA10": 3}}).qty == 3   # never through zero
    assert not r.check(PRIMARY, "ARENA10", "buy", 1, 100.1, {PRIMARY: {"ARENA10": 3}}).ok
    assert r.check(PRIMARY, "AAPL", "buy", 1, 200.1, {PRIMARY: {}}).ok                          # equities untouched


# ── the real bot, fake transport ────────────────────────────────────────────
class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def orders(self):
        return [o for o in self.sent if o.get("type") == "place_order"]


def _bot(tmp_path, **cfg):
    t = tf.FinaleTrader(RiskLimits(), cfg=FinaleConfig(**cfg))
    t.dlog = DecisionLog(tmp_path / "d.jsonl", tick=lambda: t._n)
    bot = tf.FinaleBot(t, [])
    bot._pending_news = deque()
    bot._ws = _WS()
    bot._session_open, bot.auction = True, False
    bot.portfolio.cash = 150_000.0
    t.books_ready = True
    bot.risk.on_connect(PRIMARY)
    bot.risk.set_start_nw(150_000.0)
    return bot, t


def _book(sym, bid, ask, asset="equity"):
    return json.dumps({"type": "book_snapshot", "symbol": sym, "bids": [[bid, 50]], "asks": [[ask, 50]],
                       "mid_price": (bid + ask) / 2, "spread": ask - bid, "ref_price": (bid + ask) / 2,
                       "asset_type": asset})


def _print(sym, qty, buyer, seller, i=0):
    return json.dumps({"type": "trade_execution", "trade_id": f"t{i}", "symbol": sym, "price": 100.0,
                       "quantity": qty, "buyer_id": buyer, "seller_id": seller,
                       "aggressor": "buy" if buyer == DESK_ID else "sell", "fee": 0.0})


def _news_frame(sym, headline, nid="n1"):
    return json.dumps({"type": "session_event", "event": "NEWS", "message": headline,
                       "data": {"symbol": sym, "headline": headline, "source": "Wire", "tick": 1, "id": nid}})


def _run(coro):
    return asyncio.run(coro)


def test_desk_tell_becomes_a_touch_ioc_on_the_primary(tmp_path):
    bot, t = _bot(tmp_path)

    async def go():
        await bot.handle_frame(_book("AAPL", 199.9, 200.1))
        await bot.handle_frame(_book("MSFT", 399.8, 400.2))
        await bot.handle_frame(_print("AAPL", 3, DESK_ID, "mm", 1))     # 3B -> buy
        await bot.handle_frame(_print("MSFT", 4, DESK_ID, "mm", 2))     # 4B -> sell (no inventory needed)
        await asyncio.sleep(0.2)
        return await bot.finale_step()
    assert _run(go()) == 2
    got = {(o["symbol"], o["side"], o["price"], o["order_type"], o["quantity"]) for o in bot._ws.orders()}
    assert got == {("AAPL", "buy", 199.9, "ioc", 1), ("MSFT", "sell", 400.2, "ioc", 1)}   # our own side: takes nothing
    t.dlog.flush()
    lines = [json.loads(x) for x in (tmp_path / "d.jsonl").read_text().splitlines()]
    fin = [x for x in lines if x["kind"] == "finale"]
    assert {x["symbol"] for x in fin} == {"AAPL", "MSFT"} and all(x["sent"] for x in fin)


@pytest.mark.parametrize("killed,auction,books_ready", [(True, False, True), (False, True, True), (False, False, False)])
def test_no_desk_order_when_killed_in_auction_or_books_unknown(tmp_path, killed, auction, books_ready):
    bot, t = _bot(tmp_path)
    if killed:
        bot.risk.kill("test")
    bot.auction, t.books_ready = auction, books_ready

    async def go():
        await bot.handle_frame(_book("AAPL", 199.9, 200.1))
        await bot.handle_frame(_print("AAPL", 3, DESK_ID, "mm"))
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert bot._ws.orders() == []


def test_no_order_without_a_two_sided_book_or_with_a_stale_one(tmp_path, monkeypatch):
    bot, t = _bot(tmp_path)

    async def go():
        await bot.handle_frame(json.dumps({"type": "book_snapshot", "symbol": "AAPL", "bids": [], "asks": [],
                                           "mid_price": 0, "spread": 0}))
        await bot.handle_frame(_print("AAPL", 3, DESK_ID, "mm"))
        await asyncio.sleep(0.2)
        await bot.finale_step()
        await bot.handle_frame(_book("TSLA", 299.9, 300.1))
        bot.book_t["TSLA"] -= 60                                     # the feed stopped a minute ago
        await bot.handle_frame(_print("TSLA", 3, DESK_ID, "mm"))
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert bot._ws.orders() == [] and bot.fin["no_quote"] == 1 and bot.fin["stale"] == 1


def test_a_late_tell_is_dropped(tmp_path):
    bot, _ = _bot(tmp_path, desk_deadline_s=0.0)

    async def go():
        await bot.handle_frame(_book("AAPL", 199.9, 200.1))
        await bot.handle_frame(_print("AAPL", 3, DESK_ID, "mm"))
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert bot._ws.orders() == [] and bot.fin["late"] == 1


def test_arena10_never_gets_an_order(tmp_path):
    bot, _ = _bot(tmp_path)

    async def go():
        await bot.handle_frame(_book("ARENA10", 99.9, 100.1, asset="future"))
        await bot.handle_frame(_print("ARENA10", 3, DESK_ID, "mm"))
        await bot.handle_frame(_news_frame("ARENA10", "ARENA-10 index raises full-year guidance"))
        await asyncio.sleep(0.2)
        await bot.finale_step()
        return await bot._send_finale_primary("ARENA10", "buy", 1, 100.1, "test", "strategy")
    assert _run(go()) is False
    assert bot._ws.orders() == [] and bot.risk.asset_types.get("ARENA10") == "future"


def test_news_buy_on_a_cheap_venue_takes_and_is_closed_after_the_hold(tmp_path):
    bot, t = _bot(tmp_path, news_hold_s=0.0)
    bot.risk.taker[PRIMARY] = 0.0005                                 # 5 bp: cheap enough to cross

    async def go():
        await bot.handle_frame(_book("AMD", 99.9, 100.1))
        await bot.handle_frame(_news_frame("AMD", "AMD raises full-year guidance after strong Q4"))
        await bot.finale_step()
        bot.portfolio.positions["AMD"] = 5                           # the IOC filled
        await asyncio.sleep(0.01)
        await bot.finale_step()
    _run(go())
    o = bot._ws.orders()
    assert [(x["side"], x["price"], x["quantity"]) for x in o] == [("buy", 100.1, 5), ("sell", 99.9, 5)]
    assert bot.fin["exits"] == 1


def test_news_on_a_dear_venue_states_the_view_at_the_touch(tmp_path):
    bot, _ = _bot(tmp_path)
    bot.risk.taker[PRIMARY] = 0.02                                   # 200 bp: do not cross

    async def go():
        await bot.handle_frame(_book("TSLA", 299.9, 300.1))
        await bot.handle_frame(_news_frame("TSLA", "Tesla operating income drops 3.2%, missing every estimate"))
        await bot.finale_step()
    _run(go())
    assert [(x["side"], x["price"]) for x in bot._ws.orders()] == [("sell", 300.1)]


def test_neutral_and_duplicate_headlines_send_nothing(tmp_path):
    bot, _ = _bot(tmp_path)

    async def go():
        await bot.handle_frame(_book("NFLX", 79.9, 80.1))
        await bot.handle_frame(_news_frame("NFLX", "Netflix opens new office in Austin", "a"))
        await bot.handle_frame(_news_frame("NFLX", "Netflix raises full-year guidance", "b"))
        await bot.handle_frame(_news_frame("NFLX", "Netflix raises full-year guidance", "b"))
        await bot.finale_step()
    _run(go())
    assert len(bot._ws.orders()) == 1 and bot.brain.stats["news_dup"] == 1


class _FrameWS:
    """A secondary venue's socket: yields queued frames, records what is sent."""

    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def test_secondary_venue_feeds_tells_and_news_and_gets_the_order(tmp_path):
    bot, _ = _bot(tmp_path)
    v = tf.FinaleVenueClient("ws://localhost:8773", bot)
    bot.venues = [v]
    v.ws = _FrameWS([_book("AMD", 99.9, 100.1), _print("AMD", 6, "mm", DESK_ID),     # 6S -> sell
                     _book("NVDA", 199.9, 200.1),
                     _news_frame("NVDA", "Nvidia raises full-year guidance", "z")])
    v.connected, v.taker = True, 0.02

    async def go():
        await v.listen()
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    sent = {(o["symbol"], o["side"], o["price"]) for o in v.ws.sent}
    assert sent == {("AMD", "sell", 100.1), ("NVDA", "buy", 199.9)}
    assert bot._ws.orders() == []                                     # nothing leaked to the primary


def test_finale_preset_disables_week8_links_and_base_strategy(tmp_path):
    bot, t = _bot(tmp_path)
    assert bot.links == () and tf.BASE_STRATEGY is False
    assert t._decide(bot.market, bot.portfolio) is None


def test_state_line_carries_finale_counters(tmp_path):
    bot, _ = _bot(tmp_path)
    st = bot.state()
    assert {"desk_tells", "news_in", "sent", "late", "futures"} <= set(st["finale"])


def test_link_pass_survives_the_empty_link_set_with_a_secondary_venue(tmp_path):
    """W8's loop did max(ln.lag for ln in links): a ValueError on the finale preset (no links) as soon as a
    secondary venue is connected. The finale pass uses the news hold instead, and closes a stray news fill."""
    bot, _ = _bot(tmp_path, news_hold_s=0.0)
    v = tf.FinaleVenueClient("ws://localhost:8773", bot)
    v.ws, v.connected, v.taker = _FrameWS([]), True, 0.0005
    bot.venues = [v]
    bot.risk.on_connect(v.name)
    v.books["AMD"] = (99.9, 100.1)
    bot.risk.set_venue_ref(v.name, "AMD", 100.0)   # live, every venue snapshot carries it (listen() sets it)
    v.positions["AMD"] = 5
    v.link_net["AMD"] = 5                     # a news fill on this venue
    v.stray["AMD"] = {"at": 0.0, "tries": 0, "last": 0.0}
    _run(bot._link_pass())
    assert [(o["side"], o["quantity"]) for o in v.ws.sent] == [("sell", 5)]


def test_no_ipo_indication_in_the_finale_preset(tmp_path):
    bot, t = _bot(tmp_path)
    assert t.on_ipo("NEWCO", 20.0, 24.0, 5000, {}) is None


def test_calendar_event_trades_are_off_in_the_finale_preset(tmp_path):
    bot, _ = _bot(tmp_path)
    called = []

    async def fake_event_trade(d, only=None):
        called.append(d)
        return 1
    bot.event_trade = fake_event_trade
    bot._event_q.append((None, {"symbol": "AAPL", "pct": 0.05}))
    _run(bot._link_pass())
    assert called == [] and not bot._event_q


def test_desk_takes_one_share_only_on_a_cheap_venue(tmp_path):
    bot, _ = _bot(tmp_path)
    cheap = tf.FinaleVenueClient("ws://localhost:8773", bot)
    dear = tf.FinaleVenueClient("ws://localhost:8767", bot)
    cheap.ws = _FrameWS([_book("AMD", 99.9, 100.1), _print("AMD", 3, DESK_ID, "mm")])
    dear.ws = _FrameWS([_book("AMD", 99.9, 100.1), _print("AMD", 3, DESK_ID, "mm")])
    cheap.connected, cheap.taker = True, 0.0007            # 7 bp: take
    dear.connected, dear.taker = True, 0.02                # 200 bp: touch
    bot.venues = [cheap, dear]

    async def go():
        await cheap.listen()
        await dear.listen()
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert [(o["side"], o["price"], o["quantity"]) for o in cheap.ws.sent] == [("buy", 100.1, 1)]
    assert [(o["side"], o["price"], o["quantity"]) for o in dear.ws.sent] == [("buy", 99.9, 1)]


def test_a_headline_quiets_desk_orders_on_that_stock(news):
    b = FinaleBrain(FinaleConfig(news_quiet_s=60.0), DeskTellModel(RULE), news)
    b.on_news("primary", {"symbol": "NFLX", "headline": "Netflix opens new office in Austin", "id": "q"}, now=100.0)
    b.on_print("primary", "NFLX", DESK_ID, "mm", 3, now=110.0)       # inside the headline's minute: no order
    b.on_print("primary", "AMD", DESK_ID, "mm", 3, now=110.0)        # another stock: trades
    assert [a.symbol for a in b.poll(now=110.5)] == ["AMD"]
    b.on_print("primary", "NFLX", DESK_ID, "mm", 3, now=161.0)       # after the window
    assert [a.symbol for a in b.poll(now=161.5)] == ["NFLX"]
    assert b.stats["desk_quiet"] == 1


def test_kill_file_stops_the_very_next_order(tmp_path):
    """No waiting for the risk tick: the kill file is read inside check(), right before the send."""
    bot, _ = _bot(tmp_path)
    _run(bot.handle_frame(_book("AAPL", 199.9, 200.1)))
    assert _run(bot._send_finale_primary("AAPL", "buy", 1, 199.9, "before", "strategy")) is True
    bot.risk.kill_file.write_text("drill")
    assert _run(bot._send_finale_primary("AAPL", "buy", 1, 199.9, "after", "strategy")) is False
    assert bot.risk.killed and len(bot._ws.orders()) == 1


def test_reduce_only_blocks_touch_orders_too():
    """A touch IOC is priced on our last snapshot and matched on the live book: it can fill, so the session
    soft stop (reduce-only), the kill switch and the limits apply to it exactly as to any other order."""
    r = _risk()
    r.reduce_only, r.reduce_only_reason = True, "session soft stop"
    for px in (199.9, 199.0):                                  # at our bid, or below it
        assert not r.check(PRIMARY, "AAPL", "buy", 1, px, {PRIMARY: {}}, bid=199.9, ask=200.1).ok
    assert r.check(PRIMARY, "AAPL", "sell", 1, 200.1, {PRIMARY: {"AAPL": 3}}, bid=199.9, ask=200.1).ok  # reducing
    r.reduce_only = False
    r.kill("drill")
    assert not r.check(PRIMARY, "AAPL", "buy", 1, 199.9, {PRIMARY: {}}, bid=199.9, ask=200.1).ok


def test_touch_news_is_one_share_on_a_dear_venue(tmp_path):
    bot, _ = _bot(tmp_path)
    bot.risk.taker[PRIMARY] = 0.04                                   # 400 bp

    async def go():
        await bot.handle_frame(_book("MSFT", 399.8, 400.2))
        await bot.handle_frame(_news_frame("MSFT", "Microsoft raises full-year guidance"))
        await bot.finale_step()
    _run(go())
    assert [(o["side"], o["price"], o["quantity"]) for o in bot._ws.orders()] == [("buy", 399.8, 1)]


def test_stale_touch_order_that_fills_is_still_limit_checked(tmp_path):
    """Adversarial: our snapshot says bid 199.9 but the live ask fell to 199.5 - the touch buy at 199.9 fills.
    The gate counted it as a buy that adds a share (in flight), so the position limit holds."""
    bot, t = _bot(tmp_path)
    bot.risk = t.risk
    lim_hit = tf.FinaleRiskManager(RiskLimits(max_pos_shares=1), team_id="fin_seat")
    lim_hit.on_connect(PRIMARY)
    lim_hit.set_start_nw(150_000.0)
    assert lim_hit.check(PRIMARY, "AAPL", "buy", 1, 199.9, {PRIMARY: {}}, bid=199.9, ask=200.1).ok
    lim_hit.on_order_sent(PRIMARY, "AAPL", "buy", 1, 199.9)          # in flight: may fill
    assert not lim_hit.check(PRIMARY, "AAPL", "buy", 1, 199.9, {PRIMARY: {}}, bid=199.9, ask=200.1).ok


# ── hotfix: each secondary venue's LULD collar is anchored to that venue's own reference price ──────────
def _venue_bot(tmp_path, venue_ref):
    bot, _ = _bot(tmp_path)
    _run(bot.handle_frame(_book("AAPL", 204.9, 205.1)))            # primary: AAPL ~205 (seat mark and primary ref)
    v = tf.FinaleVenueClient("ws://localhost:8773", bot)
    snap = json.loads(_book("AAPL", 179.9, 180.1))               # this venue trades AAPL ~180 (as live, Dec 6)
    if venue_ref is None:
        del snap["ref_price"]                                     # older venue: field absent -> schema default 0.0
    else:
        snap["ref_price"] = venue_ref
    v.ws = _FrameWS([json.dumps(snap), _print("AAPL", 3, "mm", DESK_ID)])     # 3S -> sell
    v.connected, v.taker = True, 0.0006
    bot.venues = [v]
    return bot, v


def test_secondary_collar_uses_the_venue_reference(tmp_path):
    bot, v = _venue_bot(tmp_path, 180.0)

    async def go():
        await v.listen()
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert bot.risk.refs[(v.name, "AAPL")] == 180.0
    assert [(o["side"], o["price"]) for o in v.ws.sent] == [("sell", 179.9)]


@pytest.mark.parametrize("bad_ref", [0.0, float("nan"), -5.0, None])
def test_missing_or_bad_venue_reference_fails_closed(tmp_path, bad_ref):
    bot, v = _venue_bot(tmp_path, bad_ref)

    async def go():
        await v.listen()
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert (v.name, "AAPL") not in bot.risk.refs
    assert v.ws.sent == [] and bot.risk.n_blocked.get("no fresh venue reference", 0) >= 1


def test_stale_venue_reference_fails_closed(tmp_path):
    bot, v = _venue_bot(tmp_path, 180.0)
    _run(v.listen())
    t = [bot.risk.clock() + 6.0]                      # 6 s after the venue's last snapshot (limit 5 s)
    bot.risk.clock = lambda: t[0]
    d = bot.risk.check(v.name, "AAPL", "sell", 1, 179.9, bot.positions(), bid=179.9, ask=180.1)
    assert not d.ok and d.reason == "no fresh venue reference"


def test_amd_14797_hollow_book_is_refused_locally_not_sent(tmp_path):
    """Dec 6 12:04-12:12, feed-8773: the desk's 3-share sell swept the 1-share bids; the best bid left was a
    stale 147.97 (venue mark 163.73, exchange band [150.63, 176.83]). Release code sent SELL 1 AMD @ 147.97
    (collar on the PRIMARY ref 156.87: lower bound 145.1); 6 such rejects in 60 s killed the bot."""
    bot, _ = _bot(tmp_path)
    prim = json.loads(_book("AMD", 156.8, 156.94)); prim["ref_price"] = 156.87
    _run(bot.handle_frame(json.dumps(prim)))
    v = tf.FinaleVenueClient("ws://localhost:8773", bot)
    snap = {"type": "book_snapshot", "symbol": "AMD", "bids": [[147.97, 1], [146.67, 1]], "asks": [[165.75, 9]],
            "mid_price": 156.86, "spread": 17.78, "ref_price": 163.73, "asset_type": "equity"}
    v.ws = _FrameWS([json.dumps(snap), _print("AMD", 3, "mm", DESK_ID)])          # 3S -> sell, take
    v.connected, v.taker = True, 0.0006
    bot.venues = [v]

    async def go():
        await v.listen()
        await asyncio.sleep(0.2)
        await bot.finale_step()
    _run(go())
    assert v.ws.sent == []
    assert bot.risk.n_blocked.get("LULD collar", 0) >= 1
    d = bot.risk.check(v.name, "AMD", "sell", 1, 152.0, {v.name: {"AMD": 7}}, bid=147.97, ask=165.75)
    assert d.ok                                     # inside the venue's band (and ours: 163.73 -7.5% = 151.45)


def test_price_band_reject_suppresses_that_venue_symbol_and_still_counts_for_the_rate_kill(tmp_path):
    bot, v = _venue_bot(tmp_path, 180.0)
    _run(v.listen())
    t = [bot.risk.clock()]
    bot.risk.clock = lambda: t[0]
    bot.risk.set_venue_ref(v.name, "AAPL", 180.0)
    n0 = len(bot.risk._rejects)
    bot.risk.on_reject(v.name, "PRICE_BAND", "AAPL sell at 160.00 is outside the LULD band [165.6, 194.4] "
                       "around the mark 180.00 — rejected", symbol="MSFT")       # our last order was MSFT
    assert len(bot.risk._rejects) == n0 + 1
    t[0] += 30.0
    bot.risk.set_venue_ref(v.name, "AAPL", 180.0)
    d = bot.risk.check(v.name, "AAPL", "sell", 1, 179.9, {v.name: {"AAPL": 5}}, bid=179.9, ask=180.1)
    assert not d.ok and d.reason == "repeat reject"
    t[0] += 31.0
    bot.risk.set_venue_ref(v.name, "AAPL", 180.0)
    assert bot.risk.check(v.name, "AAPL", "sell", 1, 179.9, {v.name: {"AAPL": 5}}, bid=179.9, ask=180.1).ok


def test_restore_rebuilds_books_and_session_pnl_from_tapes(tmp_path):
    team = tf.config.TEAM_ID
    def ex(i, sym, side, qty, px, taker=True, fee=0.05, rebate=0.01):
        buyer, seller = (team, "mm") if side == "buy" else ("mm", team)
        m = {"type": "trade_execution", "trade_id": f"t{i}", "symbol": sym, "price": px, "quantity": qty,
             "buyer_id": buyer, "seller_id": seller, "taker_id": team if taker else "mm",
             "maker_id": "mm" if taker else team, "fee": fee if taker else 0.0, "maker_rebate": 0.0 if taker else rebate}
        return json.dumps({"ts": 1000.0 + i, "msg": m})
    tape = tmp_path / "v.jsonl"
    tape.write_text("\n".join([ex(1, "AMD", "sell", 1, 160.0), ex(2, "AMD", "sell", 2, 161.0, taker=False),
                                json.dumps({"ts": 1003.0, "msg": {"type": "book_snapshot", "symbol": "AMD"}}),
                                ex(4, "GOOGL", "sell", 3, 175.0), ex(5, "AMD", "buy", 1, 162.0)]) + "\n")
    a = tf.FinaleRiskManager()
    assert tf.restore_risk_books(a, f"feed-8773={tape}", team) == 4
    b = tf.FinaleRiskManager()
    b.on_fill("feed-8773", "AMD", "sell", 1, 160.0, 0.05); b.on_fill("feed-8773", "AMD", "sell", 2, 161.0, -0.01)
    b.on_fill("feed-8773", "GOOGL", "sell", 3, 175.0, 0.05); b.on_fill("feed-8773", "AMD", "buy", 1, 162.0, 0.05)
    for r in (a, b):
        r.on_quote("feed-8773", "AMD", 163.0, 163.2); r.on_quote("feed-8773", "GOOGL", 176.0, 176.2)
    assert {k: (x.pos, round(x.cash, 6), round(x.cost, 6)) for k, x in a.books.items()} == \
           {k: (x.pos, round(x.cash, 6), round(x.cost, 6)) for k, x in b.books.items()}
    assert a.session_pnl() == pytest.approx(b.session_pnl()) and a.books[("feed-8773", "AMD")].pos == -2


def test_venue_collar_still_refuses_a_price_outside_the_venue_band(tmp_path):
    bot, v = _venue_bot(tmp_path, 180.0)
    _run(v.listen())
    d = bot.risk.check(v.name, "AAPL", "sell", 1, 160.0, bot.positions(), bid=179.9, ask=180.1)
    assert not d.ok and "LULD collar" in d.reason                  # 160 is outside 180 +/- 7.5 %


# ── one-sided secondary books: value at the venue's own mark, never at the primary's price level ──────────
def _mark_case(cls, prim, venue_two_sided, ref0, fill, one_sided, ref1):
    """prim=(bid, ask, ref); venue book two-sided then one-sided (bid only); our fill on the venue."""
    r = cls()
    r.on_quote(tf.PRIMARY, fill[0], prim[0], prim[1], prim[2])
    if hasattr(r, "set_venue_ref"):
        r.set_venue_ref("feed-8773", fill[0], ref0)
    r.on_quote("feed-8773", fill[0], *venue_two_sided)
    r.on_fill("feed-8773", fill[0], fill[1], fill[2], fill[3], 0.0)
    pnl_two_sided = r.session_pnl()
    if hasattr(r, "set_venue_ref") and ref1 is not None:
        r.set_venue_ref("feed-8773", fill[0], ref1)
    r.on_quote("feed-8773", fill[0], one_sided, None)
    r._position_stops(r.clock())
    return r, pnl_two_sided


@pytest.mark.parametrize("sym,prim,two,ref0,fill,one,ref1", [
    # Dec 6 12:30:25 feed-8773 META: short 6 @ 504.46, book bid 492.78 / no ask, venue ref 492.85, primary 584.35
    ("META", (583.33, 585.34, 584.35), (492.5, 493.3), 492.9, ("META", "sell", 6, 504.46), 492.78, 492.85),
    # Dec 6 12:31:03 feed-8773 AMZN: short 1 @ 181.32, venue ref 181.76, primary 210.49
    ("AMZN", (209.67, 211.37, 210.49), (181.2, 182.66), 181.9, ("AMZN", "sell", 1, 181.32), 181.2, 181.76),
])
def test_one_sided_secondary_book_no_false_stop_no_phantom_loss(sym, prim, two, ref0, fill, one, ref1):
    old, _ = _mark_case(tf.RiskManager, prim, two, ref0, fill, one, ref1)
    assert sym in old.sym_reduce and ("feed-8773", sym) in old.flatten          # the release behaviour: false stop
    new, pnl_before = _mark_case(tf.FinaleRiskManager, prim, two, ref0, fill, one, ref1)
    assert sym not in new.sym_reduce and ("feed-8773", sym) not in new.flatten
    assert new._mark("feed-8773", sym) == ref1
    assert new.session_pnl() == pytest.approx(fill[2] * (fill[3] - ref1))       # valued at the venue's own mark
    assert abs(new.session_pnl() - pnl_before) < 0.01 * fill[2] * fill[3]       # no phantom jump
    assert old.session_pnl() < new.session_pnl() - 25                           # the phantom loss the fix removes


def test_real_loss_on_a_one_sided_secondary_book_still_stops():
    # the venue's own mark rallies 6 % against our short while the book is one-sided: a real loss -> stop
    new, _ = _mark_case(tf.FinaleRiskManager, (583.33, 585.34, 584.35), (492.5, 493.3), 492.9,
                        ("META", "sell", 6, 492.9), 522.0, 522.5)
    assert "META" in new.sym_reduce and ("feed-8773", "META") in new.flatten


def test_real_loss_on_a_two_sided_secondary_book_still_stops():
    r = tf.FinaleRiskManager()
    r.on_quote(tf.PRIMARY, "META", 583.33, 585.34, 584.35)
    r.set_venue_ref("feed-8773", "META", 493.0)
    r.on_quote("feed-8773", "META", 492.5, 493.3)
    r.on_fill("feed-8773", "META", "sell", 6, 492.9, 0.0)
    r.set_venue_ref("feed-8773", "META", 520.0)
    r.on_quote("feed-8773", "META", 519.5, 520.5)                                 # +5.5 % two-sided: real
    r._position_stops(r.clock())
    assert "META" in r.sym_reduce


def test_stale_venue_mark_is_kept_and_never_replaced_by_the_primary_price():
    t = [1000.0]
    r = tf.FinaleRiskManager(clock=lambda: t[0])
    r.on_quote(tf.PRIMARY, "TSLA", 361.0, 362.0, 361.5)
    r.set_venue_ref("feed-8773", "TSLA", 330.0)
    r.on_quote("feed-8773", "TSLA", 329.8, 330.2)
    r.on_fill("feed-8773", "TSLA", "sell", 22, 330.0, 0.0)
    t[0] += 60.0                                                                  # no new venue snapshot for 60 s
    r.on_quote("feed-8773", "TSLA", None, 330.4)                                  # bid side gone, no ref with it
    assert r._mark("feed-8773", "TSLA") == 330.0
    r._position_stops(r.clock())
    assert "TSLA" not in r.sym_reduce


@pytest.mark.parametrize("bad", [0.0, float("nan"), -1.0, None])
def test_missing_or_invalid_venue_mark_falls_back_as_before(bad):
    r = tf.FinaleRiskManager()
    r.on_quote(tf.PRIMARY, "AMD", 157.0, 157.2, 157.1)
    r.set_venue_ref("feed-8773", "AMD", bad)                                     # ignored: never stored
    r.on_quote("feed-8773", "AMD", 163.0, None)
    assert r._mark("feed-8773", "AMD") == pytest.approx(157.1)                   # unchanged release fallback


def test_primary_valuation_is_unchanged():
    a, b = tf.RiskManager(), tf.FinaleRiskManager()
    for r in (a, b):
        r.on_quote(tf.PRIMARY, "MSFT", 409.0, 410.0, 409.5)
        r.on_fill(tf.PRIMARY, "MSFT", "sell", 3, 410.0, 0.1)
        r.on_quote(tf.PRIMARY, "MSFT", 405.0, None, 409.8)
    assert a._mark(tf.PRIMARY, "MSFT") == b._mark(tf.PRIMARY, "MSFT") and a.session_pnl() == b.session_pnl()
