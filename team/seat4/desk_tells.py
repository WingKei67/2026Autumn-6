"""
team/desk_tells.py — read the house desk's tells (finale, Phase 5).

The finale venues run a house execution desk (prints with buyer_id / seller_id =
"house_desk"). Now and then it sends a SMALL marketable order — a tell — and some
tells announce the large order the desk works three ticks later.

The rule, learned from the week-9 history (week9/tells_dataset.py, 200 sessions;
train sessions 0–99, test sessions 100–199):

    tell of 3 or 6 shares → the desk then works a large order in the SAME direction
    tell of 4 or 5 shares → in the OPPOSITE direction
    tell of 1, 2, 7 or 8  → nothing to read (the next burst's side is a coin flip)

On held-out sessions the rule's side matches the desk's later burst 84.4% of the
time (per-session minimum 78.4%); the tell's own side and price momentum score 50%.

One desk order can print in several pieces (a 17-lot as 10 + 7), so prints of the
same symbol and side are summed over AGG_S before the size is read.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DESK_ID = "house_desk"
TELL_MAX = 8                                   # 1–8 shares: a tell; ≥ 9: the desk working an order
RULE: dict[int, int] = {3: +1, 6: +1, 4: -1, 5: -1}   # tell size → +1 follow, −1 fade
AGG_S = 0.15                                   # sum the pieces of one desk order


@dataclass(frozen=True)
class Tell:
    """One tell the rule can read: trade `direction` (+1 buy, −1 sell) on `symbol`."""

    symbol: str
    desk_side: int        # +1 the desk bought, −1 it sold
    quantity: int
    direction: int
    seen_at: float


@dataclass
class TellDetector:
    """Feed every house-desk print; poll() returns the tells whose order has finished printing."""

    agg_s: float = AGG_S
    _open: dict[tuple[str, int], list[float]] = field(default_factory=dict)   # (sym, side) → [qty, first_t]
    seen: int = 0              # desk orders of 1–8 shares
    symbols_seen: set[str] = field(default_factory=set)   # every name the desk has printed in
    readable: int = 0          # of which the rule reads a direction

    def on_desk_print(self, symbol: str, desk_side: int, quantity: int, now: float) -> None:
        """One print where the desk was a counterparty (it is always the aggressor)."""
        self.symbols_seen.add(symbol)
        key = (symbol, desk_side)
        cur = self._open.get(key)
        if cur is None or now - cur[1] > self.agg_s:
            self._open[key] = [float(quantity), now]
        else:
            cur[0] += quantity

    def poll(self, now: float) -> list[Tell]:
        """Desk orders whose aggregation window has closed, read through the rule."""
        out: list[Tell] = []
        for key in [k for k, v in self._open.items() if now - v[1] >= self.agg_s]:
            qty, t0 = self._open.pop(key)
            q = int(qty)
            if q > TELL_MAX:
                continue
            self.seen += 1
            follow = RULE.get(q)
            if follow is None:
                continue
            self.readable += 1
            out.append(Tell(key[0], key[1], q, follow * key[1], t0))
        return out
