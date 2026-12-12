"""
team/risk.py — the trader's risk layer, isolated from the strategy.

Four guards, all pure Python (no sockets), so tests drive them directly and the
bot (team/trader.py) only calls into them:

1. **Pre-trade limits** — `RiskManager.check_order()` runs on every order just
   before it goes on the wire. Every order is checked against the projected
   WHOLE-ACCOUNT position, gross and net notional: it may not take any of them
   past its limit, and if one is already past it, it may not make it worse. The
   order is clipped to the largest size that satisfies all three, so a genuinely
   risk-reducing order always passes and a "strategy-reducing" order that would
   still add account exposure is limited like any other. Plus a per-order
   notional cap and a price collar.
2. **Stop-loss** — `evaluate()` (once a second):
     * per position: a strategy position whose mark moved `position_stop_pct`
       against its average entry, or that lost `position_stop_usd`, is flattened
       and its symbol is closed to new entries for `stop_cooldown_s`;
     * per session: strategy P&L below −`session_soft_frac` × start net worth →
       exits only; below −`session_hard_frac` → the kill switch trips and flattens.
3. **Kill switch** — `KillSwitch`: one latch that blocks every order that adds
   risk and (optionally) flattens the strategy book. Tripped automatically by
   the session hard stop, a reject storm, an error storm or a disconnect
   outage, and by a human through a single-use command file
   (`python -m team.seat4.risk <seat> halt|flatten|off`). The bot consumes each
   command once; an `off` written before the current trip is stale and ignored.
   The latch, the pending flatten and the halts survive a restart.
   A flatten is not finished until every strategy position is flat: symbols
   that cannot trade yet (halted) stay scheduled, also after a reset.
4. **Halt guard** — `HaltGuard`: no orders on a halted symbol (or in a
   market-wide halt), none for `resume_grace_s` after the resume, and for
   `resume_window_s` after that new risk only into a valid book: finite,
   positive, two-sided, not crossed, spread ≤ `resume_max_spread`, and fresh.

"Strategy book" vs base holdings: the venue grants starting shares every week and
the team decided to keep them through the close (Nov 6). Stops and the flatten
act on the positions *this bot's fills created* (`StrategyBook`), never on the
grant, so a market-wide drop that marks the grant down does not trip anything.
Limits, on the other hand, count the whole position, exactly as the venue does.
"""

from __future__ import annotations

import collections
import json
import logging
import math
import os
import pathlib
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Mapping

log = logging.getLogger("risk")

STATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "state"   # team/state/, gitignored
COMMANDS = ("halt", "flatten", "off")


# ─────────────────────────────────────────────────────────────────────────────
# Thresholds (RISK.md argues each one)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RiskLimits:
    """Every threshold in one place. Fractions are of the session-start net worth."""

    # 1. pre-trade
    max_position: int = 150             # shares per symbol, this seat (SEAT_POSITION_CAP)
    venue_limit: int = 1000             # the scenario's position_limit (whole position)
    max_gross_frac: float = 1.4         # Σ|position| × mark ≤ 1.4 × net worth
    max_net_frac: float = 1.1           # |Σ position × mark| ≤ 1.1 × net worth
    max_order_notional: float = 60_000  # one order (fat finger)
    price_collar: float = 0.07          # limit price within 7% of the mark (LULD band is 8%)
    # 2. stop-loss
    position_stop_pct: float = 0.04     # mark 4% against the average entry …
    position_stop_usd: float = 2_000.0  # … or $2,000 lost on one position
    stop_cooldown_s: float = 300.0      # no new entry on a stopped symbol for 5 min
    session_soft_frac: float = 0.01     # −1% of start net worth: exits only
    session_hard_frac: float = 0.02     # −2%: kill switch + flatten
    # 3. kill-switch triggers
    reject_storm: int = 3               # rejects …
    reject_window_s: float = 30.0       # … within this window
    error_storm: int = 3                # strategy exceptions …
    error_window_s: float = 60.0        # … within this window
    max_outage_s: float = 60.0          # one disconnect longer than this
    disconnect_storm: int = 3           # or this many disconnects …
    disconnect_window_s: float = 600.0  # … within 10 minutes
    # 4. halts
    resume_grace_s: float = 5.0         # wait after a resume before any order
    resume_window_s: float = 60.0       # then, for this long, new risk needs a valid book:
    resume_max_spread: float = 0.015    #   spread ≤ 1.5% of the mid …
    max_book_age_s: float = 5.0         #   … and a snapshot no older than 5 s
    halt_fallback_s: float = 300.0      # halt learned from a reject: assume the venue's 300 s
    # 5. finale (week 10): unattended three-hour block
    flat_symbols: str = "ARENA10"       # futures we stay deliberately flat in (comma list; "" = none)
    auto_trip_cooldown_s: float = 0.0   # > 0: automatic trips (rejects/errors/disconnects) clear after this
    probe_notional: float = 0.0         # > 0: under the soft stop, orders this small still go out

    @classmethod
    def from_env(cls, **overrides: float) -> "RiskLimits":
        """Defaults, overridden by RISK_<FIELD> environment variables, then by kwargs."""
        vals = {}
        for f in cls.__dataclass_fields__.values():
            env = os.environ.get("RISK_" + f.name.upper())
            if env is not None:
                vals[f.name] = env if isinstance(f.default, str) else type(f.default)(float(env))
        vals.update(overrides)
        return cls(**vals)


