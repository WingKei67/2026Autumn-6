"""
team/seat2/trader.py — 6 Rings trader: two strategies behind one set of hard limits.

    RiskTrader       the shared part: hard limits, halts, order lifecycle, equity floor
    MomentumTrader   the Phase 2 signal (price momentum)
    EventTrader      the event bot that ran Sessions 3–6 (RIDE / FADE on CALENDAR_EVENT)
    LinkTrader       week 8: the three hidden lead-lag links, sized by their edge vs the fees —
                     a round trip only when the echo beats its cost, else 1-share "tags" up to
                     LINK_MIN_ORDERS per session (the graded orders), never a second fee
    MyTrader         whichever STRATEGY selects: "momentum" (default), "event", "link", or
                     "finale" (team/seat2/finale.py: the desk's tells, NEWS, a flat ARENA-10)

Week 8 (multi-venue) — every strategy, in RiskTrader
    on_ipo           bid IPO_SHARES at the top of the range (LUNA bookbuild t150–t450)
    best_venue       buy → lowest ask × (1 + taker), sell → highest bid × (1 − taker),
                     over the venues team/seat2/live.py connects (EXCHANGE_URLS, primary first)

MomentumTrader
    r = mid now / mid LOOKBACK snapshots ago − 1          (only data up to now)
    r > ENTRY → buy; sell after HOLD_S, when r turns negative, or STOP under entry.

EventTrader — every CALENDAR_EVENT carries the move (pct), its ramp and overshoot
    pct > 0  RIDE  buy at once (≤ half the move), sell at 90 % of the overshoot peak
    pct < 0  FADE  sell what we hold before the drop, buy it back (and more) at the
                   overshoot trough, sell the extra on the rebound
    A leg is traded only if its designed edge beats the round-trip taker fee.

Flashes (week 7) — handled in RiskTrader, so both strategies get it
    FLASH event → within FLASH_ACT_S one order on that symbol:
        drop → buy FLASH_SHARES at most half-way down, sell after it walks back
        jump → sell what we hold, at least half-way up, buy back after it walks back
        otherwise (strategy busy in it / nothing to sell) → 1-share buy far below
        the market, which will not fill.

Hard limits — every order goes through RiskTrader._check()
    never short · ≤ SEAT_CAP shares per symbol · the team's position limit · nothing
    while halted · price inside the LULD band · cash reserve (orders in flight counted)
    · one order in flight per symbol · below EQUITY_FLOOR × start: sell only
    · liquidated: nothing · an order within RESUME_S of every TRADING_RESUMED

Run:      TEAM_ID=6_rings_trader_2 [STRATEGY=event] python -m team.seat2.trader
Finale:   TEAM_ID=6_rings_trader_2 STRATEGY=finale TICK_INTERVAL=0.25 python -m team.seat2.trader
Week 8:   TEAM_ID=6_rings_trader_2 STRATEGY=link \
          EXCHANGE_URLS=wss://feed.algoarena-st.duckdns.org,wss://feed-8773.algoarena-st.duckdns.org \
          python -m team.seat2.trader
Backtest: python scripts/phase2_sim.py        (MomentumTrader in SimSession — Phase 2)
          python scripts/phase2_backtest.py   (both strategies on the recorded sessions)
"""

from __future__ import annotations

import collections
import logging
import math
import os
import time
from dataclasses import dataclass

from arena import Signal, Trader            # arena must come first: it puts engine/ on sys.path
import trader.config as _config

# Sizing and order prices
SEAT_CAP = int(os.environ.get("SEAT_POSITION_CAP", "150"))   # shares per symbol, this seat
ORDER_MAX = 60            # shares per order
CASH_RESERVE = 0.10       # keep 10 % of net worth in cash
SLIPPAGE = 0.003          # IOC limit = touch ± 0.3 %
FEE_BUFFER = 0.004        # cost estimate per share: price × (1 + fee + margin)

# Hard limits
TEAM_LIMIT = int(os.environ.get("TEAM_POSITION_LIMIT", "1000"))   # scenario position_limit
TEAM_BUFFER = 50          # leaderboard lag + the broker's resting quotes
LULD_BAND = 0.075         # the venue rejects prices > 8 % from the mark
EQUITY_FLOOR = 0.70       # the venue liquidates at 50 %
HALT_GRACE_S = 30.0       # no RESUMED this long after a halt should have ended → assume resumed
RESUME_S = 3.0            # an order within 3 s of every resume
INFLIGHT_TTL_S = 0.3      # an ACK'd IOC is over 0.3 s later
PENDING_TTL_S = 10.0      # no answer at all → stop waiting

# Flashes (week 7): a 1.5–2.5 % jump on one venue that walks back within ~2 ticks
FLASH_SHARES = 50         # shares we trade on one flash
FLASH_ACT_S = 4.0         # the course wants an order within 5 s of the FLASH event; we use 4
TICK_S = 1.0              # one venue tick is about one second
FLASH_TAKER_DEFAULT = 0.02  # until the venue's FEE_SCHEDULE arrives, assume the house fee (200 bp)

# IPO (week 8: LUNA, 3,000 shares, range 45–52)
IPO_SHARES = int(os.environ.get("IPO_SHARES", "100"))

log = logging.getLogger("team.seat2.trader")


@dataclass
class Flash:
    """One flash we are reacting to.

    Step 1 (entry): right away, send ONE order on the flashed symbol.
        price dropped → buy  (the price should come back up)
        price jumped  → sell what we hold (we buy it back after it drops again)
        nothing sensible to do → a 1-share buy far below the market, which will
        not fill; it only shows the venue that we saw the flash.
    Step 2 (exit): once the price has walked back, undo the entry.
    """

    side: str             # our entry side: "buy" or "sell"
    limit: float          # entry price: never worse than half-way into the flash
    t: float              # when the FLASH event arrived
    exit_at: float        # when the price should be back to normal
    trade: bool           # False → only the 1-share "we saw it" order
    sent_t: float = 0.0   # when the entry order went out (0 = not yet)
    qty: int = 0          # shares the entry got us (filled in by on_fill)


def _flash_pct(data: dict) -> float:
    """The flash size as a fraction: 0.02 means 2 %. Accepts "2.0" for 2 % too."""
    pct = float(data.get("pct") or 0.0)
    return pct / 100 if abs(pct) > 0.5 else pct


# ═════════════════════════════════════════════════════════════════════════════
# The shared part
# ═════════════════════════════════════════════════════════════════════════════

