"""
Week 8 (multi-venue, big data): the lead-lag trader, its fee test, and the NBBO + fee router.

Signals
- a big leader move (|r| > k sigma) → a follower order in sign × sign(r), before the echo
- a small move, a move in the CALENDAR_EVENT quiet window, a gap in the ticks → no signal
- one signal per tick; too late (the echo is here) → dropped, logged as missed
Fees
- edge (beta × |r|) below the round trip's cost → a TAG: 1 share, no exit, follower free at once
- after LINK_MIN_ORDERS tags in a session → no order at all; the budget resets per session
- edge above cost → ALPHA: LINK_SHARES, exit inside the echo on the best venue after fees
Exits (alpha)
- routed to the venue with the best price after its taker fee
- no book on the allowed venues (a one-sided house book) → any venue, drift limit waived
- a partly filled exit is re-sent only after FILL_SETTLE_S (late fills doubled exits live)
- EXIT_GIVEUP_S after the echo → the trade is dropped, the follower is free again
Core / IPO
- never short; the core is topped up only on venues with a small taker fee
- the IPO bid: IPO_SHARES at the top of the range
"""

from __future__ import annotations

import math

import pytest

import team.seat2.trader as tt

from tests.seat2.test_trader import Clock, Market, Portfolio

AMD = tt.LINKS[0]            # AMD → GOOGL, +, lag 6, k 3
NFLX = tt.LINKS[1]           # NFLX → AMZN, −, lag 8
LT = tt.LinkTrader


class Venue:
    """The slice of team/seat2/live.py's _Bot the router reads."""

    def __init__(self, name, books, positions=None, taker=0.001, cash=150_000.0):
        self.name, self.taker = name, taker
        self.market = Market(dict(books))
        self.portfolio = Portfolio(positions, cash)
        self.refs = {s: sum(b) / 2 for s, b in books.items()}
        self.connected, self._last_row = True, {}
        self.halted = set()

    def tradable(self, s):
        return self.connected and s not in self.halted

    def _venue_halted(self, s):
        return s in self.halted


# tight books (≈ 1 bp spreads) so a cheap venue can make a big echo worth an alpha trade
BOOKS = {"AMD": (99.995, 100.005), "GOOGL": (199.99, 200.01), "NFLX": (49.998, 50.002),
         "AMZN": (149.99, 150.01), "MSFT": (299.99, 300.01), "TSLA": (249.99, 250.01)}
HOME = {"GOOGL": 20, "AMZN": 20, "TSLA": 20}


def _make(primary_taker, other_taker=0.0006):
    t = LT()
    t.now = Clock()
    prim = Venue("primary", BOOKS, HOME, taker=primary_taker)
    other = Venue("8773", BOOKS, HOME, taker=other_taker)
    t.venues = [prim, other]
    t._refs = prim.refs
    t._portfolio = prim.portfolio
    return t


@pytest.fixture
def link():
    """The house venue's 400 bp: no echo pays for a trade → tags."""
    return _make(0.04)


@pytest.fixture
def cheap():
    """A 1 bp primary: a big echo pays → alpha trades."""
    return _make(0.0001, 0.0001)


BIG = 40 * AMD.sigma0        # ≈ 1 %: echo ≈ 36 bp, beats ≈ 4 bp of cost on the cheap venues


def _move(t, leader, r, gap=1.0):
    """A leader snapshot now, then one `gap` s later (the next 1-s tick) with log return r.
    The clock ends at the second snapshot: the moment the move is seen."""
    base = 100.0
    t.now.t = math.floor(t.now.t) + 0.2           # inside a tick bucket
    t.on_ref(leader, base)
    t.now.t += gap
    t.on_ref(leader, base * math.exp(r))


def _decide(t):
    prim = t.venues[0]
    return t.on_tick(prim.market, prim.portfolio)