@dataclass(frozen=True)
class Decision:
    """The answer to one order: send `qty` shares (0 = do not send) and why it changed."""

    qty: int
    reason: str | None = None

    @property
    def blocked(self) -> bool:
        """True when nothing may be sent."""
        return self.qty <= 0


# ─────────────────────────────────────────────────────────────────────────────
# Strategy book: what this bot's own fills hold, apart from the granted shares
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class StrategyBook:
    """Position, average entry and realized P&L built from our own fills only."""

    qty: dict[str, int] = field(default_factory=dict)
    avg: dict[str, float] = field(default_factory=dict)
    realized: float = 0.0
    fees: float = 0.0

    def apply_fill(self, side: str, symbol: str, quantity: int, price: float, fee: float = 0.0) -> None:
        """Book one fill: average in when adding, realize P&L when reducing or flipping."""
        d = quantity if side == "buy" else -quantity
        q0 = self.qty.get(symbol, 0)
        q1 = q0 + d
        self.fees += fee
        if q0 == 0 or (q0 > 0) == (d > 0):                       # opening or adding
            self.avg[symbol] = (self.avg.get(symbol, 0.0) * abs(q0) + price * abs(d)) / abs(q1)
        else:                                                    # reducing, maybe flipping
            closed = min(abs(d), abs(q0))
            self.realized += closed * (price - self.avg[symbol]) * (1 if q0 > 0 else -1)
            if q1 != 0 and (q1 > 0) != (q0 > 0):
                self.avg[symbol] = price                         # the flip opens at this price
        if q1 == 0:
            self.qty.pop(symbol, None)
            self.avg.pop(symbol, None)
        else:
            self.qty[symbol] = q1

    def unrealized(self, marks: Mapping[str, float]) -> float:
        """Open P&L at the given marks (symbols without a mark count as 0)."""
        return sum(q * (marks[s] - self.avg[s]) for s, q in self.qty.items() if marks.get(s))

    def pnl(self, marks: Mapping[str, float]) -> float:
        """Strategy P&L this session, after fees."""
        return self.realized + self.unrealized(marks) - self.fees