class RiskTrader(Trader):
    """Hard limits, halts and the order lifecycle. A strategy implements decide()."""

    def __init__(self) -> None:
        self.now = time.time                  # the backtesters replace this with simulated time
        self.owe: dict[str, float] = {}       # symbol → some order is due by this time
        self.halted: dict[str, float] = {}    # symbol → stop waiting for its RESUMED at
        self.market_halt_until = 0.0
        self.liquidated = False
        self.mids: dict[str, float] = {}      # last two-sided mid per symbol
        # filled in by the live plumbing (team/seat2/live.py)
        self.start_nw = float(os.environ.get("STARTING_CASH", "0"))
        self._board_nw = 0.0
        self.team_board: dict[str, int] = {}
        self.my_board: dict[str, int] = {}
        self._refs: dict[str, float] = {}
        self._portfolio = None
        self._inflight: dict[str, list] = {}  # symbol → [side, qty, price, t, acked]
        self._pending: collections.deque[str] = collections.deque()
        self.flashes: dict[str, Flash] = {}   # symbol → the flash we are trading in it
        self.flash_taker = FLASH_TAKER_DEFAULT  # this venue's taker fee (FEE_SCHEDULE updates it)
        # Multi-venue (week 8): team/seat2/live.py fills venues (primary first); the
        # router picks one per order and leaves it here for _place_order
        self.venues: list = []
        self._route = None
        self.tick = 0                         # the primary venue's tick (leaderboard)

    def decide(self, market, portfolio, now: float) -> Signal | None:
        """The strategy: at most one order (already passed through _check)."""
        return None

    def busy(self, symbol: str) -> bool:
        """True if the strategy has its own trade open in this symbol (a flash leaves it alone)."""
        return False

    def on_venue_tick(self, tick: int) -> None:
        """The primary's tick, from its leaderboard (broadcast every ~2 s)."""
        self.tick = tick

    def on_ref(self, symbol: str, mark: float) -> None:
        """Every primary snapshot's mark (ref_price), as it arrives."""

    # ── IPO: every strategy bids (week 8: LUNA, bookbuild t150–t450) ────

    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int, data: dict):
        """Bid the top of the range (the sure allocation) for IPO_SHARES, within cash and the seat cap."""
        cash = self._portfolio.cash if self._portfolio else 0.0
        qty = min(IPO_SHARES, SEAT_CAP, int((1 - CASH_RESERVE) * cash / hi)) if hi else 0
        log.info("IPO %s range %.2f–%.2f, %d shares → bid %d @ %.2f", symbol, lo, hi, shares, qty, hi)
        return (qty, hi) if qty > 0 else None

    # ── multi-venue routing: NBBO + each venue's taker fee ──────────────

    def pop_route(self):
        """The venue the last returned Signal goes to (None = the primary). Read once."""
        v, self._route = self._route, None
        return v

    def best_venue(self, s: str, side: str, qty: int, venues=None):
        """(venue, touch) with the best all-in price for `qty` shares, or (None, None).

        buy  → lowest  ask × (1 + taker)     sell → highest bid × (1 − taker)
        A venue counts only if it is connected, trading, not halted in s, and the
        order fits there (never short; the seat cap). Ties go to the primary.
        """
        best, best_px, best_touch = None, None, None
        for v in (self.venues if venues is None else venues):
            if not v.tradable(s):
                continue
            touch = v.market.best_ask(s) if side == "buy" else v.market.best_bid(s)
            if not touch:
                continue
            pos = v.portfolio.positions.get(s, 0)
            if (side == "sell" and pos < qty) or (side == "buy" and pos + qty > SEAT_CAP):
                continue
            fee = v.taker if v.taker is not None else FLASH_TAKER_DEFAULT
            px = touch * (1 + fee) if side == "buy" else -touch * (1 - fee)   # lower is better
            if best_px is None or px < best_px - 1e-9:
                best, best_px, best_touch = v, px, touch
        return best, best_touch

    def _order_on(self, venue, s: str, side: str, qty: int, touch: float) -> Signal | None:
        """An IOC limit touch ± SLIPPAGE on `venue`, through that venue's hard limits."""
        px = touch * (1 + SLIPPAGE) if side == "buy" else touch * (1 - SLIPPAGE)
        sig = self._check(Signal(symbol=s, side=side, quantity=qty, price=round(px, 2)),
                          venue.portfolio, venue)
        if sig and venue is not self._primary():
            self._route = venue
        return sig

    def _primary(self):
        return self.venues[0] if self.venues else None

    # ── every tick ──────────────────────────────────────────────────────

    def on_tick(self, market, portfolio):
        now = self.now()
        self._inflight = {s: f for s, f in self._inflight.items()
                          if now - f[3] < (INFLIGHT_TTL_S if f[4] else PENDING_TTL_S)}
        if self.liquidated:
            return None
        for s in market.symbols():           # a one-sided book's mid is a model value, not a price
            if market.best_bid(s) and market.best_ask(s) and (mid := market.mid_price(s)):
                self.mids[s] = mid
        if self.below_floor():                                       # sell everything
            for s, pos in portfolio.positions.items():
                bid = market.best_bid(s)
                if pos > 0 and bid and (sig := self._order(s, "sell", pos, bid, portfolio)):
                    return sig
            return None
        # A flash lasts ~2 s, so it goes first; then the strategy; then the reaction orders
        return (self._flash_step(market, portfolio, now)
                or self.decide(market, portfolio, now)
                or self._reaction(market, portfolio, now))

    # ── flashes ─────────────────────────────────────────────────────────

    def on_flash(self, symbol: str, data: dict) -> None:
        """FLASH event: plan the entry. The order itself goes out on the next tick."""
        pct = _flash_pct(data)
        # the venue tells us the price before the flash; else the last mid we saw
        pre = float(data.get("start_price") or 0) or self.mids.get(symbol)
        if not pct or not pre:
            return
        now = self.now()
        pos = self._portfolio.positions.get(symbol, 0) if self._portfolio else 0
        side = "buy" if pct < 0 else "sell"
        # Trade it for real only if
        #   - it pays: we enter at most half-way into the move, so we earn at most
        #     |pct| / 2, and we pay the taker fee twice (in and out);
        #   - the strategy is not using this symbol;
        #   - for a jump, we hold shares to sell (this seat never goes short).
        pays = abs(pct) / 2 > 2 * self.flash_taker
        trade = pays and not self.busy(symbol) and (side == "buy" or pos > 0)
        revert_s = int(data.get("revert_ticks") or 2) * TICK_S
        self.flashes[symbol] = Flash(
            side=side,
            limit=round(pre * (1 + pct / 2), 2),        # half-way into the move
            t=now,
            exit_at=now + revert_s + 0.5,
            trade=trade,
        )
        log.info("FLASH %s %+.1f%% (pre %.2f) → %s", symbol, pct * 100, pre,
                 f"{side} {FLASH_SHARES} @ {pre * (1 + pct / 2):.2f}" if trade else "1-share order only")

    def _flash_step(self, market, portfolio, now: float) -> Signal | None:
        """At most one order for the flashes: entries first, then exits."""
        for s, f in list(self.flashes.items()):
            # Step 1: the entry, within FLASH_ACT_S of the event
            if not f.sent_t:
                if now > f.t + FLASH_ACT_S:
                    log.warning("FLASH %s missed: no order within %.0f s", s, FLASH_ACT_S)
                    del self.flashes[s]
                    continue
                if f.trade:
                    sig = Signal(symbol=s, side=f.side, quantity=FLASH_SHARES, price=f.limit)
                else:
                    bid = market.best_bid(s)
                    if not bid:
                        continue
                    sig = Signal(symbol=s, side="buy", quantity=1, price=round(bid * 0.98, 2))
                sig = self._check(sig, portfolio)
                if sig:
                    f.sent_t = now
                    log.info("FLASH %s order out %.2f s after the event", s, now - f.t)
                    return sig
                continue
            # Step 2: the exit
            if f.qty <= 0:
                if now > f.sent_t + 2.0:     # the entry IOC is long over and got nothing: done
                    del self.flashes[s]
                continue
            if now < f.exit_at:
                continue                     # not reverted yet: wait
            if f.side == "buy":
                bid = market.best_bid(s)
                sig = self._order(s, "sell", f.qty, bid, portfolio) if bid else None
            else:
                ask = market.best_ask(s)
                sig = self._order(s, "buy", f.qty, ask, portfolio) if ask else None
            if sig:
                return sig
        return None

    def _reaction(self, market, portfolio, now):
        """A 1-share IOC far from the market for every resume (and event) nothing else answered."""
        for s, due in list(self.owe.items()):
            bid = market.best_bid(s)
            if now < due or not bid or self.is_halted(s):
                continue
            sig = self._check(Signal(symbol=s, side="buy", quantity=1, price=round(bid * 0.98, 2)),
                              portfolio)
            if sig:
                return sig
        return None

    def _order(self, s: str, side: str, qty: int, touch: float, portfolio) -> Signal | None:
        px = touch * (1 + SLIPPAGE) if side == "buy" else touch * (1 - SLIPPAGE)
        return self._check(Signal(symbol=s, side=side, quantity=qty, price=round(px, 2)), portfolio)

    # ── venue events: halts and liquidation ─────────────────────────────

    def on_event(self, event: str, message: str, data: dict) -> None:
        sym, now = data.get("symbol"), self.now()
        if event == "TRADING_HALT" and sym:
            self.halt(sym, float(data.get("duration") or 300.0), data.get("reason", ""))
        elif event == "TRADING_RESUMED" and sym:
            self.halted.pop(sym, None)
            self.owe[sym] = now + RESUME_S
            log.info("RESUME %s — an order goes out within %.0f s", sym, RESUME_S)
        elif event == "MARKET_HALT":
            self.market_halt_until = now + float(data.get("duration") or 300.0) + HALT_GRACE_S
        elif event == "MARKET_RESUMED":
            self.market_halt_until = 0.0
            for s in self.mids:
                self.owe[s] = now + RESUME_S
        elif event == "LIQUIDATION" and data.get("team_id") == _config.TEAM_ID:
            self.liquidated = True
        elif event == "FLASH" and sym:
            self.on_flash(sym, data)
        elif event == "FEE_SCHEDULE" and data.get("taker") is not None:
            self.flash_taker = float(data["taker"])

    def halt(self, symbol: str, duration: float, reason: str = "") -> None:
        self.halted[symbol] = self.now() + duration + HALT_GRACE_S
        log.warning("HALT %s for %.0f s %s — nothing is sent", symbol, duration, reason)

    def is_halted(self, symbol: str) -> bool:
        now = self.now()
        if now < self.market_halt_until:
            return True
        until = self.halted.get(symbol)
        if until is not None and now >= until:              # missed the RESUMED
            del self.halted[symbol]
            self.owe[symbol] = now
            return False
        return until is not None

    # ── hard limits: the last word on every order ───────────────────────

    def _check(self, sig: Signal, portfolio, venue=None) -> Signal | None:
        """venue None / the primary: the limits as before. A secondary venue: its
        own halts, marks and cash; the team board is the primary's, so only the
        seat cap and the position limit apply there."""
        s = sig.symbol
        secondary = venue is not None and venue is not self._primary()
        halted = venue._venue_halted(s) if secondary else self.is_halted(s)
        if self.liquidated or halted or s in self._inflight:
            return None
        pos = portfolio.positions.get(s, 0)
        qty = min(int(sig.quantity), ORDER_MAX)
        if sig.side == "sell":
            qty = min(qty, pos)                                          # never short
        else:
            others = 0 if secondary else self.team_board.get(s, 0) - self.my_board.get(s, 0)
            qty = min(qty, SEAT_CAP - pos, TEAM_LIMIT - TEAM_BUFFER - others - pos,
                      self._affordable(sig.price, portfolio, secondary))
        if qty <= 0:
            return None
        refs = venue.refs if secondary else self._refs
        price, mark = sig.price, refs.get(s)              # the venue's own mark (ref_price)
        if mark:
            price = min(max(price, mark * (1 - LULD_BAND)), mark * (1 + LULD_BAND))
        return Signal(symbol=s, side=sig.side, quantity=qty, price=round(price, 2))

    def _affordable(self, price: float, portfolio, secondary: bool = False) -> int:
        spent = sum(f[1] * f[2] for f in self._inflight.values() if f[0] == "buy")
        nw = portfolio.cash if secondary else (self._board_nw or portfolio.cash)
        cash = portfolio.cash - spent - CASH_RESERVE * nw
        return max(0, int(cash / (price * (1 + FEE_BUFFER))))

    def _net_worth(self, portfolio) -> float:
        return portfolio.cash + sum(q * self.mids.get(s, 0.0) for s, q in portfolio.positions.items())

    def below_floor(self) -> bool:
        return bool(self.start_nw and self._board_nw and self._board_nw < EQUITY_FLOOR * self.start_nw)

    # ── order lifecycle (called by team/seat2/live.py and the backtesters) ────

    def on_sent(self, sig: Signal) -> None:
        self._inflight[sig.symbol] = [sig.side, sig.quantity, sig.price, self.now(), False]
        self._pending.append(sig.symbol)
        self.owe.pop(sig.symbol, None)                   # any order answers a reaction

    def on_answer(self, symbol: str | None) -> None:
        """ACK (names the symbol) or reject (names nothing: the oldest unanswered order)."""
        if symbol is None:
            if self._pending and (f := self._inflight.get(self._pending.popleft())) and not f[4]:
                f[3] = -1e18                             # rejected → over now
            return
        if symbol in self._pending:
            self._pending.remove(symbol)
        if (f := self._inflight.get(symbol)) and not f[4]:
            f[3], f[4] = self.now(), True

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        if (f := self._inflight.get(symbol)) and f[0] == side:
            f[1] -= quantity
            if f[1] <= 0:
                del self._inflight[symbol]
        if (fl := self.flashes.get(symbol)) and fl.trade:
            if side == fl.side:
                fl.qty += quantity               # the entry filled
            else:
                fl.qty -= quantity               # the exit filled
                if fl.qty <= 0:
                    del self.flashes[symbol]
                    log.info("FLASH %s round trip done", symbol)

    def on_reconnect(self) -> None:
        self._inflight.clear()
        self._pending.clear()

    def run(self) -> None:
        from team.seat2.live import run_live
        run_live(self)


