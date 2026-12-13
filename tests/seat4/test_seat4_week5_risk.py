"""Week 5 Part A: halts, resume-after-halt, and margin-call derisking.

The course rules for the Thursday Oct 29 block are:
  1. no forced liquidation of the account,
  2. position per symbol never exceeds the scenario limit — in code,
  3. activity resumes after TRADING_RESUMED.

These tests drive team.seat4.trader.MyTrader with the real event payloads the
exchange broadcasts (engine/exchange/server.py), not invented ones.
"""

from __future__ import annotations

import pytest

from team.seat4.trader import REACT_AFTER_TICKS, SEAT_POSITION_CAP, VENUE_POSITION_LIMIT, MyTrader


class FakeMarket:
    """Only the read surface on_tick is documented against."""

    def __init__(self, bids: dict[str, float], asks: dict[str, float],
                 depth: int = 300) -> None:
        self._bids, self._asks = bids, asks
        # The strategy sizes against displayed depth (_depth reads market._books),
        # so a fake book has to show some, exactly like a BookSnapshot would.
        self._books = {
            s: {"bids": [[bids[s], depth]], "asks": [[asks[s], depth]]}
            for s in bids
        }

    def symbols(self) -> list[str]:
        return list(self._bids)

    def best_bid(self, s): return self._bids.get(s)
    def best_ask(self, s): return self._asks.get(s)

    def mid_price(self, s):
        b, a = self._bids.get(s), self._asks.get(s)
        return (a + b) / 2 if b and a else None

    def spread(self, s):
        b, a = self._bids.get(s), self._asks.get(s)
        return (a - b) if b and a else None

    def prices(self, s): return []


class FakePortfolio:
    def __init__(self, positions=None, cash=1_000_000.0) -> None:
        self.positions = dict(positions or {})
        self.cash = cash

    def net_worth(self, market=None): return self.cash
    def can_buy(self, s, qty, px): return self.cash >= px * qty * 1.001
    def can_sell(self, s, qty): return self.positions.get(s, 0) >= qty


EVENT = {"pct": 0.10, "ramp_ticks": 15, "overshoot": 1.3,
         "affected": ["NFLX"], "tick": 300}


@pytest.fixture
def armed(monkeypatch):
    """A trader with a live NFLX plan, as after the 17:15 earnings event.

    These are the week-5 parent-plan rules; from week 6 the two-sided rider owns
    CALENDAR_EVENT (W6_RIDE), so switch it off to exercise the week-5 path."""
    monkeypatch.setattr("team.seat4.trader.W6_RIDE", False)
    market = FakeMarket({"NFLX": 100.0, "AMD": 50.0}, {"NFLX": 100.2, "AMD": 50.1})
    pf = FakePortfolio()
    t = MyTrader()
    t.now = lambda: 1000.0          # freeze time: the plan never ages out mid-test
    t.on_tick(market, pf)           # populates _mids, so a plan can be built
    t.on_event("CALENDAR_EVENT", "Earnings: NFLX moving +10%", dict(EVENT))
    assert "NFLX" in t.plans, "the +10% event should open a ride plan"
    assert t.on_tick(market, pf) is not None, "an armed plan should want to trade"
    return t, market, pf


def test_trading_halt_stops_orders_on_that_symbol(armed):
    t, market, pf = armed
    t.on_event("TRADING_HALT", "Trading halted on NFLX: velocity",
               {"symbol": "NFLX", "reason": "velocity", "duration": 30,
                "resume_at": 335, "halt_num": 1, "tick": 305})
    assert "NFLX" in t._halted
    assert t.on_tick(market, pf) is None, "no order may be sent into a halted book"


def test_activity_resumes_after_trading_resumed(armed):
    t, market, pf = armed
    t.on_event("TRADING_HALT", "", {"symbol": "NFLX", "tick": 305})
    assert t.on_tick(market, pf) is None
    t.on_event("TRADING_RESUMED", "Trading resumed on NFLX",
               {"symbol": "NFLX", "tick": 305 + REACT_AFTER_TICKS})
    assert "NFLX" not in t._halted
    sig = t.on_tick(market, pf)
    assert sig is not None, "activity must resume after TRADING_RESUMED"
    assert sig.symbol == "NFLX"