# ─────────────────────────────────────────────────────────────────────────────
# Kill switch
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class KillSwitch:
    """One latch. Once tripped it stays tripped until a human sends `off`."""

    tripped: bool = False
    flatten: bool = False
    reason: str = ""
    at: float = 0.0          # bot clock when it tripped
    at_wall: float = 0.0     # wall clock when it tripped: a command written before this is stale
    auto: bool = False       # an automatic trip that may clear after a cooldown (manual/loss never do)

    def trip(self, reason: str, now: float, flatten: bool = False, auto: bool = False) -> bool:
        """Trip (or escalate to flatten). Returns True if anything changed."""
        if self.tripped and (self.flatten or not flatten) and (auto or not self.auto):
            return False
        first = not self.tripped
        self.tripped, self.flatten = True, self.flatten or flatten
        self.auto = auto if first else (self.auto and auto)     # any latching trip makes it latch
        if first:
            self.reason, self.at, self.at_wall = reason, now, time.time()
        else:
            self.reason = f"{self.reason}; {reason}"
        log.error("KILL SWITCH %s: %s — %s", "TRIPPED" if first else "ESCALATED", reason,
                  "halting new orders and flattening the strategy book" if self.flatten
                  else "halting new orders (exits still allowed)")
        return True

    def reset(self, who: str = "operator") -> None:
        """Clear the latch (a human decision)."""
        if self.tripped:
            log.warning("KILL SWITCH RESET by %s (was: %s)", who, self.reason)
        self.tripped, self.flatten, self.reason, self.at, self.at_wall = False, False, "", 0.0, 0.0
        self.auto = False


# ─────────────────────────────────────────────────────────────────────────────
# Halt guard
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class HaltGuard:
    """Which symbols are closed, and when each one may trade again."""

    halted: dict[str, float] = field(default_factory=dict)   # symbol → expected resume (0 = unknown)
    market_halt: bool = False
    market_until: float = 0.0                                 # expected market resume (0 = unknown)
    resumed_at: dict[str, float] = field(default_factory=dict)
    market_resumed_at: float = 0.0

    def on_halt(self, symbol: str | None, now: float, duration: float | None = None) -> None:
        """A symbol (or, with symbol=None, the whole market) stopped trading."""
        if symbol is None:
            self.market_halt = True
            self.market_until = now + duration if duration else 0.0
            return
        self.halted[symbol] = now + duration if duration else 0.0

    def on_resume(self, symbol: str | None, now: float) -> None:
        """A symbol (or the whole market) is trading again: start its grace period."""
        if symbol is None:
            self.market_halt, self.market_until, self.market_resumed_at = False, 0.0, now
            for s in list(self.halted):
                self.halted.pop(s)
                self.resumed_at[s] = now
            return
        self.halted.pop(symbol, None)
        self.resumed_at[symbol] = now

    def expire(self, now: float) -> list[str]:
        """Halts whose resume time passed with no resume event (we were away)."""
        gone = [s for s, t in self.halted.items() if t and now > t]
        for s in gone:
            self.on_resume(s, now)
        if self.market_halt and self.market_until and now > self.market_until:
            self.on_resume(None, now)
            gone.append("*")
        return gone

    def last_resume(self, symbol: str) -> float:
        """When `symbol` last came back from a halt (0 = never)."""
        return max(self.resumed_at.get(symbol, 0.0), self.market_resumed_at)

    def status(self, symbol: str, now: float, grace: float) -> str | None:
        """None = may trade; else the reason it may not."""
        if self.market_halt:
            return "MARKET_HALT"
        if symbol in self.halted:
            return "HALTED"
        t = self.last_resume(symbol)
        if t and now - t < grace:
            return "RESUME_GRACE"
        return None


def book_problem(bid: float | None, ask: float | None, max_spread: float,
                 age: float | None, max_age: float) -> str | None:
    """None if the book is good enough to add risk into; else what is wrong with it."""
    if bid is None or ask is None:
        return "ONE_SIDED_BOOK"
    if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0 or ask <= 0:
        return "INVALID_BOOK"
    if bid > ask:
        return "CROSSED_BOOK"
    if (ask - bid) / ((ask + bid) / 2) > max_spread:
        return "WIDE_SPREAD"
    if age is not None and age > max_age:
        return "STALE_BOOK"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# The manager
# ─────────────────────────────────────────────────────────────────────────────