# ═════════════════════════════════════════════════════════════════════════════
# Strategy 1 — momentum (the Phase 2 signal)
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Position:
    """One momentum trade in one symbol."""

    t: float              # when we decided to buy
    entry: float          # the ask at that moment
    want: int = 0         # shares to buy (set at the first order)
    qty: int = 0          # shares held from this trade
    exiting: bool = False


class MomentumTrader(RiskTrader):
    """Buy short-term strength, sell when it fades.
    LOOKBACK and ENTRY were chosen on SimSession seeds 0–9 only (BACKTEST.md)."""

    LOOKBACK = 60          # snapshots      — the training-grid choice (scripts/phase2_sim.py)
    ENTRY = 0.01           # +1 % over the lookback
    HOLD_S = 60.0
    STOP = 0.01            # 1 % under the entry
    COOLDOWN_S = 60.0      # after an exit, wait before buying that symbol again
    RISK_FRACTION = 0.2    # one position uses at most 20 % of net worth
    ENTRY_WINDOW_S = 5.0   # keep trying to fill an entry for this long
    SIGNAL_DELAY = 0       # backtest only: read the feature this many snapshots late

    def __init__(self) -> None:
        super().__init__()
        self.open: dict[str, Position] = {}
        self.cooldown: dict[str, float] = {}

    def busy(self, symbol: str) -> bool:
        return symbol in self.open

    def momentum(self, market, s: str) -> float | None:
        """r = mid now / mid LOOKBACK snapshots ago − 1, read SIGNAL_DELAY snapshots late.

        O(1): two lookups in the price history, no copy of it (see _history)."""
        h, d, n = _history(market, s), self.SIGNAL_DELAY, self.LOOKBACK
        if len(h) < n + 1 + d or not h[-1 - d - n]:
            return None
        return h[-1 - d] / h[-1 - d - n] - 1.0

    def decide(self, market, portfolio, now):
        self.open = {s: p for s, p in self.open.items()               # entries that never filled
                     if p.qty > 0 or now <= p.t + self.ENTRY_WINDOW_S}
        for s in market.symbols():                                   # new signals
            ask, r = market.best_ask(s), self.momentum(market, s)
            if ask and r is not None and r > self.ENTRY and s not in self.open \
                    and s not in self.flashes \
                    and now >= self.cooldown.get(s, 0.0):     # a flash jump is not momentum
                self.open[s] = Position(now, ask)
        for s, p in list(self.open.items()):                         # exits first
            if p.qty > 0 and (p.exiting or self._exit_due(p, market, s, now)):
                p.exiting = True
                bid = market.best_bid(s)
                if bid and (sig := self._order(s, "sell", p.qty, bid, portfolio)):
                    return sig
        for s, p in self.open.items():                               # then entries
            ask = market.best_ask(s)
            if p.exiting or not ask or ask > p.entry * (1 + SLIPPAGE) or now > p.t + self.ENTRY_WINDOW_S:
                continue
            p.want = p.want or int(self.RISK_FRACTION * self._net_worth(portfolio) / ask)
            if p.qty < p.want and (sig := self._check(Signal(
                    symbol=s, side="buy", quantity=p.want - p.qty,
                    price=round(min(ask * (1 + SLIPPAGE), p.entry * (1 + SLIPPAGE)), 2)), portfolio)):
                return sig
        return None

    def _exit_due(self, p: Position, market, s: str, now: float) -> bool:
        r = self.momentum(market, s)
        return (now >= p.t + self.HOLD_S or self.mids.get(s, p.entry) <= p.entry * (1 - self.STOP)
                or (r is not None and r < 0))

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        if p := self.open.get(symbol):
            p.qty += quantity if side == "buy" else -min(quantity, p.qty)
            if p.exiting and p.qty <= 0:
                del self.open[symbol]
                self.cooldown[symbol] = self.now() + self.COOLDOWN_S
        super().on_fill(side, symbol, quantity, price)


