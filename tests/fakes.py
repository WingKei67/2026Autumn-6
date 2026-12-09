"""Hand-built market and portfolio doubles for the HW 9 tests (no network).

FakeMarket speaks the read surface on_tick() is written against
(symbols / mid_price / best_bid / best_ask / spread / prices); a book can be
two-sided, one-sided, empty, or carry NaN / zero prices. FakePortfolio is
the matching portfolio view; FakeClock drives the guard's stale timer.
"""
from __future__ import annotations

import math


class FakeMarket:
    def __init__(self, books: dict[str, tuple] | None = None) -> None:
        # books: symbol -> (bid, ask); either side may be None / NaN / 0
        self.books: dict[str, tuple] = dict(books or {})
        self.history: dict[str, list[float]] = {s: [] for s in self.books}
        self._record()

    @classmethod
    def two_sided(cls, **mids: float) -> FakeMarket:
        return cls({s: (m - 0.05, m + 0.05) for s, m in mids.items()})

    def set(self, symbol: str, bid, ask) -> None:
        self.books[symbol] = (bid, ask)
        self._record()

    def drop(self, symbol: str) -> None:
        """The book disappears: the symbol is gone from the feed."""
        self.books.pop(symbol, None)

    def _record(self) -> None:
        for s in self.books:
            m = self.mid_price(s)
            if m is not None and math.isfinite(m):
                self.history.setdefault(s, []).append(m)

    def symbols(self) -> list[str]:
        return list(self.books)

    def best_bid(self, s):
        return self.books.get(s, (None, None))[0]

    def best_ask(self, s):
        return self.books.get(s, (None, None))[1]

    def mid_price(self, s):
        bid, ask = self.best_bid(s), self.best_ask(s)
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    def spread(self, s):
        bid, ask = self.best_bid(s), self.best_ask(s)
        return None if bid is None or ask is None else ask - bid

    def prices(self, s) -> list[float]:
        return list(self.history.get(s, []))


class FakePortfolio:
    def __init__(self, cash: float = 100_000.0, positions: dict | None = None,
                 marks: dict | None = None) -> None:
        self.cash = cash
        self.positions = dict(positions or {})
        self.realized_pnl = 0.0
        self.total_fees_paid = 0.0
        self.marks = dict(marks or {})

    def net_worth(self, _market=None) -> float:
        return self.cash + sum(q * self.marks.get(s, 0.0) for s, q in self.positions.items())

    def can_buy(self, symbol, qty, price) -> bool:
        return self.cash >= price * qty * 1.001

    def can_sell(self, symbol, qty) -> bool:
        return self.positions.get(symbol, 0) >= qty

    def fill(self, symbol: str, side: str, qty: int, price: float) -> None:
        sign = 1 if side == "buy" else -1
        self.positions[symbol] = self.positions.get(symbol, 0) + sign * qty
        self.cash -= sign * qty * price


class FakeClock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


# ── the live plumbing, with no socket ───────────────────────────────────────
class RecordingWS:
    """Stands in for the websocket: records what the bot sends; iterating it
    yields `frames` and then raises `error` (a dropped connection)."""

    def __init__(self, frames=(), error: Exception | None = None) -> None:
        self.sent: list[str] = []
        self.frames = list(frames)
        self.error = error

    async def send(self, raw) -> None:
        self.sent.append(raw)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for f in self.frames:
            yield f
        if self.error is not None:
            raise self.error

    async def close(self) -> None:
        pass

    def orders(self) -> list[dict]:
        import json
        return [json.loads(r) for r in self.sent if '"place_order"' in r]


def live_bot(owner, positions: dict | None = None, mid: float = 300.0, clock=None):
    """A FinaleBot around `owner`, mid-session, books in, one AAPL quote, no network."""
    import time

    from shared.messages import BookSnapshot

    import team.trader_finale as fin
    from team.risk import PRIMARY

    bot = fin.FinaleBot(owner, [])
    if clock is not None:
        bot.risk.clock = clock
    bot._ws = RecordingWS()
    bot._session_open, bot.auction = True, False
    bot._open_t = time.monotonic() - 1000
    bot.portfolio.cash = 300_000.0
    bot.portfolio.positions = dict({"AAPL": 50} if positions is None else positions)
    owner.books_ready = True
    bot.risk.on_connect(PRIMARY)
    bot.risk.set_start_nw(300_000.0)
    snap = BookSnapshot(symbol="AAPL", bids=[[mid - 0.05, 40]], asks=[[mid + 0.05, 40]],
                        mid_price=mid, spread=0.1, ref_price=mid)
    bot.market.update_book(snap)
    bot.risk.on_quote(PRIMARY, "AAPL", mid - 0.05, mid + 0.05, mid)
    bot._tokens = 10.0
    return bot