def _fill(t, sig, venue=None, qty=None):
    venue = venue or t.venues[0]
    q = sig.quantity if qty is None else qty
    t.on_sent(sig)
    t.on_fill(sig.side, sig.symbol, q, sig.price)
    venue.portfolio.positions[sig.symbol] = venue.portfolio.positions.get(sig.symbol, 0) + (
        q if sig.side == "buy" else -q)


# ── signals ────────────────────────────────────────────────────────────────

def test_big_amd_up_tags_googl_before_the_echo(link):
    _move(link, "AMD", +4 * AMD.sigma0)
    tr = link.trades["GOOGL"]
    assert tr.side == "buy" and tr.entry_by == pytest.approx(link.now() + (AMD.lag - 1))
    sig = _decide(link)
    assert (sig.symbol, sig.side, sig.quantity) == ("GOOGL", "buy", 1)   # 400 bp: a tag
    assert link.pop_route() is None                     # the entry stays on the primary
    assert "GOOGL" not in link.trades                   # a tag frees the follower at once


def test_opposite_link_sells_the_follower(link):
    _move(link, "NFLX", +4 * NFLX.sigma0)               # NFLX up → AMZN down
    sig = _decide(link)
    assert (sig.symbol, sig.side) == ("AMZN", "sell")


def test_small_move_quiet_window_and_tick_gap_send_nothing(link):
    _move(link, "AMD", +2 * AMD.sigma0)                 # under 3 sigma
    assert not link.trades
    link.on_event("CALENDAR_EVENT", "earnings", {"pct": 0.05})   # quiet for 60 s
    link.now.t += 30
    _move(link, "AMD", +6 * AMD.sigma0)
    assert not link.trades
    link.now.t += 60
    _move(link, "AMD", +6 * AMD.sigma0, gap=2.0)        # a tick with no snapshot: no base
    assert not link.trades
    _move(link, "AMD", +6 * AMD.sigma0)                 # quiet over, consecutive ticks
    assert "GOOGL" in link.trades


def test_one_signal_per_tick(link):
    _move(link, "AMD", +4 * AMD.sigma0)
    link.trades.clear()
    link.now.t += 0.5                                   # same tick, a second snapshot
    link.on_ref("AMD", 100.0 * math.exp(5 * AMD.sigma0))
    assert not link.trades


def test_too_late_is_dropped(link):
    _move(link, "AMD", +4 * AMD.sigma0)
    link.now.t = link.trades["GOOGL"].entry_by
    assert _decide(link) is None
    assert "GOOGL" not in link.trades and link.stats["missed"] == 1


# ── fees: tag or alpha ─────────────────────────────────────────────────────

def test_tag_budget_then_no_order_then_reset(link):
    link.LINK_MIN_ORDERS = 2
    for _ in range(2):
        _move(link, "AMD", +4 * AMD.sigma0)
        assert _decide(link).quantity == 1
        link.now.t += 10
    _move(link, "AMD", +4 * AMD.sigma0)
    assert _decide(link) is None                        # budget spent and no edge: nothing
    assert link.stats["no_edge"] == 1 and "GOOGL" not in link.trades
    link.on_event("SESSION_PREOPEN", "", {})            # a new session, a new budget
    link.now.t += 10
    _move(link, "AMD", +4 * AMD.sigma0)
    assert _decide(link).quantity == 1


def test_edge_and_cost(link, cheap):
    _move(link, "AMD", +4 * AMD.sigma0)
    edge, cost = link.edge_and_cost(link.trades["GOOGL"], "GOOGL", None)
    assert edge == pytest.approx(AMD.beta * 4 * AMD.sigma0 * 1e4)       # ≈ 3.6 bp
    assert cost > 400                                    # 400 bp in + the 6 bp venue out
    _move(cheap, "AMD", BIG)
    edge, cost = cheap.edge_and_cost(cheap.trades["GOOGL"], "GOOGL", None)
    assert edge > cost + LT.ALPHA_MARGIN_BPS