# ═════════════════════════════════════════════════════════════════════════════
# Strategy 2 — the event bot (RIDE / FADE)
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Plan:
    """What the bot does in one symbol after one event."""

    mode: str             # "ride" or "fade"
    pre: float            # mid just before the event
    pct: float            # announced move
    overshoot: float
    t0: float
    ramp_s: float
    state: str            # ride: enter → hold → done;  fade: derisk → wait → enter → hold → restore → done
    target: int = 0       # extra shares this plan buys
    held: int = 0         # of those, currently held
    entry_px: float = 0.0
    core0: int = -1       # shares we held when the news broke
    core_sold: int = 0    # … sold before the drop
    core_back: int = 0    # … bought back
    extra_ok: bool = True


class EventTrader(RiskTrader):
    """The Sessions 3–6 event bot (week-2 ShockSwitchTrader logic), every order behind _check."""

    TAKER = 0.003          # updated by FEE_SCHEDULE
    RISK_FRACTION = 0.25   # one plan uses at most 25 % of net worth …
    MAX_SHARES = 200       # … and at most 200 shares
    ENTRY_SLIPPAGE = 0.5   # RIDE: pay at most pre × (1 + 0.5 × pct)
    RIDE_TAKE = 0.9        # RIDE: exit at 90 % of the overshoot peak
    RIDE_TIME_STOP = 3.0   # × ramp
    FADE_STOP = 0.015      # FADE: stop 1.5 % under the entry
    FADE_TIME_STOP = 6.0   # × ramp
    KILL_SWITCH = 0.03     # no new plans after a 3 % drawdown from the high
    REACT_S = 20.0         # course rule: some order within 20 s of every event
    MAX_SHOCK = 0.20       # a derived SHOCK move above 20 % means our price is stale

    def __init__(self) -> None:
        super().__init__()
        self.plans: dict[str, Plan] = {}
        self.ramp_ticks, self.overshoot = 15, 1.3
        self.peak_nw = 0.0

    def busy(self, symbol: str) -> bool:
        return symbol in self.plans

    # ── news → plans ────────────────────────────────────────────────────

    def on_event(self, event: str, message: str, data: dict) -> None:
        super().on_event(event, message, data)
        if event == "FEE_SCHEDULE" and data.get("taker") is not None:
            self.TAKER = float(data["taker"])
        elif event == "CALENDAR_EVENT":
            self.ramp_ticks = int(data.get("ramp_ticks") or self.ramp_ticks)
            self.overshoot = float(data.get("overshoot") or self.overshoot)
            self.news(float(data.get("pct") or 0.0), data.get("affected") or [])
        elif event == "SHOCK":                                       # carries targets, not pct
            for s, target in (data.get("prices") or {}).items():
                ref = self._refs.get(s) or self.mids.get(s)
                if ref and abs(float(target) / ref - 1) <= self.MAX_SHOCK:
                    self.news(float(target) / ref - 1.0, [s])

    def news(self, pct: float, symbols: list[str]) -> None:
        now, ov, cost = self.now(), self.overshoot, 2 * self.TAKER    # taker fee in AND out
        ride_edge = (self.RIDE_TAKE * ov - self.ENTRY_SLIPPAGE) * pct   # buy ≤ half-way, sell at 90 % of peak
        drop_edge = (ov - 0.5) * abs(pct)                               # sell ≥ half-way down
        rebound_edge = (ov - 1.0) * abs(pct)                            # trough → settle
        for s in symbols:
            self.owe.setdefault(s, now + self.REACT_S)
            pre = self.mids.get(s)
            if not pre or s in self.plans or (ride_edge if pct > 0 else drop_edge) <= cost:
                continue
            mode = "ride" if pct > 0 else "fade"
            self.plans[s] = Plan(mode, pre, pct, ov, now, self.ramp_ticks * 1.0,
                                 "enter" if mode == "ride" else "derisk",
                                 extra_ok=mode == "ride" or rebound_edge > cost)
            log.info("EVENT %s %+.1f%% → %s", s, pct * 100, mode.upper())

    # ── plans → one order ───────────────────────────────────────────────

    def decide(self, market, portfolio, now):
        nw = self._net_worth(portfolio)
        self.peak_nw = max(self.peak_nw, nw)
        killed = nw < self.peak_nw * (1 - self.KILL_SWITCH)
        orders = []
        for s, p in list(self.plans.items()):
            if self.is_halted(s):
                continue                                             # a halted plan is frozen
            sig, urgency = self._step(p, s, market, portfolio, nw, killed, now)
            if p.state == "done":
                del self.plans[s]
            if sig:
                orders.append((urgency, sig))
        # the most urgent plan only: if the limits stop it, nothing goes out this tick
        return self._check(max(orders, key=lambda o: o[0])[1], portfolio) if orders else None

    def _step(self, p: Plan, s: str, market, portfolio, nw: float, killed: bool, now: float):
        bid, ask = market.best_bid(s), market.best_ask(s)
        mid = self.mids.get(s)
        if not mid:
            return None, 0.0
        age, pos = now - p.t0, int(portfolio.positions.get(s, 0))
        sell_in_flight = (f := self._inflight.get(s)) and f[0] == "sell" and f[1]

        if p.mode == "ride":
            if p.state == "enter":
                p.target = p.target or self._size(s, ask or mid, nw, pos)
                limit = p.pre * (1 + self.ENTRY_SLIPPAGE * p.pct)
                if killed or p.held >= p.target or age > p.ramp_s * 0.5 or (ask and ask > limit):
                    p.state = "hold" if p.held else "done"
                    return None, 0.0
                qty = min(p.target - p.held, _depth(market, s, "asks", limit))
                return (self._sig(s, "buy", qty, limit), 3.0) if ask and qty > 0 else (None, 0.0)
            take = p.pre * (1 + self.RIDE_TAKE * p.overshoot * p.pct)
            stop = p.entry_px * (1 - abs(p.pct) / 2)
            if p.held <= 0:
                p.state = "done"
            elif bid and (mid >= take or mid <= stop or age > p.ramp_s * self.RIDE_TIME_STOP):
                return self._sig(s, "sell", min(p.held, pos), bid * 0.995), 5.0
            return None, 0.0

        # FADE
        if p.core0 < 0:
            p.core0 = max(0, pos)
        if p.state == "derisk":                    # sell the core before the ramp takes it down
            left = p.core0 - p.core_sold - (sell_in_flight or 0)
            floor_px = p.pre * (1 + 0.5 * p.pct)   # never below half the announced move
            qty = min(left, _depth(market, s, "bids", floor_px)) if bid else 0
            if qty > 0 and age < p.ramp_s * 0.5:
                return self._sig(s, "sell", qty, floor_px), 4.0
            if left <= 0 or age >= p.ramp_s * 0.5:
                p.state = "wait"
            return None, 0.0
        owed = p.core_sold - p.core_back
        if p.state == "wait":                      # wait for the overshoot trough
            if age >= p.ramp_s or mid <= p.pre * (1 + p.overshoot * p.pct) * 1.002:
                p.state = "enter"
                p.target = 0 if killed or not p.extra_ok else self._size(s, ask or mid, nw, pos)
            return None, 0.0
        if p.state == "enter":                     # buy the core back, and the extra
            limit = p.pre * (1 + p.pct)            # never above the announced settle level
            want = owed + p.target - p.held
            if want <= 0 or age > p.ramp_s * 2:
                p.state = "hold" if p.held else "restore"
                return None, 0.0
            qty = min(want, _depth(market, s, "asks", limit))
            if not ask or ask > limit or qty <= 0:
                return None, 0.0
            return self._sig(s, "buy", qty, limit), 2.0 + (p.pre - ask) / p.pre
        if p.state == "hold":                      # sell the extra on the rebound
            if p.held <= 0:
                p.state = "restore"
            elif bid and (mid >= p.pre or mid <= p.entry_px * (1 - self.FADE_STOP)
                          or age > p.ramp_s * self.FADE_TIME_STOP):
                return self._sig(s, "sell", min(p.held, pos), bid * 0.995), 5.0
            return None, 0.0
        if owed <= 0:                              # restore: put the core back, whatever the price
            p.state = "done"
            return None, 0.0
        qty = min(owed, _depth(market, s, "asks", ask * 1.003)) if ask else 0
        return (self._sig(s, "buy", qty, ask * 1.003), 1.0) if qty > 0 else (None, 0.0)

    def _size(self, s: str, px: float, nw: float, pos: int) -> int:
        """Shares to buy: the risk budget, capped by the seat, the team and MAX_SHARES."""
        others = self.team_board.get(s, 0) - self.my_board.get(s, 0)
        by_risk = int(self.RISK_FRACTION * nw / px) if px > 0 else 0
        return max(0, min(by_risk, self.MAX_SHARES, SEAT_CAP - max(pos, 0),
                          TEAM_LIMIT - TEAM_BUFFER - others - max(pos, 0)))

    @staticmethod
    def _sig(s: str, side: str, qty: int, px: float) -> Signal | None:
        return Signal(symbol=s, side=side, quantity=qty, price=round(px, 2)) if qty > 0 else None

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        """Each plan keeps its own share count, so the core is never sold twice."""
        if p := self.plans.get(symbol):
            if side == "buy":
                back = min(quantity, p.core_sold - p.core_back)      # restore the core first
                p.core_back += back
                if extra := quantity - back:
                    p.entry_px = (p.entry_px * p.held + price * extra) / (p.held + extra)
                    p.held += extra
            elif p.state in ("derisk", "wait"):
                p.core_sold += quantity
            else:
                p.held = max(0, p.held - quantity)
        super().on_fill(side, symbol, quantity, price)


