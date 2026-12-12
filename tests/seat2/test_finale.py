"""
Finale (Phase 5 Part A): FinaleTrader — the desk's tells, NEWS, a flat ARENA-10.

Tells
- desk prints of one order (same symbol and side, within GROUP_S) are summed first
- 3 / 6 shares → follow the desk's side; 4 / 5 → fade it; 1, 2, 7, 8 and large orders → nothing
- the entry goes out before the large order (TELL_ACT_S); later → dropped as missed
- cheap venue: TELL_SHARES and an exit after TELL_HOLD_S; expensive: 1 share, no exit, rate-limited
News
- a directional headline → one order on the next loop, in its direction; neutral → none
- an open news trade keeps tells out of that symbol (one side in the graded window)
Limits
- ARENA-10: never traded, a position is closed; a sell with no shares is skipped (no shorts)
Windows
- after ANY headline (neutral too) nothing but that headline trades its symbol for NEWS_HOLD_S
- inventory top-ups (shares to sell from) only outside every tell and headline window
- a one-sided book: the IOC goes out at the mark (the side still counts)
Models
- the exported news model reproduces the practice labels; without the file, the lexicon
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import team.seat2.finale as fin
from team.seat2.finale_news import NewsModel, lexicon_score

from tests.seat2.test_trader import Clock, Market, Portfolio, fill

BOOKS = {"AAPL": (299.9, 300.1), "MSFT": (399.9, 400.1), "ARENA10": (4999.0, 5001.0)}
CHEAP, DEAR = 0.0006, 0.04


@pytest.fixture(autouse=True)
def no_topup(monkeypatch):
    """Inventory top-ups off unless a test turns them on (they would answer every first loop)."""
    monkeypatch.setattr(fin, "BASE_SHARES", 0)
    monkeypatch.setattr(fin, "BASE_SHARES_DEAR", 0)


def trader(taker=CHEAP) -> fin.FinaleTrader:
    t = fin.FinaleTrader()
    t.now = Clock()
    t.flash_taker = taker
    return t


def desk(t, sym, side, qty, other="mm_aggressive"):
    buyer, seller = ("house_desk", other) if side == "buy" else (other, "house_desk")
    t.on_print(SimpleNamespace(symbol=sym, buyer_id=buyer, seller_id=seller, quantity=qty))


def step(t, mkt, pf, dt=0.5):
    t.now.t += dt
    return t.on_tick(mkt, pf)


# ── the rule ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("qty,desk_side,want", [
    (3, 1, 1), (6, -1, -1),          # follow
    (4, 1, -1), (5, -1, 1),          # fade
    (1, 1, 0), (2, -1, 0), (7, 1, 0), (8, -1, 0), (9, 1, 0), (17, 1, 0)])
def test_tell_rule(qty, desk_side, want):
    assert trader().tell_side(qty, desk_side) == want


def test_rule_file_matches_the_history():
    rule = fin.load_rule()
    assert sorted(rule["follow"]) == [3, 6] and sorted(rule["fade"]) == [4, 5]


# ── tells ───────────────────────────────────────────────────────────────

def test_split_desk_prints_are_one_order_and_a_follow_tell_buys():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 2)
    desk(t, "AAPL", "buy", 1)           # same order: 3 shares → follow → buy
    sig = step(t, mkt, pf)
    assert sig and sig.symbol == "AAPL" and sig.side == "buy" and sig.quantity == fin.TELL_SHARES
    assert sig.price >= BOOKS["AAPL"][1]                 # marketable


def test_a_fade_tell_sells_shares_we_hold():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    desk(t, "AAPL", "buy", 5)
    sig = step(t, mkt, pf)
    assert sig and sig.side == "sell" and sig.quantity == fin.TELL_SHARES


def test_a_sell_without_shares_is_skipped_never_short():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 4)                            # fade → sell, but we hold nothing
    assert step(t, mkt, pf) is None
    assert t.stats["tell_no_inventory"] == 1 and not t.bets


@pytest.mark.parametrize("qty", [1, 2, 7, 8, 12, 17])
def test_coin_flip_sizes_and_large_orders_are_not_traded(qty):
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    desk(t, "AAPL", "sell", qty)
    assert step(t, mkt, pf) is None and not t.bets


def test_prints_without_the_desk_and_futures_tells_are_ignored():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    t.on_print(SimpleNamespace(symbol="AAPL", buyer_id="mm_a", seller_id="mm_b", quantity=3))
    desk(t, "ARENA10", "buy", 3)
    assert step(t, mkt, pf) is None and not t.bets


def test_two_orders_a_tick_apart_are_not_merged():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 3)
    t.now.t += 1.0                                       # next tick: a second, separate order
    desk(t, "AAPL", "buy", 14)
    sig = step(t, mkt, pf, dt=0.0)
    assert sig and sig.side == "buy"                     # the 3-share tell still counted alone


def test_a_late_tell_entry_is_dropped():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 3)
    t._flush_desk(t.now.t + 1)
    t.halt("AAPL", 1.0)                                  # can't trade it in time
    for _ in range(4):
        assert step(t, mkt, pf) is None
    t.halted.clear()
    assert step(t, mkt, pf) is None and t.stats["tell_missed"] == 1


def test_cheap_venue_round_trip_exits_after_the_large_order():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 6)
    sig = step(t, mkt, pf)
    fill(t, sig)
    pf.positions["AAPL"] = sig.quantity
    t._inflight.clear()
    for _ in range(int(fin.TELL_HOLD_S / 0.5) + 2):
        if (ex := step(t, mkt, pf)) is not None:
            break
    assert ex.side == "sell" and ex.quantity == sig.quantity
    assert t.now.t - 1000.0 >= fin.TELL_HOLD_S          # outside the desk's T+3…T+7 order
    t.on_sent(ex)
    t.on_answer("AAPL")
    t.now.t += 1.0                                       # the IOC missed: the exit is re-sent
    t._inflight.clear()
    again = step(t, mkt, pf)
    assert again and again.side == "sell"
    fill(t, again)
    assert "AAPL" not in t.bets


def test_expensive_venue_one_share_no_exit_and_rate_limited():
    t, mkt, pf = trader(DEAR), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 3)
    sig = step(t, mkt, pf)
    assert sig.quantity == 1
    fill(t, sig)
    pf.positions["AAPL"] = 1
    for _ in range(30):                                  # 15 s: no exit
        assert step(t, mkt, pf) is None
    desk(t, "MSFT", "buy", 3)                            # within TELL_GAP_HIGH_S of the last one
    assert step(t, mkt, pf) is None and t.stats["tell_rate_limited"] == 1


# ── news ────────────────────────────────────────────────────────────────

def news(t, sym, headline):
    t.on_event("NEWS", headline, {"symbol": sym, "headline": headline, "id": "n-1", "tick": 1})


def test_positive_headline_buys_on_the_next_loop():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    news(t, "AAPL", "Apple raises dividend 8.6% and boosts buyback by $47.3 billion")
    sig = step(t, mkt, pf)
    assert sig and sig.symbol == "AAPL" and sig.side == "buy" and sig.quantity == fin.NEWS_SHARES


def test_negative_headline_sells():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"MSFT": 6})
    news(t, "MSFT", "Regulators open investigation into Microsoft enterprise suite")
    sig = step(t, mkt, pf)
    assert sig and sig.side == "sell"


@pytest.mark.parametrize("headline", ["Apple opens new office in Munich",
                                      "Apple sets Tuesday date for Q3 conference call",
                                      "Apple names new chief financial officer"])
def test_neutral_headline_is_not_traded(headline):
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    news(t, "AAPL", headline)
    assert step(t, mkt, pf) is None and not t.bets


def test_news_keeps_tells_out_of_its_symbol():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    news(t, "AAPL", "Apple posts record quarterly revenue of $30.2 billion")
    sig = step(t, mkt, pf)
    fill(t, sig)
    t._inflight.clear()
    desk(t, "AAPL", "buy", 4)                            # a fade tell → would sell
    assert step(t, mkt, pf) is None and t.stats["tell_blocked"] == 1


def test_news_over_an_open_opposite_tell_closes_it_in_one_order():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    desk(t, "AAPL", "buy", 3)                            # follow → buy 2
    sig = step(t, mkt, pf)
    fill(t, sig)
    pf.positions["AAPL"] += sig.quantity
    t._inflight.clear()
    news(t, "AAPL", "Apple auditor flags doubts and concerns over revenue recognition")
    sig = step(t, mkt, pf)
    assert sig.side == "sell" and sig.quantity == fin.NEWS_SHARES + fin.TELL_SHARES


# ── futures ─────────────────────────────────────────────────────────────

def test_an_arena10_position_is_closed_first():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"ARENA10": 2})
    news(t, "AAPL", "Apple posts record quarterly revenue of $30.2 billion")
    sig = step(t, mkt, pf)
    assert sig.symbol == "ARENA10" and sig.side == "sell" and sig.quantity == 2


def test_arena10_news_is_not_traded():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    news(t, "ARENA10", "ARENA10 futures rally to record high")
    assert step(t, mkt, pf) is None


# ── models ──────────────────────────────────────────────────────────────

def test_news_model_on_the_practice_set():
    import csv
    rows = list(csv.DictReader(open(fin.ROOT / "research" / "seat2" / "finale_headlines_practice.csv")))
    m = NewsModel.load()
    assert m.kind == "tfidf-logreg"
    want = {"positive": "buy", "negative": "sell", "neutral": None}
    d = [r for r in rows if r["tone"] != "neutral"]
    n = [r for r in rows if r["tone"] == "neutral"]
    assert sum(m.direction(r["headline"]) == want[r["tone"]] for r in d) / len(d) > 0.97
    assert sum(m.direction(r["headline"]) is not None for r in n) / len(n) < 0.03


def test_lexicon_fallback_without_a_model(tmp_path):
    m = NewsModel.load(tmp_path / "missing.json")
    assert m.kind == "lexicon"
    assert m.direction("AMD beats estimates and raises guidance") == "buy"
    assert m.direction("AMD misses estimates; shares fall") == "sell"
    assert m.direction("AMD opens new office in Austin") is None
    assert lexicon_score("not weak") > 0


# ── windows: nothing else trades inside a tell's or a headline's window ─────

def test_a_neutral_headline_keeps_tells_out_for_its_window():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 6})
    news(t, "AAPL", "Apple opens new office in Munich")
    t.now.t += 10
    desk(t, "AAPL", "buy", 3)                            # a follow tell 10 s later
    assert step(t, mkt, pf) is None and t.stats["tell_news_window"] == 1
    t.now.t += fin.NEWS_HOLD_S
    desk(t, "AAPL", "buy", 3)                            # after the window: traded
    sig = step(t, mkt, pf)
    assert sig and sig.side == "buy"


def test_a_tell_exit_waits_for_a_headline_window_to_close():
    t, mkt, pf = trader(), Market(BOOKS), Portfolio()
    desk(t, "AAPL", "buy", 3)
    sig = step(t, mkt, pf)
    fill(t, sig)
    pf.positions["AAPL"] = sig.quantity
    t._inflight.clear()
    news(t, "AAPL", "Apple sets Tuesday date for Q3 conference call")     # neutral
    for _ in range(int(fin.NEWS_HOLD_S / 0.5) - 2):
        assert step(t, mkt, pf) is None                  # no exit inside the headline's window
    ex = next(s for _ in range(10) if (s := step(t, mkt, pf)) is not None)
    assert ex.side == "sell"


def test_topup_buys_inventory_only_outside_windows(monkeypatch):
    monkeypatch.setattr(fin, "BASE_SHARES", 10)
    monkeypatch.setattr(fin, "EQUITIES", ["AAPL"])
    t, mkt, pf = trader(), Market(BOOKS), Portfolio({"AAPL": 3})
    desk(t, "AAPL", "buy", 1)                            # a coin-flip tell: no trade, but a window
    assert step(t, mkt, pf) is None
    t.now.t += fin.QUIET_S
    sig = step(t, mkt, pf)
    assert sig and sig.symbol == "AAPL" and sig.side == "buy" and sig.quantity == 7


def test_expensive_venue_tops_up_only_when_empty(monkeypatch):
    monkeypatch.setattr(fin, "BASE_SHARES_DEAR", 4)
    monkeypatch.setattr(fin, "EQUITIES", ["AAPL"])
    t, mkt, pf = trader(DEAR), Market(BOOKS), Portfolio({"AAPL": 1})
    assert step(t, mkt, pf) is None
    pf.positions["AAPL"] = 0
    sig = step(t, mkt, pf)
    assert sig and sig.quantity == 4


def test_one_sided_book_entry_goes_out_at_the_mark():
    t = trader()
    mkt, pf = Market({"AAPL": (299.9, None)}), Portfolio()
    t._refs["AAPL"] = 300.0
    desk(t, "AAPL", "buy", 6)
    sig = step(t, mkt, pf)
    assert sig and sig.side == "buy" and 300.0 <= sig.price <= 301.0