class RiskManager:
    """Owns the four guards. The bot calls it; it never sends anything itself.

    Wiring (team/trader.py):
        check_order()      every order, last thing before the wire
        on_fill()          every fill of ours
        on_reject() / on_answer() / on_error()       every venue answer / strategy exception
        on_connect() / on_disconnect()               the reconnect loop
        on_halt() / on_resume()                      halt events
        poll_control()     every loop pass: the human command file
        evaluate()         once a second: stops, kill triggers, halt expiry
        forced_exits()     the orders the stops / kill switch want (strategy signals() emits them)
    """

    def __init__(self, limits: RiskLimits | None = None, seat: str = "seat",
                 clock: Callable[[], float] = time.time, state_dir: pathlib.Path | None = None) -> None:
        self.limits = limits or RiskLimits()
        self.seat = seat
        self.now = clock
        self.state_dir = state_dir or STATE_DIR
        self.book = StrategyBook()
        self.kill = KillSwitch()
        self.halts = HaltGuard()
        self.start_nw: float | None = None
        self.soft_stopped = False
        self.stopped: dict[str, float] = {}          # symbol → closed to new entries until
        self.pending_exit: set[str] = set()          # symbols a stop / flatten still has to bring to flat
        self._rejects: collections.deque = collections.deque()
        self._errors: collections.deque = collections.deque()
        self._disconnects: collections.deque = collections.deque()
        self._down_since: float | None = None
        self.events: list[tuple[float, str]] = []    # (time, what happened) — evidence / status

    @property
    def flat_symbols(self) -> frozenset[str]:
        """Symbols (futures) the bot stays deliberately flat in."""
        return frozenset(s.strip() for s in self.limits.flat_symbols.split(",") if s.strip())

    # ── paths and persistence ───────────────────────────────────────────────

    @property
    def control_path(self) -> pathlib.Path:
        """Where a human drops a command for this seat."""
        return self.state_dir / f"{self.seat}.kill"

    @property
    def state_path(self) -> pathlib.Path:
        """Where the latch, the pending flatten, halts and the strategy book are kept."""
        return self.state_dir / f"{self.seat}.risk.json"

    def _note(self, what: str) -> None:
        self.events.append((self.now(), what))
        log.warning("RISK %s", what)

    def save(self) -> None:
        """Persist everything that must survive a restart."""
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({
                "saved": time.time(), "kill": asdict(self.kill), "start_nw": self.start_nw,
                "soft_stopped": self.soft_stopped, "stopped": self.stopped,
                "pending_exit": sorted(self.pending_exit), "halts": asdict(self.halts),
                "book": {"qty": self.book.qty, "avg": self.book.avg,
                         "realized": self.book.realized, "fees": self.book.fees},
            }))
        except OSError:
            log.exception("could not save risk state")

    def load(self) -> None:
        """Restore the latch, pending flatten, halts and strategy book after a restart."""
        try:
            d = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return
        if time.time() - float(d.get("saved", 0)) > 4 * 3600:
            return                                   # yesterday's block
        self.kill = KillSwitch(**d.get("kill", {}))
        self.start_nw = d.get("start_nw")
        self.soft_stopped = bool(d.get("soft_stopped"))
        self.stopped = {k: float(v) for k, v in (d.get("stopped") or {}).items()}
        self.pending_exit = set(d.get("pending_exit") or ())
        h = d.get("halts") or {}
        self.halts = HaltGuard(halted={k: float(v) for k, v in (h.get("halted") or {}).items()},
                               market_halt=bool(h.get("market_halt")),
                               market_until=float(h.get("market_until") or 0.0),
                               resumed_at={k: float(v) for k, v in (h.get("resumed_at") or {}).items()},
                               market_resumed_at=float(h.get("market_resumed_at") or 0.0))
        b = d.get("book") or {}
        self.book = StrategyBook(qty={k: int(v) for k, v in (b.get("qty") or {}).items()},
                                 avg={k: float(v) for k, v in (b.get("avg") or {}).items()},
                                 realized=float(b.get("realized", 0.0)), fees=float(b.get("fees", 0.0)))
        if self.kill.tripped:
            log.error("RISK restored a TRIPPED kill switch (%s) — send 'off' to reset", self.kill.reason)
        if self.halts.market_halt or self.halts.halted:
            log.warning("RISK restored halts: market=%s symbols=%s",
                        self.halts.market_halt, sorted(self.halts.halted))

    def start_session(self, net_worth: float, force: bool = False) -> None:
        """The session-loss baseline. A real SESSION_OPEN re-bases it (force=True)."""
        if force or not self.start_nw:
            self.start_nw = float(net_worth)
            if force:
                self.book = StrategyBook()
                self.soft_stopped = False
                self.stopped.clear()
                self.pending_exit.clear()
            log.info("RISK session baseline: net worth %.2f", self.start_nw)

    # ── 1. pre-trade ────────────────────────────────────────────────────────

    def check_order(self, symbol: str, side: str, qty: int, price: float,
                    positions: Mapping[str, int], marks: Mapping[str, float],
                    net_worth: float, bid: float | None = None, ask: float | None = None,
                    pending: Mapping[str, int] | None = None, book_age: float | None = None) -> Decision:
        """The last gate before the wire. Returns how many shares may go (0 = none).

        positions = the whole venue position (grant included); pending = signed
        shares of our orders still in flight; marks = venue mark per symbol;
        book_age = seconds since the last snapshot of `symbol` (None = unknown).
        """
        L, now = self.limits, self.now()
        if qty <= 0:
            return Decision(0, "ZERO_QTY")
        sgn = 1 if side == "buy" else -1
        pend = pending or {}
        held = {s: int(q) for s, q in positions.items()}
        for s, q in pend.items():
            held[s] = held.get(s, 0) + int(q)
        pos = held.get(symbol, 0)
        strat = self.book.qty.get(symbol, 0)
        # An exit: moves the strategy position, or the whole position, toward zero
        # without crossing it. Exits pass the kill switch / stops; they are still
        # subject to the account limits below.
        exit_order = ((strat != 0 and (strat > 0) != (sgn > 0) and qty <= abs(strat))
                      or (pos != 0 and (pos > 0) != (sgn > 0) and qty <= abs(pos)))

        if symbol in self.flat_symbols and not (pos != 0 and (pos > 0) != (sgn > 0) and qty <= abs(pos)):
            return Decision(0, "FUTURES_FLAT")        # deliberately flat: only an order back toward 0
        h = self.halts.status(symbol, now, L.resume_grace_s)
        if h:
            return Decision(0, h)
        if not exit_order:
            if self.kill.tripped:
                return Decision(0, "KILL_SWITCH")
            if self.soft_stopped and not (L.probe_notional and qty * price <= L.probe_notional):
                return Decision(0, "SESSION_SOFT_STOP")
            if self.stopped.get(symbol, 0.0) > now:
                return Decision(0, "STOPPED_SYMBOL")
            t = self.halts.last_resume(symbol)
            if t and now - t < L.resume_grace_s + L.resume_window_s:
                problem = book_problem(bid, ask, L.resume_max_spread, book_age, L.max_book_age_s)
                if problem:
                    return Decision(0, "RESUME_" + problem)
        mark = marks.get(symbol) or price
        if not (price > 0 and math.isfinite(price)) or abs(price / mark - 1) > L.price_collar:
            return Decision(0, "PRICE_COLLAR")

        reason = None
        if qty * price > L.max_order_notional:
            qty, reason = int(L.max_order_notional // price), "ORDER_NOTIONAL"
        # Whole-account limits, on the projected book with this order in it.
        q_ok, why = self._max_qty_within_limits(symbol, sgn, qty, held, marks, mark, net_worth)
        if q_ok < qty:
            qty, reason = q_ok, why
        return Decision(max(0, int(qty)), reason)

    def _max_qty_within_limits(self, symbol: str, sgn: int, qty: int, held: Mapping[str, int],
                               marks: Mapping[str, float], mark: float,
                               net_worth: float) -> tuple[int, str | None]:
        """Largest q ≤ qty such that, after trading q, each of position, gross and net
        is within its limit or no worse than it is now.

        Each measure is convex in q and equal to today's value at q = 0, so the set
        of acceptable q is an interval [0, q_max]: binary search finds q_max.
        """
        L = self.limits
        cap = min(L.max_position, L.venue_limit)
        nw = max(net_worth, 1.0)
        g_lim, n_lim = L.max_gross_frac * nw, L.max_net_frac * nw
        pos = held.get(symbol, 0)
        gross0 = sum(abs(q) * (marks.get(s) or 0.0) for s, q in held.items())
        net0 = sum(q * (marks.get(s) or 0.0) for s, q in held.items())
        m_pos = marks.get(symbol) or mark
        gross_ex = gross0 - abs(pos) * m_pos

        def failing(q: int) -> str | None:
            p = pos + sgn * q
            flipped = pos == 0 or (p != 0 and (p > 0) != (pos > 0))
            if abs(p) > (cap if flipped else max(cap, abs(pos))):    # a new side starts at the cap
                return "POSITION_LIMIT"
            if gross_ex + abs(p) * m_pos > max(g_lim, gross0) + 1e-6:
                return "GROSS_NOTIONAL"
            if abs(net0 + sgn * q * m_pos) > max(n_lim, abs(net0)) + 1e-6:
                return "NET_NOTIONAL"
            return None

        why = failing(qty)
        if why is None:
            return qty, None
        lo, hi = 0, qty                                          # failing(lo) is None, failing(hi) is not
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if failing(mid) is None:
                lo = mid
            else:
                hi, why = mid, failing(mid)
        return lo, why

    # ── fills, answers, connection ─────────────────────────────────────────

    def on_fill(self, side: str, symbol: str, quantity: int, price: float, fee: float = 0.0) -> None:
        """Book one of our fills in the strategy book; finish a stop or flatten when flat."""
        self.book.apply_fill(side, symbol, quantity, price, fee)
        if symbol in self.pending_exit and not self.book.qty.get(symbol):
            self.pending_exit.discard(symbol)
            self._note(f"EXIT DONE {symbol}: strategy position flat")
            if not self.pending_exit and self.kill.flatten:
                self._note("FLATTEN COMPLETE: strategy book flat")

    def on_answer(self) -> None:
        """An order was acknowledged (kept for symmetry with on_reject)."""

    def on_reject(self, code: str, symbol: str | None = None) -> None:
        """A reject: learn halts from it, and trip on a reject storm."""
        now = self.now()
        if code == "SYMBOL_HALTED" and symbol and symbol not in self.halts.halted:
            # we missed the TRADING_HALT (e.g. reconnecting): learn it here so the next
            # order on it is held, not rejected again
            self.halts.on_halt(symbol, now, self.limits.halt_fallback_s)
            self._note(f"HALT learned from a reject on {symbol}")
        self._rejects.append(now)
        while self._rejects and now - self._rejects[0] > self.limits.reject_window_s:
            self._rejects.popleft()
        if len(self._rejects) >= self.limits.reject_storm:
            if self.kill.trip(f"reject storm: {len(self._rejects)} rejects in "
                              f"{self.limits.reject_window_s:.0f}s (last {code})", now, auto=True):
                self._note(f"KILL reject storm ({code})")

    def on_error(self, what: str = "strategy exception") -> None:
        """A strategy exception: trip on an error storm."""
        now = self.now()
        self._errors.append(now)
        while self._errors and now - self._errors[0] > self.limits.error_window_s:
            self._errors.popleft()
        if len(self._errors) >= self.limits.error_storm:
            if self.kill.trip(f"error storm: {len(self._errors)} × {what} in "
                              f"{self.limits.error_window_s:.0f}s", now, auto=True):
                self._note("KILL error storm")

    def on_disconnect(self) -> None:
        """A live connection dropped. Failed reconnect attempts while down do not count."""
        now = self.now()
        if self._down_since is not None:
            return
        self._down_since = now
        self._disconnects.append(now)
        while self._disconnects and now - self._disconnects[0] > self.limits.disconnect_window_s:
            self._disconnects.popleft()
        if len(self._disconnects) >= self.limits.disconnect_storm:
            if self.kill.trip(f"{len(self._disconnects)} disconnects in "
                              f"{self.limits.disconnect_window_s / 60:.0f} min", now, auto=True):
                self._note("KILL disconnect storm")

    def on_connect(self) -> None:
        """Connected again: a long outage trips the switch (our view of the market is stale)."""
        now = self.now()
        if self._down_since is not None:
            down = now - self._down_since
            self._down_since = None
            if down > self.limits.max_outage_s:
                if self.kill.trip(f"outage of {down:.0f}s > {self.limits.max_outage_s:.0f}s", now, auto=True):
                    self._note(f"KILL outage {down:.0f}s")

    def on_halt(self, symbol: str | None, duration: float | None = None) -> None:
        """TRADING_HALT (symbol) or MARKET_HALT (None), with the venue's duration if known."""
        self.halts.on_halt(symbol, self.now(), duration)

    def on_resume(self, symbol: str | None) -> None:
        """TRADING_RESUMED (symbol) or MARKET_RESUMED (None)."""
        self.halts.on_resume(symbol, self.now())

    # ── 2 + 3. once a second ───────────────────────────────────────────────

    def evaluate(self, marks: Mapping[str, float], net_worth: float | None = None) -> list[str]:
        """Run the stops, the automatic kill triggers and halt expiry. Returns what fired."""
        now, L, fired = self.now(), self.limits, []
        self.poll_control()
        if (self.kill.tripped and self.kill.auto and L.auto_trip_cooldown_s > 0
                and now - self.kill.at >= L.auto_trip_cooldown_s):
            was = self.kill.reason
            self.kill.reset(f"auto cooldown ({L.auto_trip_cooldown_s:.0f}s)")
            self._note(f"KILL auto-cleared after {L.auto_trip_cooldown_s:.0f}s (was: {was})")
            fired.append("kill switch auto-cleared")
        for s in self.halts.expire(now):
            fired.append(f"halt on {s} expired (no resume event seen)")
        if self.start_nw is None and net_worth:
            self.start_session(net_worth)
        # per-position stop
        for sym, q in list(self.book.qty.items()):
            m, a = marks.get(sym), self.book.avg.get(sym)
            if not m or not a or sym in self.pending_exit:
                continue
            move = (m / a - 1) * (1 if q > 0 else -1)
            loss = q * (m - a)
            if move <= -L.position_stop_pct or loss <= -L.position_stop_usd:
                self.pending_exit.add(sym)
                self.stopped[sym] = now + L.stop_cooldown_s
                msg = (f"POSITION STOP {sym}: {q:+d} @ avg {a:.2f}, mark {m:.2f} "
                       f"({move:+.2%}, {loss:+,.0f}) → flatten, no entry for {L.stop_cooldown_s:.0f}s")
                self._note(msg)
                fired.append(msg)
        # session stop
        if self.start_nw:
            pnl = self.book.pnl(marks)
            if pnl <= -L.session_hard_frac * self.start_nw:
                if self._trip(f"session loss {pnl:+,.0f} ≤ −{L.session_hard_frac:.0%} of "
                              f"{self.start_nw:,.0f}", flatten=True):
                    fired.append(f"SESSION HARD STOP {pnl:+,.0f}")
                    self._note(f"KILL session hard stop {pnl:+,.0f}")
            elif pnl <= -L.session_soft_frac * self.start_nw and not self.soft_stopped:
                self.soft_stopped = True
                msg = (f"SESSION SOFT STOP {pnl:+,.0f} ≤ −{L.session_soft_frac:.0%} of "
                       f"{self.start_nw:,.0f} → exits only")
                self._note(msg)
                fired.append(msg)
        return fired

    def _trip(self, reason: str, flatten: bool = False) -> bool:
        """Trip the kill switch; a flatten schedules every strategy position for exit."""
        changed = self.kill.trip(reason, self.now(), flatten=flatten)
        if flatten:
            self.pending_exit |= set(self.book.qty)
        return changed

    def poll_control(self) -> str | None:
        """Apply a pending human command, once. Returns the command applied (or None).

        The file holds `<command> [<unix time written>]`. The bot renames it away
        as soon as it is read, so each command acts exactly once and nothing stale
        is left for a later trip or a restart. An `off` written before the current
        trip (it predates the reason the switch tripped) is ignored.
        """
        path = self.control_path
        try:
            text = path.read_text().split()
        except OSError:
            return None
        try:
            written = float(text[1]) if len(text) > 1 else path.stat().st_mtime
        except (ValueError, OSError):
            written = time.time()
        try:
            path.replace(path.with_suffix(".kill.applied"))     # consume: single use
        except OSError:
            log.exception("could not consume %s", path)
        cmd = text[0].lower() if text else ""
        if cmd == "halt":
            if self.kill.trip("manual (command file)", self.now()):
                self._note("KILL manual halt")
        elif cmd == "flatten":
            if self._trip("manual flatten (command file)", flatten=True):
                self._note("KILL manual flatten")
        elif cmd == "off":
            if self.kill.tripped and written < self.kill.at_wall:
                self._note(f"stale 'off' ignored (written before the trip: {self.kill.reason})")
                return None
            was = self.kill.tripped
            self.kill.reset("operator (command file)")
            self.soft_stopped = False
            if was:
                self._note("KILL reset by operator")
            if self.pending_exit:
                self._note(f"flatten still pending for {sorted(self.pending_exit)} — exits continue until flat")
        else:
            self._note(f"unknown command {cmd!r} ignored")
            return None
        return cmd

    # ── what the guards want done ──────────────────────────────────────────

    def forced_exits(self) -> dict[str, int]:
        """symbol → signed shares to trade to bring the strategy position back to flat.

        Symbols stay in `pending_exit` until they are flat, so an exit that a halt
        blocks today goes out after the resume, even if the switch was reset meanwhile.
        """
        if self.kill.flatten:
            self.pending_exit |= set(self.book.qty)
        for s in [s for s in self.pending_exit if not self.book.qty.get(s)]:
            self.pending_exit.discard(s)
        return {s: -self.book.qty[s] for s in sorted(self.pending_exit)}

    @property
    def flatten_complete(self) -> bool:
        """A flatten was requested and nothing is left to exit."""
        return self.kill.flatten and not self.forced_exits()

    def allows_new_risk(self) -> bool:
        """False while the kill switch or the session soft stop is on."""
        return not (self.kill.tripped or self.soft_stopped)

    def status_line(self, marks: Mapping[str, float]) -> str:
        """One line for the bot's periodic status log."""
        pnl = self.book.pnl(marks)
        state = ("KILLED" + ("+FLATTEN" if self.kill.flatten else "") + f" ({self.kill.reason})"
                 if self.kill.tripped else "SOFT-STOP (exits only)" if self.soft_stopped else "armed")
        return (f"risk {state} · strategy P&L {pnl:+,.0f} (start nw {self.start_nw or 0:,.0f}) · "
                f"strategy book {self.book.qty or '{}'} · pending exits {sorted(self.pending_exit) or '-'} · "
                f"halted {sorted(self.halts.halted) or '-'}{' · MARKET HALT' if self.halts.market_halt else ''}")


# ─────────────────────────────────────────────────────────────────────────────
# Human kill switch from another terminal
# ─────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    """python -m team.seat4.risk <seat> halt|flatten|off   (or: status)"""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[1] not in COMMANDS + ("status",):
        print(main.__doc__)
        return 2
    seat, cmd = argv
    path = STATE_DIR / f"{seat}.kill"
    if cmd == "status":
        state = STATE_DIR / f"{seat}.risk.json"
        pending = path.read_text().strip() if path.exists() else "none"
        kill = json.loads(state.read_text()).get("kill") if state.exists() else None
        print(f"pending command: {pending} · kill switch: {kill}")
        return 0
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{cmd} {time.time():.3f}\n")
    print(f"{seat}: queued '{cmd}' in {path} — the bot applies it once, within a loop pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