# ═════════════════════════════════════════════════════════════════════════════
# Strategy 3 — the hidden lead-lag links (week 8)
# ═════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Link:
    """leader → follower: the follower's mark echoes beta × the leader's one-tick
    mark return, exactly `lag` ticks later, for ONE tick (then it is gone)."""

    leader: str
    follower: str
    sign: int             # +1 same direction, −1 opposite
    lag: int              # ticks
    beta: float           # |echo| / |leader move|, from the history
    k: float              # a "big move" is |r| > k × sigma
    sigma0: float         # the leader's one-tick mark-return sd in the history (warm-up)


# Found in the 1,000-session week-8 history (week8/scan_links.py): scheduled
# events ±60 ticks and halts removed; echo-tick direction hit rate at k sigma:
#   AMD  → GOOGL  +  lag 6  beta 0.37   99 % at 3 sigma   (38 signals / session)
#   NFLX → AMZN   −  lag 8  beta 0.31   89 % at 3 sigma   (24)
#   MSFT → TSLA   −  lag 4  beta 0.37   78 % at 4 sigma   (11; 72 % at 3 sigma)
LINKS = (
    Link("AMD", "GOOGL", +1, 6, 0.37, 3.0, 2.44e-4),
    Link("NFLX", "AMZN", -1, 8, 0.31, 3.0, 1.06e-4),
    Link("MSFT", "TSLA", -1, 4, 0.37, 4.0, 7.34e-5),
)