def test_alpha_round_trip_routes_the_exit_to_the_cheaper_venue(cheap):
    cheap.venues[1].taker = 0.00005                     # 0.5 bp beats the primary's 1 bp
    _move(cheap, "AMD", BIG)
    sig = _decide(cheap)
    assert (sig.side, sig.quantity) == ("buy", LT.LINK_SHARES)
    _fill(cheap, sig)
    assert _decide(cheap) is None                       # before the echo: hold
    cheap.now.t = cheap.trades["GOOGL"].exit_at
    sig = _decide(cheap)
    assert (sig.symbol, sig.side, sig.quantity) == ("GOOGL", "sell", LT.LINK_SHARES)
    assert cheap.pop_route() is cheap.venues[1]


def test_exit_waives_drift_when_the_house_book_has_no_bids(cheap):
    _decide(cheap)                                      # record the homes
    cheap.venues[0].portfolio.positions["GOOGL"] = 20 + LT.DRIFT_MAX   # primary drifted
    _move(cheap, "AMD", BIG)
    sig = _decide(cheap)
    _fill(cheap, sig)
    cheap.venues[0].market.books["GOOGL"] = (None, 200.01)            # asks only, like live
    cheap.now.t = cheap.trades["GOOGL"].exit_at
    sig = _decide(cheap)
    assert sig.side == "sell" and cheap.pop_route() is cheap.venues[1]


def test_partial_exit_waits_for_late_fills(cheap):
    _move(cheap, "AMD", BIG)
    sig = _decide(cheap)
    _fill(cheap, sig)
    cheap.now.t = cheap.trades["GOOGL"].exit_at
    ex = _decide(cheap)
    cheap.pop_route()
    _fill(cheap, ex, qty=1)                             # 1 of 5 now, the rest arrives late
    cheap.now.t += 1.0
    assert _decide(cheap) is None                       # no second exit yet
    cheap.now.t += LT.FILL_SETTLE_S
    again = _decide(cheap)
    assert again.side == "sell" and again.quantity == LT.LINK_SHARES - 1


def test_stuck_exit_is_given_up_and_the_follower_is_free(cheap):
    _move(cheap, "AMD", BIG)
    _fill(cheap, _decide(cheap))
    for v in cheap.venues:
        v.market.books["GOOGL"] = (None, 200.01)        # nobody bids anywhere
    cheap.now.t = cheap.trades["GOOGL"].exit_at
    assert _decide(cheap) is None
    cheap.now.t += LT.EXIT_GIVEUP_S + 1
    assert _decide(cheap) is None
    assert "GOOGL" not in cheap.trades and cheap.stats["exit_given_up"] == 1
    cheap.now.t += 1
    _move(cheap, "AMD", -4 * AMD.sigma0)
    assert "GOOGL" in cheap.trades                      # the next signal is not blocked


# ── core / never short / IPO ───────────────────────────────────────────────

def test_never_short_on_a_sell_signal(link):
    link.venues[0].portfolio.positions["AMZN"] = 0
    _move(link, "NFLX", +4 * NFLX.sigma0)
    assert _decide(link) is None
    assert link.stats["no_inventory"] == 1 and "AMZN" not in link.trades


def test_core_top_up_only_on_a_cheap_venue(link):
    link.venues[0].portfolio.positions["TSLA"] = 6      # 400 bp: not topped up
    link.venues[1].portfolio.positions["TSLA"] = 6      # the hosted grant split over 3 seats
    sig = _decide(link)
    assert (sig.symbol, sig.side, sig.quantity) == ("TSLA", "buy", LT.LINK_CORE - 6)
    assert link.pop_route() is link.venues[1]
    link.on_sent(sig)
    link.on_answer("TSLA")
    link.now.t += 1                                     # IOC over, fills may still come
    assert _decide(link) is None                        # no second top-up inside FILL_SETTLE_S


def test_ipo_bid(link):
    qty, px = link.on_ipo("LUNA", 45.0, 52.0, 3000, {})
    assert (qty, px) == (min(tt.IPO_SHARES, tt.SEAT_CAP), 52.0)