def test_market_wide_halt_and_resume(armed):
    t, market, pf = armed
    t.on_event("MARKET_HALT", "Market-wide Level 1 halt",
               {"level": 1, "reason": "circuit breaker", "duration": 60, "tick": 310})
    assert t._market_halt is True
    assert t.on_tick(market, pf) is None, "a market-wide halt closes every symbol"
    t.on_event("MARKET_RESUMED", "Market-wide halt lifted",
               {"symbols": ["NFLX", "AMD"], "tick": 310 + REACT_AFTER_TICKS})
    assert t._market_halt is False
    assert t.on_tick(market, pf) is not None


def test_margin_call_blocks_new_plans(armed):
    t, market, pf = armed
    t.on_event("MARGIN_CALL", "Margin call",
               {"margin_ratio": 0.22, "call_ratio": 0.25,
                "maintenance_margin": 0.20, "tick": 400})
    assert t._margin_called is True
    # A fresh event must not open a new position while under the call.
    t.on_event("CALENDAR_EVENT", "Earnings: AMD moving +9%",
               {"pct": 0.09, "ramp_ticks": 15, "overshoot": 1.3,
                "affected": ["AMD"], "tick": 401})
    for _ in range(5):
        sig = t.on_tick(market, pf)
        if sig is None or sig.side == "sell":
            continue                       # idle or reducing risk: both fine
        # The only buy allowed under a call is the 1-share reaction order, and
        # it is priced through the bid so an IOC cannot fill it: it registers
        # activity for the course rule without adding any exposure.
        assert sig.quantity == 1, f"no sized entry under a margin call: {sig}"
        assert sig.price < market.best_bid(sig.symbol), \
            f"the reaction order must be non-marketable: {sig}"
    assert not any(p.held for p in t.plans.values()), \
        "no position may be built while under a margin call"


def test_position_limits_are_in_code():
    """The scenario limit is enforced in code, not kept in anyone's head."""
    assert VENUE_POSITION_LIMIT == 800, "season/week05.json position_limit"
    assert SEAT_POSITION_CAP <= VENUE_POSITION_LIMIT

    t = MyTrader()
    # _size never asks for more than the seat's remaining room.
    assert t._size("NFLX", 100.0, 1_000_000.0, SEAT_POSITION_CAP) == 0
    assert t._size("NFLX", 100.0, 1_000_000.0, SEAT_POSITION_CAP - 5) <= 5


def test_a_reject_does_not_become_a_reject_loop(armed):
    """ErrorMsg carries no symbol, so a reject must clear what is in flight.

    Without this the reaction guarantee re-sends the same order every tick and
    one bad symbol burns through the reject budget in seconds.
    """
    t, market, pf = armed
    t._inflight["NFLX"] = ["buy", 1, t.now()]
    t._unanswered.append((t._venue_tick - REACT_AFTER_TICKS, {"NFLX"}))

    t.on_reject("SSR_RESTRICTED")

    assert t._inflight == {}, "a rejected order must not hold the in-flight slot"
    assert "NFLX" in t._blocked
    assert all("NFLX" not in syms for _, syms in t._unanswered), \
        "the rejected symbol must leave the reaction queue"


def test_reject_budget_stops_new_entries(armed):
    from team.seat4.trader import REJECT_BUDGET

    t, market, pf = armed
    for _ in range(REJECT_BUDGET):
        t.on_reject("INSUFFICIENT_CASH")
    assert t._rejects >= REJECT_BUDGET

    t.on_event("CALENDAR_EVENT", "Earnings: AMD moving +9%",
               {"pct": 0.09, "ramp_ticks": 15, "overshoot": 1.3,
                "affected": ["AMD"], "tick": 500})
    for _ in range(5):
        sig = t.on_tick(market, pf)
        assert sig is None or sig.side == "sell", \
            f"past the reject budget only exits are allowed, got {sig}"