@dataclass
class LinkTrade:
    """One echo we act on: enter on the follower before the echo (and, for an
    "alpha" trade, exit inside it).

    Times are seconds (self.now()). The leader's mark changed at some instant in
    [t − SNAP_S, t] (t = when we saw it), so the echo, `lag` ticks later, lands in
    [t + lag − SNAP_S, t + lag] and stays one tick. Hence: entry before
    t + (lag − 1) ticks, exit at t + lag ticks + EXIT_DELAY_S (inside the echo)."""

    link: Link
    side: str             # entry side on the follower
    t: float              # when we saw the leader move
    tick: int             # the venue tick then (for the log and the scorer's eye)
    move: float           # the leader's one-tick log return
    mark0: float = 0.0    # the follower's mark when we saw the move
    mode: str = ""        # "alpha" (round trip that pays its fees) | "tag" (1 share, held)
    sent: int = 0         # entry orders sent
    held: int = 0         # alpha: shares the entry got us, not yet exited
    exit_sent_t: float = 0.0   # alpha: when the last exit order went out
    judged: bool = False  # echo direction checked (once, at the echo)

    @property
    def entry_by(self) -> float:
        return self.t + (self.link.lag - 1) * TICK_S

    @property
    def exit_at(self) -> float:
        return self.t + self.link.lag * TICK_S + LinkTrader.EXIT_DELAY_S


@dataclass
class _Lead:
    """One leader's mark, bucketed into venue ticks (1 s) from the snapshots."""

    bucket: int | None = None   # int(now / TICK_S) of the bucket being filled
    prev_close: float = 0.0     # the mark at the end of the previous bucket (0 = unknown)
    last: float = 0.0           # the latest mark in this bucket
    fired: bool = False         # a signal already came out of this bucket
    rets: collections.deque = None   # closed-bucket log returns (the sd sample)


