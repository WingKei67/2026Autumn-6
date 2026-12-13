"""team/kill_switch.py — the guard that runs at the top of on_tick (HW 9).

`RiskGuard` is pure Python with an injectable clock and no I/O, so every
limit is unit-tested offline (tests/test_kill_switch.py). It enforces three
limits:

  * max position per symbol   |shares| after the order <= max_pos_shares
  * max gross notional        sum |shares| x mark <= max_gross_usd
  * daily-loss stop           equity <= start equity - max_daily_loss_usd:
                              the guard trips, sends one closing Signal per
                              call until the book is flat (or flatten_tries
                              run out), then returns None for the rest of
                              the session. It never re-arms by itself: only
                              `reset()` (a human, a new session) clears it.

It also refuses to trade on bad data: a signal with a zero/NaN price or
quantity is dropped; a symbol whose book is not two-sided right now, or
whose mid has not changed for stale_s seconds, gets no new risk; and a tick
where the equity cannot be marked (a held symbol whose book never showed a
finite price) sends nothing at all.

Only the part of an order that grows |position| uses the limits: an order
that reduces risk is never blocked (it may be cut to what reduces).

How a trader uses it (team/trader_shipped.py):

    def on_tick(self, market, portfolio):
        go, sig = self.guard.pre_tick(market, portfolio)   # before any signal logic
        if not go:
            return sig                                     # a flatten order, or None
        sig = <strategy>(market, portfolio)
        return self.guard.allow(sig, market, portfolio)    # cut to the limits

The live bot has other order paths besides on_tick (tells, news, secondary
venues). `on_trip` is called once when the guard trips; the shipped trader
uses it to latch team/risk.py's kill switch with flatten=True, which every
one of those paths already obeys.
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

from shared.messages import Signal

logger = logging.getLogger("team.kill_switch")


def finite_pos(x: Any) -> bool:
    """True for a real, finite, strictly positive number (not None, NaN, inf, 0, bool)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


@dataclass(frozen=True)
class GuardLimits:
    """Every threshold in one place. Each can be overridden from the
    environment as GUARD_<FIELD IN CAPS>, e.g. GUARD_MAX_DAILY_LOSS_USD=2500."""

    max_pos_shares: int = 200            # same per-symbol cap as team/risk.py (venue 1,000 / 4 seats, less margin)
    max_gross_usd: float = 135_000.0     # 90 % of the course's $150k seat rule
    max_daily_loss_usd: float = 5_000.0  # 2 % of a $250k seat; TRADER_GUIDE's MAX_DAILY_LOSS default
    flatten_tries: int = 20              # closing Signals sent after a trip before giving up (then None)
    stale_s: float = 60.0                # a mid unchanged this long is a stale price: no new risk on it
    cash_buffer: float = 0.001           # a buy needs price x qty x (1 + this) in cash (the fee)

    @classmethod
    def from_env(cls, **overrides: Any) -> GuardLimits:
        kw: dict[str, Any] = {}
        for f in fields(cls):
            raw = os.environ.get(f"GUARD_{f.name.upper()}")
            if raw is not None and raw.strip():
                kw[f.name] = int(raw) if f.type in (int, "int") else float(raw)
        kw.update(overrides)
        return cls(**kw)


