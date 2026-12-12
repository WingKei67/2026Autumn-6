"""Shared fakes for the tests/test_risk_*.py files (Phase 3 evidence).

The fakes expose exactly the read surface the bot uses: best bid/ask, mid, spread
and the displayed depth for the market; positions, cash and net worth for the
portfolio. Prices are chosen so the arithmetic in each assertion is easy to check.
"""

from __future__ import annotations

import asyncio

from shared.messages import PlaceOrder
from team.seat4.risk import RiskLimits, RiskManager
from team.seat4.trader import MyTrader, _Bot

T0 = 1_000_000.0          # a fixed epoch for the frozen clock


class FakeMarket:
    def __init__(self, quotes: dict[str, tuple[float, float]], depth: int = 500) -> None:
        self.quotes = dict(quotes)
        self.depth = depth

    @property
    def _books(self):
        return {s: {"bids": [[b, self.depth]], "asks": [[a, self.depth]]} for s, (b, a) in self.quotes.items()}

    def symbols(self): return list(self.quotes)
    def best_bid(self, s): return self.quotes.get(s, (None, None))[0]
    def best_ask(self, s): return self.quotes.get(s, (None, None))[1]

    def mid_price(self, s):
        b, a = self.quotes.get(s, (None, None))
        return (a + b) / 2 if a and b else None

    def spread(self, s):
        b, a = self.quotes.get(s, (None, None))
        return a - b if a and b else None

    def prices(self, s): return []


class FakePortfolio:
    def __init__(self, positions: dict[str, int] | None = None, cash: float = 200_000.0,
                 market: FakeMarket | None = None) -> None:
        self.positions = dict(positions or {})
        self.cash = cash
        self.market = market

    def net_worth(self, market=None):
        m = market or self.market
        return self.cash + sum(q * (m.mid_price(s) or 0.0) for s, q in self.positions.items()) if m else self.cash

    def can_buy(self, s, qty, px): return self.cash >= qty * px
    def can_sell(self, s, qty): return self.positions.get(s, 0) >= qty


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def make_risk(tmp_path, clock: Clock | None = None, **limits) -> RiskManager:
    return RiskManager(RiskLimits(**limits), seat="test_seat", clock=clock or Clock(), state_dir=tmp_path)


def make_trader(tmp_path, clock: Clock, **limits) -> MyTrader:
    """A MyTrader whose risk layer uses the test clock and a temp state dir."""
    t = MyTrader()
    t.now = clock
    t.risk = make_risk(tmp_path, clock, **limits)
    return t


class SentLog:
    """Replaces _Bot._send: records every order that would have hit the wire."""

    def __init__(self) -> None:
        self.orders: list[PlaceOrder] = []

    async def __call__(self, msg) -> None:
        if isinstance(msg, PlaceOrder):
            self.orders.append(msg)


def make_bot(tmp_path, clock: Clock, market: FakeMarket, positions: dict[str, int],
             cash: float = 200_000.0, **limits) -> tuple[_Bot, SentLog]:
    """A _Bot ready to send: session open, no auction, books synced."""
    trader = make_trader(tmp_path, clock, **limits)
    bot = _Bot(trader)
    bot.market = market
    bot.portfolio.positions = dict(positions)
    bot.portfolio.cash = cash
    bot.portfolio.net_worth = lambda m=None: cash + sum(q * (market.mid_price(s) or 0) for s, q in positions.items())
    bot._session_open, bot.auction, bot._resync, bot._first_book = True, False, False, False
    for s in market.quotes:
        trader._mids[s] = market.mid_price(s)
        trader._refs[s] = market.mid_price(s)
    sent = SentLog()
    bot._send = sent
    return bot, sent


def place(bot: _Bot, signal) -> None:
    asyncio.run(bot._place_order(signal))