class LinkTrader(RiskTrader):
    """Trade the three hidden links — only as far as the fees allow.

    SIGNAL. The venue ticks once a second, a snapshot comes every 0.5 s and
    carries the mark (ref_price) but no tick number, and the leaderboard (which
    does) only every 2 s. So the leader's one-tick return is measured on the
    snapshots: marks are bucketed into 1-s ticks by the clock, and on EVERY one
        r = ln(mark now / mark at the close of the previous tick)
    is compared with k × sigma (rolling sd of the closed ticks' r; the history's
    sd while warming up). The first crossing in a tick is a signal: the
    follower should move sign × sign(r) × beta × |r| at the echo.

    FEES DECIDE WHAT A SIGNAL IS WORTH. At the entry, on the primary book:
        edge  = beta × |r|                                    (the echo, in bp)
        cost  = taker(primary) + ½ spread(primary)            entry
              + min over venues [taker(v) + ½ spread(v)]       exit (routed)
      edge > cost + ALPHA_MARGIN_BPS → "alpha": LINK_SHARES, round trip — exit
                    inside the echo on the venue with the best price after its
                    taker fee (the NBBO + fee router).
      otherwise   → the echo does not pay for the trade (≈ 7 bp against ≥ 800 bp
                    at the house venue's 400 bp taker, and still ≈ 24 bp at a
                    7 bp venue). The course still grades the orders (≥ 10 on the
                    follower, in the predicted direction, within the lag), so
                    while fewer than LINK_MIN_ORDERS went out this session: a
                    "tag" — ONE share, the same direction, NO exit (an exit would
                    pay the fee twice; tags in both directions net out). After
                    that: no order (logged as no_edge).
    The entries go to the PRIMARY: the links are on each venue's own marks and
    it is the primary's leader we saw move.

    EXITS (alpha only). An exit leaves the primary only while both venues stay
    within DRIFT_MAX of their home position — unless no allowed venue has a
    book on that side (a one-sided house book): then any venue will do. A
    partly filled exit is re-sent only after FILL_SETTLE_S (the student venues
    deliver fills seconds late; re-sending at once doubled the exit). After
    EXIT_GIVEUP_S past the echo the trade is dropped and the shares kept, so a
    stuck exit never blocks the follower again.

    QUIET (no samples, no signals): QUIET_TICKS after any CALENDAR_EVENT
    (earnings and the econ print move everything; the history was cleaned the
    same way), while the leader or follower is halted, and while the primary is
    not trading continuously (auctions take no IOC).

    CORE: the followers are topped up to LINK_CORE shares (this seat never
    shorts; the hosted grant is 20 // 3 = 6 per seat) — only on venues whose
    taker fee is at most CORE_MAX_TAKER, so a sell has shares to sell and a
    routed exit has shares there. That level is each venue's "home".
    """

    LINK_SHARES = int(os.environ.get("LINK_SHARES", "5"))         # an alpha trade
    LINK_MIN_ORDERS = int(os.environ.get("LINK_MIN_ORDERS", "20"))  # tags per session (pass: 10)
    LINK_CORE = int(os.environ.get("LINK_CORE", "20"))            # follower shares on every venue
    ALPHA_MARGIN_BPS = 2.0     # an alpha trade must beat its cost by this much
    CORE_MAX_TAKER = 0.005     # no core top-up on a venue charging more than 50 bp
    WINDOW = 300           # ticks of leader returns in the rolling sd
    WARMUP = 60            # below this many, use the history's sd
    QUIET_TICKS = 60       # after a CALENDAR_EVENT
    DRIFT_MAX = 10         # shares a venue may drift from home via routed exits
    EXIT_DELAY_S = 0.1     # see LinkTrade
    EXIT_GIVEUP_S = 20.0   # after the echo: drop the trade, keep the shares
    FILL_SETTLE_S = 10.0   # wait this long for late fills before re-sending the rest
    LINK_ROUTE = os.environ.get("LINK_ROUTE", "primary")   # "nbbo": route the entries too

    def __init__(self) -> None:
        super().__init__()
        self.lead: dict[str, _Lead] = {l.leader: _Lead(rets=collections.deque(maxlen=self.WINDOW))
                                       for l in LINKS}
        self.by_leader = {l.leader: l for l in LINKS}
        self.trades: dict[str, LinkTrade] = {}    # follower → entry pending, or a live alpha trade
        self.watch: list[LinkTrade] = []          # tags sent, waiting for their echo (hit rate)
        self.quiet_until = 0.0
        self.home: dict[tuple[str, str], int] = {}          # (venue, symbol) → home position
        self._settle: dict[tuple[str, str], float] = {}     # (venue, symbol) → no top-up before
        self._tag_fill_until: dict[str, float] = {}         # symbol → a tag's fill may still come
        self.stats = collections.Counter()
        self._tick_seen = (0, 0.0)                          # (leaderboard tick, when)

    def busy(self, symbol: str) -> bool:
        return symbol in self.trades

    def on_event(self, event: str, message: str, data: dict) -> None:
        super().on_event(event, message, data)
        if event == "CALENDAR_EVENT":
            self.quiet_until = self.now() + self.QUIET_TICKS * TICK_S
            log.info("LINK quiet for %d ticks (%s)", self.QUIET_TICKS, message)
        elif event in ("SESSION_PREOPEN", "WEEK_CHANGED"):
            if self.stats:
                log.info("LINK session reset · %s", self._stats_line())
            self.stats.clear()                             # the tag budget is per session

    def on_venue_tick(self, tick: int) -> None:
        super().on_venue_tick(tick)
        self._tick_seen = (tick, self.now())

    def tick_now(self) -> int:
        """The venue tick now: the last leaderboard's tick + the seconds since."""
        tick, t = self._tick_seen
        return tick + int((self.now() - t) / TICK_S) if t else 0

    def sigma(self, link: Link) -> float:
        h = self.lead[link.leader].rets
        if len(h) < self.WARMUP:
            return link.sigma0
        m = sum(h) / len(h)
        return math.sqrt(sum((x - m) ** 2 for x in h) / (len(h) - 1))

    # ── signals, on every primary snapshot of a leader ──────────────────

    def on_ref(self, symbol: str, mark: float) -> None:
        link = self.by_leader.get(symbol)
        if link is None or not mark:
            return
        now, st = self.now(), self.lead[symbol]
        b = int(now / TICK_S)
        quiet = (now < self.quiet_until or self.is_halted(link.leader)
                 or self.is_halted(link.follower))
        if st.bucket is None or b != st.bucket:                    # a new tick
            if st.bucket is not None and b == st.bucket + 1:
                if st.prev_close and not quiet:
                    st.rets.append(math.log(st.last / st.prev_close))
                st.prev_close = st.last
            else:
                st.prev_close = 0.0                                # a gap: start again
            st.bucket, st.fired = b, False
        st.last = mark
        if quiet or st.fired or not st.prev_close:
            return
        if self.venues and not self.venues[0].tradable(link.follower):
            return                                                 # auction / not connected
        r = math.log(mark / st.prev_close)
        sd = self.sigma(link)
        if abs(r) <= link.k * sd:
            return
        st.fired = True
        self.stats["signals"] += 1
        side = "buy" if link.sign * r > 0 else "sell"
        tick = self.tick_now()
        if link.follower in self.trades:                 # an entry not out yet, or a live round trip
            self.stats["skipped_busy"] += 1
            log.info("LINK %s %+.3f%% (%.1f sd) — %s still busy, skipped",
                     link.leader, r * 100, abs(r) / sd, link.follower)
            return
        self.trades[link.follower] = LinkTrade(link, side, now, tick, r,
                                               mark0=self._refs.get(link.follower, 0.0))
        log.info("LINK %s %+.3f%% (%.1f sd) at tick %d → %s %s before tick %d",
                 link.leader, r * 100, abs(r) / sd, tick, side, link.follower, tick + link.lag)

    # ── trades → one order ──────────────────────────────────────────────

    def decide(self, market, portfolio, now):
        for v in self.venues:                             # each venue's home position
            for link in LINKS:
                key = (v.name, link.follower)
                if key not in self.home and v.connected and v._last_row is not None:
                    self.home[key] = max(v.portfolio.positions.get(link.follower, 0), self.LINK_CORE)
        for tr in [w for w in self.watch if now >= w.exit_at]:   # tags: the hit rate
            self._judge(tr, tr.link.follower)
            self.watch.remove(tr)
        # entries first: they have a deadline
        for s, tr in list(self.trades.items()):
            if tr.sent:
                continue
            if now >= tr.entry_by:                        # too late: the echo is (nearly) here
                self.stats["missed"] += 1
                log.warning("LINK %s missed: no entry before tick %d", s, tr.tick + tr.link.lag)
                del self.trades[s]
                continue
            sig = self._link_entry(tr, s, market, portfolio, now)
            if sig:
                tr.sent += 1
                self.stats["entries"] += 1
                log.info("LINK %s entry out %.2f s after the move (echo in %.1f s)",
                         s, now - tr.t, tr.exit_at - self.EXIT_DELAY_S - now)
                if tr.mode == "tag":                      # nothing more to do but watch
                    del self.trades[s]
                    self.watch.append(tr)
                    self._tag_fill_until[s] = now + self.FILL_SETTLE_S
                return sig
        # the core, when nothing is going on in that follower
        if sig := self._top_up(now):
            return sig
        # then the alpha exits, inside the echo
        for s, tr in list(self.trades.items()):
            if not tr.sent:
                continue
            if not tr.judged and now >= tr.exit_at:
                self._judge(tr, s)
            if now > tr.exit_at + self.EXIT_GIVEUP_S:     # never block the follower for good
                if tr.held > 0:
                    self.stats["exit_given_up"] += 1
                    log.warning("LINK %s exit given up after %.0f s — keeping %d shares",
                                s, self.EXIT_GIVEUP_S, tr.held)
                del self.trades[s]
                continue
            if tr.held <= 0:
                if now > tr.exit_at + TICK_S and s not in self._inflight and not tr.exit_sent_t:
                    del self.trades[s]                    # the entry IOC got nothing: done
                continue
            if now < tr.exit_at or s in self._inflight:
                continue
            if tr.exit_sent_t and now < tr.exit_sent_t + self.FILL_SETTLE_S:
                continue                                  # the last exit's fills may still come
            sig = self._link_exit(tr, s, market, portfolio, now)
            if sig:
                tr.exit_sent_t = now
                self.stats["exits"] += 1
                return sig
        return None

    # ── what a signal is worth ──────────────────────────────────────────

    def _leg_bps(self, v, s: str) -> float:
        """One taker leg on venue v: its fee + half its spread, in bp (inf: no two-sided book)."""
        bid, ask = v.market.best_bid(s), v.market.best_ask(s)
        if not (bid and ask) or ask <= 0:
            return math.inf
        fee = v.taker if v.taker is not None else FLASH_TAKER_DEFAULT
        return fee * 1e4 + (ask - bid) / ((ask + bid) / 2) * 1e4 / 2

    def edge_and_cost(self, tr: LinkTrade, s: str, market) -> tuple[float, float]:
        """(the echo we expect, a round trip's cost), both in bp."""
        edge = tr.link.beta * abs(tr.move) * 1e4
        if not self.venues:                               # backtests: one venue, the house fee
            bid, ask = market.best_bid(s), market.best_ask(s)
            if not (bid and ask):
                return edge, math.inf
            leg = self.flash_taker * 1e4 + (ask - bid) / ((ask + bid) / 2) * 1e4 / 2
            return edge, 2 * leg
        entry = self._leg_bps(self.venues[0], s)
        exit_ = min((self._leg_bps(v, s) for v in self.venues if v.tradable(s)), default=math.inf)
        return edge, entry + exit_

    def _link_entry(self, tr: LinkTrade, s: str, market, portfolio, now: float) -> Signal | None:
        if not tr.mode:
            edge, cost = self.edge_and_cost(tr, s, market)
            recent_tag = now < self._tag_fill_until.get(s, 0.0)   # its fill would look like ours
            if edge > cost + self.ALPHA_MARGIN_BPS and not recent_tag:
                tr.mode = "alpha"
            elif self.stats["tag"] < self.LINK_MIN_ORDERS:
                tr.mode = "tag"
            else:
                self.stats["no_edge"] += 1
                log.info("LINK %s no order: edge %.1f bp < cost %.1f bp, and %d tags already",
                         s, edge, cost, self.stats["tag"])
                del self.trades[s]
                return None
            log.info("LINK %s %s: edge %.1f bp vs cost %.1f bp%s", s, tr.mode.upper(), edge, cost,
                     f" → 1 share, held (tag {self.stats['tag'] + 1}/{self.LINK_MIN_ORDERS})"
                     if tr.mode == "tag" else f" → {self.LINK_SHARES} shares, round trip")
        qty = self.LINK_SHARES if tr.mode == "alpha" else 1
        primary = self._primary()
        if self.LINK_ROUTE == "nbbo" and self.venues:
            v, touch = self.best_venue(s, tr.side, qty)
            sig = self._order_on(v, s, tr.side, qty, touch) if v else None
            return self._count(tr, sig)
        if tr.side == "sell":
            qty = min(qty, portfolio.positions.get(s, 0))
            if qty <= 0:
                self.stats["no_inventory"] += 1
                log.info("LINK %s sell signal but no %s to sell (never short) — skipped", s, s)
                del self.trades[s]
                return None
        touch = market.best_ask(s) if tr.side == "buy" else market.best_bid(s)
        if not touch:
            return None
        if primary is not None:
            return self._count(tr, self._order_on(primary, s, tr.side, qty, touch))
        return self._count(tr, self._order(s, tr.side, qty, touch, portfolio))

    def _count(self, tr: LinkTrade, sig: Signal | None) -> Signal | None:
        if sig:
            self.stats[tr.mode] += 1
        return sig

    # ── the core and the exits ──────────────────────────────────────────

    def _top_up(self, now: float) -> Signal | None:
        """Buy a follower back up to its home on a cheap venue that is LINK_SHARES short of it."""
        for v in self.venues:
            if (v.taker if v.taker is not None else FLASH_TAKER_DEFAULT) > self.CORE_MAX_TAKER:
                continue                                  # the core is not worth a house-size fee
            for link in LINKS:
                s = link.follower
                home = self.home.get((v.name, s))
                if (home is None or s in self.trades or s in self._inflight or not v.tradable(s)
                        or now < self._settle.get((v.name, s), 0.0)):
                    continue
                need = home - v.portfolio.positions.get(s, 0)
                ask = v.market.best_ask(s)
                if need >= self.LINK_SHARES and ask:
                    if sig := self._order_on(v, s, "buy", need, ask):
                        self._settle[(v.name, s)] = now + self.FILL_SETTLE_S
                        log.info("LINK core: buy %d %s on %s (to %d)", sig.quantity, s, v.name, home)
                        self.stats["core"] += 1
                        return sig
        return None

    def _judge(self, tr: LinkTrade, s: str) -> None:
        """Did the follower's mark move our way by the echo? (the live hit rate)"""
        tr.judged = True
        mark = self._refs.get(s)
        if not (mark and tr.mark0):
            return
        r = math.log(mark / tr.mark0)
        right = (r > 0) == (tr.side == "buy")
        self.stats["echo_right" if right else "echo_wrong"] += 1
        n = self.stats["echo_right"] + self.stats["echo_wrong"]
        log.info("LINK %s echo %+.3f%% (expected %+.3f%%) → %s · hit %d/%d",
                 s, r * 100, tr.link.sign * tr.link.beta * tr.move * 100,
                 "right" if right else "WRONG", self.stats["echo_right"], n)

    def _link_exit(self, tr: LinkTrade, s: str, market, portfolio, now: float) -> Signal | None:
        side = "sell" if tr.side == "buy" else "buy"
        primary = self._primary()
        if primary is None:                               # backtests: one venue
            touch = market.best_bid(s) if side == "sell" else market.best_ask(s)
            return self._order(s, side, tr.held, touch, portfolio) if touch else None
        cands = [primary]
        if self._may_leave_primary(s, side, tr.held):
            cands += [v for v in self.venues[1:] if self._within_drift(v, s, side, tr.held)]
        v, touch = self.best_venue(s, side, tr.held, cands)
        if not v:                                         # e.g. the house book has no bids:
            v, touch = self.best_venue(s, side, tr.held)  # any venue that can take it
            if v:
                log.info("ROUTE %s %d %s → %s: no book on the allowed venues, drift limit waived",
                         side, tr.held, s, v.name)
        if not v:
            return None
        if v is not primary:
            log.info("ROUTE %s %d %s → %s (touch %.2f, taker %.1f bp) beats primary",
                     side, tr.held, s, v.name, touch, (v.taker or 0) * 1e4)
        return self._order_on(v, s, side, tr.held, touch)

    def _within_drift(self, v, s: str, side: str, qty: int) -> bool:
        home = self.home.get((v.name, s))
        if home is None:
            return False
        pos = v.portfolio.positions.get(s, 0) + (qty if side == "buy" else -qty)
        return abs(pos - home) <= self.DRIFT_MAX

    def _may_leave_primary(self, s: str, side: str, qty: int) -> bool:
        """Exiting elsewhere leaves the entry on the primary: only while that stays small."""
        primary = self._primary()
        home = self.home.get((primary.name, s))
        if home is None:
            return False
        return abs(primary.portfolio.positions.get(s, 0) - home) <= self.DRIFT_MAX - qty

    def _stats_line(self) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(self.stats.items()))

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        tr = self.trades.get(symbol)
        if tr and tr.mode == "alpha":                     # tags are not tracked after the entry
            if side == tr.side:
                tr.held += quantity
            else:
                tr.held -= quantity
                if tr.held <= 0:
                    del self.trades[symbol]
                    self.stats["round_trips"] += 1
                    log.info("LINK %s round trip done · %s", symbol, self._stats_line())
        super().on_fill(side, symbol, quantity, price)


