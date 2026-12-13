"""
CI gate: the week-8 Part A criteria, checked on a whole simulated session.

The unit tests (test_week8_links.py) check one rule at a time. This test runs
LinkTrader through 900 one-second ticks of two venues, with the three links
planted the way engine/exchange/leadlag.py plants them (the follower's mark is
displaced by beta × the leader's move `lag` ticks earlier, for that one tick),
every order filled at its limit, and every fee charged. It fails the build if
the bot would fail the block — the gaps the live block of Fri Nov 20 exposed:

    ≥ 10 orders on the followers, in the predicted direction, before the echo   (live: 7)
    ≥ 60 % of them right (judged on the simulated truth, not the bot's own count)
    orders on BOTH venues
    never short, never above ORDER_MAX
    fees within budget at the house venue's 400 bp                            (live: $331)
    no follower blocked by a stuck trade

Deterministic (seeded) and under a second, so it runs on every push.
"""

from __future__ import annotations

import math
import random

import pytest

import team.seat2.trader as tt

from tests.seat2.test_trader import Clock
from tests.seat2.test_week8_links import Venue

TICKS = 900
HOUSE_TAKER, CHEAP_TAKER = 0.04, 0.0007          # what the venues charged on Nov 20
FEE_BUDGET = 250.0                                # $ for the whole session
START = {"AMD": 160.0, "GOOGL": 150.0, "NFLX": 600.0, "AMZN": 180.0, "MSFT": 310.0, "TSLA": 240.0}
FOLLOWER_SD = 1e-4


def _book(m: float) -> tuple[float, float]:
    return (round(m * 0.9995, 2), round(m * 1.0005, 2))   # a 10 bp spread


def _simulate(seed: int = 7):
    rng = random.Random(seed)
    t = tt.LinkTrader()
    t.now = Clock()
    t.now.t = 0.0
    books = {s: _book(m) for s, m in START.items()}
    prim = Venue("primary", books, {"GOOGL": 44, "AMZN": 44, "TSLA": 44}, taker=HOUSE_TAKER)
    other = Venue("8773", books, {"GOOGL": 4, "AMZN": 4, "TSLA": 4}, taker=CHEAP_TAKER)
    t.venues = [prim, other]
    t._refs = prim.refs
    t._portfolio = prim.portfolio

    links = {l.follower: l for l in tt.LINKS}
    base = dict(START)                     # random walks before the echo
    lead_ret = {l.leader: [0.0] * TICKS for l in tt.LINKS}
    marks: dict[str, list[float]] = {s: [] for s in START}
    orders, fees = [], 0.0
    worst_pos = 0

    for tick in range(TICKS):
        for l in tt.LINKS:                 # leaders: noise + a fat-tailed jump now and then
            sd = l.sigma0
            r = rng.gauss(0, sd) + (rng.choice((-12, 12)) * sd if rng.random() < 0.03 else 0.0)
            lead_ret[l.leader][tick] = r
            base[l.leader] *= math.exp(r)
        for f, l in links.items():         # followers: own noise, plus the one-tick echo
            base[f] *= math.exp(rng.gauss(0, FOLLOWER_SD))
        for s in START:
            m = base[s]
            if s in links:
                l = links[s]
                if tick >= l.lag:
                    m *= 1 + l.sign * l.beta * lead_ret[l.leader][tick - l.lag]
            marks[s].append(m)
            for v in t.venues:
                v.refs[s] = m
                v.market.books[s] = _book(m)
        for frac in (0.2, 0.7):            # two snapshots per tick, the bot ticks with each
            t.now.t = tick + frac
            for l in tt.LINKS:
                t.on_ref(l.leader, marks[l.leader][-1])
            sig = t.on_tick(prim.market, prim.portfolio)
            if not sig:
                continue
            venue = t.pop_route() or prim
            pos = venue.portfolio.positions.get(sig.symbol, 0)
            assert sig.quantity <= tt.ORDER_MAX, sig
            assert sig.side == "buy" or sig.quantity <= pos, f"would short: {sig} holding {pos}"
            orders.append((tick, venue.name, sig))
            t.on_sent(sig)                                       # filled at its limit, at once
            t.on_answer(sig.symbol)
            t.on_fill(sig.side, sig.symbol, sig.quantity, sig.price)
            d = sig.quantity if sig.side == "buy" else -sig.quantity
            venue.portfolio.positions[sig.symbol] = pos + d
            venue.portfolio.cash -= d * sig.price
            fees += venue.taker * sig.quantity * sig.price
            worst_pos = min(worst_pos, venue.portfolio.positions[sig.symbol])
    return t, orders, fees, worst_pos, marks


@pytest.fixture(scope="module")
def session():
    return _simulate()


def _link_orders(t, orders, marks):
    """Graded orders: on a follower, sent before the echo of a leader move we saw,
    in the predicted direction — judged on the simulated truth at the echo tick."""
    graded = []
    entries = [(tick, sig) for tick, _, sig in orders if sig.quantity == 1
               or sig.quantity == t.LINK_SHARES]
    for tick, sig in entries:
        l = next((l for l in tt.LINKS if l.follower == sig.symbol), None)
        if l is None:
            continue
        # the leader move this order answers: the latest big move at or before the order
        for t0 in range(tick, max(tick - l.lag, 0), -1):
            r = math.log(marks[l.leader][t0] / marks[l.leader][t0 - 1])
            if abs(r) > 6 * l.sigma0:
                echo = t0 + l.lag
                if tick < echo < len(marks[sig.symbol]):
                    moved = marks[sig.symbol][echo] / marks[sig.symbol][t0] - 1
                    graded.append((sig.side == "buy") == (moved > 0))
                break
    return graded


def test_enough_graded_orders_and_mostly_right(session):
    t, orders, fees, worst, marks = session
    graded = _link_orders(t, orders, marks)
    assert len(graded) >= 10, f"only {len(graded)} graded link orders (pass: 10) · {dict(t.stats)}"
    assert sum(graded) / len(graded) >= 0.60, f"right {sum(graded)}/{len(graded)}"


def test_orders_on_both_venues(session):
    _, orders, *_ = session
    assert {v for _, v, _ in orders} >= {"primary", "8773"}


def test_never_short(session):
    _, _, _, worst_pos, _ = session
    assert worst_pos >= 0, f"a venue position went to {worst_pos}"


def test_fees_within_budget(session):
    t, orders, fees, *_ = session
    assert fees <= FEE_BUDGET, f"fees ${fees:,.2f} > ${FEE_BUDGET:,.0f} · {len(orders)} orders"


def test_nothing_left_stuck(session):
    t, *_ = session
    assert not t.trades, f"trades still open at the end: {list(t.trades)}"
    assert t.stats["missed"] == 0
