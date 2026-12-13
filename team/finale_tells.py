"""The house desk's tells, learned from the week-9 history (200 sessions).

What the history shows (scripts/finale_tells_study.py reproduces every number):

* The desk is always the aggressor. One desk ORDER can print several times in
  the same tick (it walks the book), so prints are first summed per
  (symbol, tick, side). Orders of 9+ shares are the desk working; orders of
  1-8 shares are tells.
* A tell is followed, exactly 3 ticks later, by the desk working ~5 ticks of
  9-20 share orders in one direction W, then by its unwind back to flat (the
  unwind is what pollutes the naive "where does the mark go" label).
* W is set by the tell's size q and by p, the side of the PREVIOUS tell in the
  same symbol (p = minus this tell's side when there is none yet):

      W = p * g(q),   g = +1 for q in {1, 5, 6, 8},  g = -1 for q in {2, 3, 4, 7}

  except that a q=3 or q=5 tell on the SAME side as p, or a q=4 or q=6 tell on
  the OPPOSITE side to p, means nothing (no work follows: 95 %+ of the time).
* Out of sample (train sessions 0-139, test 140-199; the rule has no fitted
  number in it): W right 84.5 % of the time for every q alike — the rule
  itself looks noisy by design. Neither the tell's side alone nor momentum
  beats 50 %, as the brief says. A gradient-boosting model over 35 features
  (book, momentum, desk inventory, timing, symbol...) did no better.

This module is pure logic (no I/O): feed it the desk's prints, poll it, get
decisions. team.trader_finale trades them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DESK_ID = "house_desk"
TELL_MAX_QTY = 8               # 1-8 share orders are tells; 9+ is the desk working
AGG_WINDOW_S = 0.25            # prints of one (symbol, side) this close together are one order
G = {1: 1, 5: 1, 6: 1, 8: 1, 2: -1, 3: -1, 4: -1, 7: -1}


@dataclass
class Tell:
    symbol: str
    side: int                  # the tell's own side: +1 desk bought, -1 desk sold
    qty: int
    prev: int                  # p: the previous tell's side in this symbol (or -side)
    direction: int             # W: +1 the desk will buy, -1 sell, 0 means nothing
    t: float                   # when the tell's first print arrived

    @property
    def why(self) -> str:
        if not self.direction:
            return f"tell {self.symbol} q{self.qty} side {self.side:+d} prev {self.prev:+d}: no view"
        return (f"tell {self.symbol} q{self.qty} side {self.side:+d} prev {self.prev:+d} -> desk "
                f"{'BUYS' if self.direction > 0 else 'SELLS'} in 3 ticks")


def rule(qty: int, side: int, prev: int) -> int:
    """W for a tell of `qty` shares on `side`, the previous tell having been on
    `prev` (0 = none). 0 = this tell means nothing."""
    if qty not in G:
        return 0
    p = prev if prev else -side
    if (qty in (3, 5) and p == side) or (qty in (4, 6) and p == -side):
        return 0
    return p * G[qty]


@dataclass
class _Open:
    qty: int
    first: float
    last: float


@dataclass
class TellTracker:
    agg_window_s: float = AGG_WINDOW_S
    prev: dict[str, int] = field(default_factory=dict)        # symbol -> side of its last tell
    _open: dict[tuple[str, int], _Open] = field(default_factory=dict)
    n_orders: int = 0
    n_tells: int = 0

    def reset(self) -> None:
        """A new session: the history starts again."""
        self.prev.clear()
        self._open.clear()

    def on_print(self, symbol: str, side: int, qty: int, now: float) -> list[Tell]:
        """One desk print. Returns tells completed by it (a print on a symbol
        and side whose open order has gone quiet closes that order first)."""
        out: list[Tell] = []
        key = (symbol, side)
        o = self._open.get(key)
        if o is not None and now - o.last > self.agg_window_s:
            out += self._close(key)
            o = None
        if o is None:
            self._open[key] = _Open(int(qty), now, now)
        else:
            o.qty += int(qty)
            o.last = now
        return out

    def poll(self, now: float) -> list[Tell]:
        """Tells whose order has been quiet for the aggregation window, in the
        order they started (the previous-tell state depends on that order)."""
        done = sorted((o.first, k) for k, o in self._open.items()
                      if now - o.last > self.agg_window_s)
        out: list[Tell] = []
        for _, k in done:
            out += self._close(k)
        return out

    def _close(self, key: tuple[str, int]) -> list[Tell]:
        o = self._open.pop(key)
        self.n_orders += 1
        if o.qty > TELL_MAX_QTY:
            return []                                          # the desk working: not a tell
        sym, side = key
        prev = self.prev.get(sym, 0)
        self.prev[sym] = side
        self.n_tells += 1
        return [Tell(sym, side, o.qty, prev or -side, rule(o.qty, side, prev), o.first)]