def _history(market, s: str):
    """The recent mids of one symbol, oldest first, WITHOUT copying them.

    market.prices(s) builds a new list of up to 200 prices on every call: O(n).
    The live market keeps them in a deque (market._price_history), and reading
    h[-1] or h[-61] from a deque is a couple of steps no matter how long it is.
    Markets without that deque (the backtesters) fall back to prices().
    """
    h = getattr(market, "_price_history", {}).get(s)
    return h if h is not None else market.prices(s)


def _depth(market, s: str, side: str, limit: float) -> int:
    """Shares displayed on one side of the book no worse than limit (ORDER_MAX if unknown)."""
    book = getattr(market, "_books", {}).get(s)
    if not book:
        return ORDER_MAX
    ok = (lambda p: p <= limit) if side == "asks" else (lambda p: p >= limit)
    return int(sum(q for p, q in book.get(side, []) if ok(p)))


STRATEGIES = {"momentum": MomentumTrader, "event": EventTrader, "link": LinkTrader}
# "finale" (team/seat2/finale.py: desk tells + NEWS + flat futures) imports this module, so it
# is loaded on demand, not here
_STRATEGY = os.environ.get("STRATEGY", "momentum")
MyTrader = None if _STRATEGY == "finale" else STRATEGIES[_STRATEGY]

# The live plumbing, re-exported for the tests that import it from here
from team.seat2.live import WIRE, _Bot  # noqa: E402,F401

if __name__ == "__main__":
    if _STRATEGY == "finale":
        from team.seat2.finale import FinaleTrader
        FinaleTrader().run()
    else:
        MyTrader().run()