class RiskGuard:
    """Position, notional and daily-loss limits in front of a strategy."""

    def __init__(self, limits: GuardLimits | None = None, *,
                 clock: Callable[[], float] = time.monotonic,
                 on_trip: Callable[[str], None] | None = None) -> None:
        self.limits = limits or GuardLimits()
        self.clock = clock
        self.on_trip = on_trip
        self.start_equity: float | None = None
        self.last_equity: float | None = None
        self.tripped = False
        self.trip_reason = ""
        self.flatten_sent = 0
        self.done = False                        # tripped and flat (or out of tries): None forever
        self._marks: dict[str, float] = {}       # last finite mid per symbol
        self._changed: dict[str, float] = {}     # when that mid last changed
        self.stats = {"blocked": 0, "cut": 0, "stale": 0, "no_book": 0, "bad_signal": 0,
                      "unmarked": 0, "flatten": 0}

    # ── marks and equity ──────────────────────────────────────────────────
    def observe(self, market) -> None:
        """Remember the last finite mid of every symbol the market shows."""
        now = self.clock()
        try:
            syms = list(market.symbols())
        except Exception:                        # noqa: BLE001 — a broken market view marks nothing
            return
        for s in syms:
            try:
                m = market.mid_price(s)
            except Exception:                    # noqa: BLE001
                m = None
            if finite_pos(m):
                if self._marks.get(s) != m:
                    self._changed[s] = now
                self._marks[s] = float(m)

    def mark(self, symbol: str) -> float | None:
        return self._marks.get(symbol)

    def stale(self, symbol: str) -> bool:
        t = self._changed.get(symbol)
        return t is None or self.clock() - t > self.limits.stale_s

    @staticmethod
    def _two_sided(market, symbol: str) -> bool:
        try:
            return finite_pos(market.best_bid(symbol)) and finite_pos(market.best_ask(symbol))
        except Exception:                        # noqa: BLE001
            return False

    def equity(self, portfolio) -> float | None:
        """cash + sum q x mark, on the last good marks. None if a held symbol
        was never marked or the cash is not a number."""
        cash = getattr(portfolio, "cash", None)
        if not isinstance(cash, (int, float)) or not math.isfinite(cash):
            return None
        eq = float(cash)
        for s, q in (getattr(portfolio, "positions", None) or {}).items():
            if not q:
                continue
            m = self._marks.get(s)
            if m is None:
                return None
            eq += q * m
        return eq

    def gross(self, positions: dict) -> float:
        return sum(abs(q) * self._marks.get(s, 0.0) for s, q in positions.items() if q)

    # ── the kill switch ───────────────────────────────────────────────────
    def trip(self, reason: str) -> None:
        if self.tripped:
            return
        self.tripped = True
        self.trip_reason = reason
        logger.error("GUARD KILL SWITCH ON: %s — flattening, then no orders for the session", reason)
        if self.on_trip is not None:
            try:
                self.on_trip(reason)
            except Exception:
                logger.exception("GUARD on_trip callback failed")

    def reset(self) -> None:
        """A human (or a new session) re-arms the guard; the start equity is re-learned."""
        logger.warning("GUARD reset (was: %s)", self.trip_reason or "armed")
        self.tripped = self.done = False
        self.trip_reason = ""
        self.flatten_sent = 0
        self.start_equity = None

    def _flatten_signal(self, market, positions: dict) -> Signal | None:
        """One IOC-style order closing the largest open position, or None when flat."""
        open_ = [(abs(q) * self._marks.get(s, 0.0), s, q) for s, q in positions.items() if q]
        if not open_:
            return None
        _, sym, q = max(open_)
        side = "sell" if q > 0 else "buy"
        px = None
        try:
            px = market.best_bid(sym) if side == "sell" else market.best_ask(sym)
        except Exception:                        # noqa: BLE001
            px = None
        if not finite_pos(px):
            px = self._marks.get(sym)
        if not finite_pos(px):
            return None
        return Signal(symbol=sym, side=side, quantity=int(abs(q)), price=round(float(px), 2))

    def pre_tick(self, market, portfolio) -> tuple[bool, Signal | None]:
        """Run first in on_tick. Returns (go, signal): go=False means on_tick
        must return `signal` (a flatten order, or None) without asking the
        strategy anything."""
        if self.done:
            return False, None
        self.observe(market)
        positions = dict(getattr(portfolio, "positions", None) or {})
        if self.tripped:
            sig = self._flatten_signal(market, positions)
            if sig is None or self.flatten_sent >= self.limits.flatten_tries:
                self.done = True
                if sig is not None:
                    logger.error("GUARD: flatten gave up after %d orders; left %s",
                                 self.flatten_sent, {s: q for s, q in positions.items() if q})
                return False, None
            self.flatten_sent += 1
            self.stats["flatten"] += 1
            return False, sig
        eq = self.equity(portfolio)
        if eq is None:
            self.stats["unmarked"] += 1
            return False, None                   # cannot mark the book: do not trade blind
        self.last_equity = eq
        if self.start_equity is None:
            if eq <= 0:
                return False, None               # books not in yet (live: before the first sync)
            self.start_equity = eq
        loss = self.start_equity - eq
        if loss >= self.limits.max_daily_loss_usd:
            self.trip(f"daily loss ${loss:,.2f} >= ${self.limits.max_daily_loss_usd:,.2f}")
            return self.pre_tick(market, portfolio)
        return True, None

    # ── the per-order limits ──────────────────────────────────────────────
    def allow(self, sig: Signal | None, market, portfolio) -> Signal | None:
        """Cut a strategy's signal to the limits; None if nothing of it may go."""
        if sig is None:
            return None
        if self.tripped or self.done:
            self.stats["blocked"] += 1
            return None
        qty, px, side, sym = sig.quantity, sig.price, sig.side, sig.symbol
        if not isinstance(qty, int) or qty <= 0 or side not in ("buy", "sell"):
            self.stats["bad_signal"] += 1
            return None
        mark = self._marks.get(sym)
        if not finite_pos(px) or mark is None:
            self.stats["bad_signal"] += 1        # zero / NaN price, or a symbol we cannot mark
            return None
        positions = dict(getattr(portfolio, "positions", None) or {})
        pos = int(positions.get(sym, 0))
        sign = 1 if side == "buy" else -1
        reduce = min(qty, abs(pos)) if pos * sign < 0 else 0
        add = qty - reduce
        if add > 0:
            lim = self.limits
            if not self._two_sided(market, sym):
                self.stats["no_book"] += 1         # the book (or one side of it) is gone right now
                add = 0
            elif self.stale(sym):
                self.stats["stale"] += 1
                add = 0
            # position: |pos| after the reducing part is 0 (or pos itself if nothing reduces)
            base = 0 if reduce else abs(pos)
            add = min(add, max(0, lim.max_pos_shares - base))
            # gross notional, on marks
            gross_after_reduce = self.gross(positions) - reduce * mark
            add = min(add, max(0, int((lim.max_gross_usd - gross_after_reduce) // mark)))
            # cash, for a buy (a short sale is margin-checked by the venue)
            if side == "buy":
                cash = getattr(portfolio, "cash", 0.0)
                cash = cash if isinstance(cash, (int, float)) and math.isfinite(cash) else 0.0
                afford = int(max(0.0, cash) // (px * (1 + lim.cash_buffer)))
                add = min(add, max(0, afford - reduce))
        out = reduce + add
        if out <= 0:
            self.stats["blocked"] += 1
            return None
        if out < qty:
            self.stats["cut"] += 1
            return sig.model_copy(update={"quantity": out})
        return sig
