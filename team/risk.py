"""
team/risk.py — the trader's risk layer, isolated from the strategy.

Four guards, all pure Python (no sockets), so tests drive them directly and the
bot (team/trader.py) only calls into them:

1. **Pre-trade limits** — `RiskManager.check_order()` runs on every order just
   before it goes on the wire. Per-symbol position, gross and net notional,
   order notional and a price collar. An order that would breach a limit is
   clipped to what fits, or not sent at all. Orders that *reduce* exposure are
   never blocked by a position or notional limit, so a stop or a flatten can
   always get out (the per-order fat-finger cap still chunks them).
2. **Stop-loss** — `evaluate()` (once a second):
     * per position: a strategy position whose mark moved `position_stop_pct`
       against its average entry, or that lost `position_stop_usd`, is flattened
       and its symbol is closed to new entries for `stop_cooldown_s`;
     * per session: strategy P&L below −`session_soft_frac` × start net worth →
       exits only; below −`session_hard_frac` → the kill switch trips and flattens.
3. **Kill switch** — `KillSwitch`: one latch that blocks every order that adds
   risk and (optionally) flattens the strategy book. Tripped automatically by
   the session hard stop, a reject storm, an error storm or a disconnect
   outage, and by a human at any time through the control file
   `team/state/<seat>.kill` (`halt` | `flatten` | `off`) or
   `python -m team.risk <seat> halt|flatten|off`. It survives a restart.
4. **Halt guard** — `HaltGuard`: no orders on a halted symbol (or in a
   market-wide halt), none for `resume_grace_s` after the resume, and new
   risk only once the book is two-sided with a sane spread again.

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
from typing import Callable, Iterable, Mapping

log = logging.getLogger("risk")

STATE_DIR = pathlib.Path(__file__).resolve().parent / "state"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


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
    resume_grace_s: float = 5.0         # wait after TRADING_RESUMED before any order
    resume_max_spread: float = 0.015    # and new risk only once the spread is ≤ 1.5%
    halt_fallback_s: float = 300.0      # halt learned from a reject: assume the venue's 300 s

    @classmethod
    def from_env(cls, **overrides: float) -> "RiskLimits":
        """Defaults, overridden by RISK_<FIELD> environment variables, then by kwargs."""
        vals = {}
        for f in cls.__dataclass_fields__.values():
            env = os.environ.get("RISK_" + f.name.upper())
            if env is not None:
                vals[f.name] = type(f.default)(float(env))
        vals.update(overrides)
        return cls(**vals)


@dataclass(frozen=True)
class Decision:
    """The answer to one order: send `qty` shares (0 = do not send) and why it changed."""

    qty: int
    reason: str | None = None

    @property
    def blocked(self) -> bool:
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
        return sum(q * (marks[s] - self.avg[s]) for s, q in self.qty.items() if marks.get(s))

    def pnl(self, marks: Mapping[str, float]) -> float:
        """Strategy P&L this session, after fees."""
        return self.realized + self.unrealized(marks) - self.fees


# ─────────────────────────────────────────────────────────────────────────────
# Kill switch
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class KillSwitch:
    """One latch. Once tripped it stays tripped until a human writes `off`."""

    tripped: bool = False
    flatten: bool = False
    reason: str = ""
    at: float = 0.0

    def trip(self, reason: str, now: float, flatten: bool = False) -> bool:
        """Trip (or escalate to flatten). Returns True if anything changed."""
        if self.tripped and (self.flatten or not flatten):
            return False
        first = not self.tripped
        self.tripped, self.flatten = True, self.flatten or flatten
        if first:
            self.reason, self.at = reason, now
        else:
            self.reason = f"{self.reason}; {reason}"
        log.error("KILL SWITCH %s: %s — %s", "TRIPPED" if first else "ESCALATED", reason,
                  "halting new orders and flattening the strategy book" if self.flatten
                  else "halting new orders (exits still allowed)")
        return True

    def reset(self, who: str = "operator") -> None:
        if self.tripped:
            log.warning("KILL SWITCH RESET by %s (was: %s)", who, self.reason)
        self.tripped, self.flatten, self.reason, self.at = False, False, "", 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Halt guard
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class HaltGuard:
    """Which symbols are closed, and when each one may trade again."""

    halted: dict[str, float] = field(default_factory=dict)   # symbol → expected resume (epoch, 0 = unknown)
    market_halt: bool = False
    resumed_at: dict[str, float] = field(default_factory=dict)
    market_resumed_at: float = 0.0

    def on_halt(self, symbol: str | None, now: float, duration: float | None = None) -> None:
        if symbol is None:
            self.market_halt = True
            return
        self.halted[symbol] = now + duration if duration else 0.0

    def on_resume(self, symbol: str | None, now: float) -> None:
        if symbol is None:
            self.market_halt, self.market_resumed_at = False, now
            for s in list(self.halted):
                self.halted.pop(s)
                self.resumed_at[s] = now
            return
        self.halted.pop(symbol, None)
        self.resumed_at[symbol] = now

    def expire(self, now: float) -> list[str]:
        """Halts whose resume time passed with no TRADING_RESUMED (we were away)."""
        gone = [s for s, t in self.halted.items() if t and now > t]
        for s in gone:
            self.on_resume(s, now)
        return gone

    def status(self, symbol: str, now: float, grace: float) -> str | None:
        """None = may trade; else the reason it may not."""
        if self.market_halt:
            return "MARKET_HALT"
        if symbol in self.halted:
            return "HALTED"
        t = max(self.resumed_at.get(symbol, 0.0), self.market_resumed_at)
        if t and now - t < grace:
            return "RESUME_GRACE"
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
        evaluate()         once a second: stops, kill triggers, control file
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
        self._exit_all: set[str] = set()             # symbols the stops want back to flat
        self._rejects: collections.deque = collections.deque()
        self._errors: collections.deque = collections.deque()
        self._disconnects: collections.deque = collections.deque()
        self._down_since: float | None = None
        self._answers: collections.deque = collections.deque(maxlen=20)
        self._control_seen: str = ""
        self.events: list[tuple[float, str]] = []    # (time, what happened) — evidence / status

    # ── paths and persistence (the kill switch must survive a restart) ──────

    @property
    def control_path(self) -> pathlib.Path:
        return self.state_dir / f"{self.seat}.kill"

    @property
    def state_path(self) -> pathlib.Path:
        return self.state_dir / f"{self.seat}.risk.json"

    def _note(self, what: str) -> None:
        self.events.append((self.now(), what))
        log.warning("RISK %s", what)

    def save(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({
                "saved": time.time(), "kill": asdict(self.kill), "start_nw": self.start_nw,
                "soft_stopped": self.soft_stopped, "stopped": self.stopped,
                "book": {"qty": self.book.qty, "avg": self.book.avg,
                         "realized": self.book.realized, "fees": self.book.fees},
            }))
        except OSError:
            log.exception("could not save risk state")

    def load(self) -> None:
        """Restore the latch, baseline and strategy book after a restart (live bot only)."""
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
        b = d.get("book") or {}
        self.book = StrategyBook(qty={k: int(v) for k, v in (b.get("qty") or {}).items()},
                                 avg={k: float(v) for k, v in (b.get("avg") or {}).items()},
                                 realized=float(b.get("realized", 0.0)), fees=float(b.get("fees", 0.0)))
        if self.kill.tripped:
            log.error("RISK restored a TRIPPED kill switch (%s) — write 'off' to %s to reset",
                      self.kill.reason, self.control_path)

    def start_session(self, net_worth: float, force: bool = False) -> None:
        """The session-loss baseline. A real SESSION_OPEN re-bases it (force=True)."""
        if force or not self.start_nw:
            self.start_nw = float(net_worth)
            if force:
                self.book = StrategyBook()
                self.soft_stopped = False
                self.stopped.clear()
            log.info("RISK session baseline: net worth %.2f", self.start_nw)

    # ── 1. pre-trade ────────────────────────────────────────────────────────

    def check_order(self, symbol: str, side: str, qty: int, price: float,
                    positions: Mapping[str, int], marks: Mapping[str, float],
                    net_worth: float, bid: float | None = None, ask: float | None = None,
                    pending: Mapping[str, int] | None = None) -> Decision:
        """The last gate before the wire. Returns how many shares may go (0 = none).

        positions = the whole venue position (grant included); pending = signed
        shares of our orders still in flight; marks = venue mark per symbol.
        """
        L, now = self.limits, self.now()
        if qty <= 0:
            return Decision(0, "ZERO_QTY")
        sgn = 1 if side == "buy" else -1
        pend = pending or {}
        pos = int(positions.get(symbol, 0)) + int(pend.get(symbol, 0))
        strat = self.book.qty.get(symbol, 0)
        # Risk-reducing = moves the strategy position, or the whole position, toward
        # zero without crossing it. Such an order is never blocked by a limit.
        reducing = ((strat != 0 and (strat > 0) != (sgn > 0) and qty <= abs(strat))
                    or (pos != 0 and (pos > 0) != (sgn > 0) and qty <= abs(pos)))

        h = self.halts.status(symbol, now, L.resume_grace_s)
        if h:
            return Decision(0, h)
        if not reducing:
            if self.kill.tripped:
                return Decision(0, "KILL_SWITCH")
            if self.soft_stopped:
                return Decision(0, "SESSION_SOFT_STOP")
            if self.stopped.get(symbol, 0.0) > now:
                return Decision(0, "STOPPED_SYMBOL")
            t = max(self.halts.resumed_at.get(symbol, 0.0), self.halts.market_resumed_at)
            if t and now - t < 60.0 and bid and ask and (ask - bid) / ((ask + bid) / 2) > L.resume_max_spread:
                return Decision(0, "RESUME_WIDE_SPREAD")
        mark = marks.get(symbol) or price
        if price <= 0 or abs(price / mark - 1) > L.price_collar:
            return Decision(0, "PRICE_COLLAR")

        reason = None
        # per-symbol position: never beyond the seat cap or the venue limit
        cap = min(L.max_position, L.venue_limit)
        room = cap - pos if sgn > 0 else cap + pos
        if not reducing and qty > max(0, room):
            qty, reason = max(0, room), "POSITION_LIMIT"
        # one order's notional
        if qty * price > L.max_order_notional:
            qty, reason = int(L.max_order_notional // price), "ORDER_NOTIONAL"
        # gross / net notional of the whole book, this order included
        nw = max(net_worth, 1.0)
        held = dict(positions)
        for s, q in pend.items():
            held[s] = held.get(s, 0) + q
        gross = sum(abs(q) * (marks.get(s) or 0.0) for s, q in held.items())
        net = sum(q * (marks.get(s) or 0.0) for s, q in held.items())
        if not reducing and qty > 0:
            # gross: the part of the order that first reduces |pos| is free
            g_lim = L.max_gross_frac * nw
            new_pos = pos + sgn * qty
            if abs(new_pos) > abs(pos):
                free = abs(pos) if pos and (pos > 0) != (sgn > 0) else 0
                q_g = free + max(0, math.floor((g_lim - gross) / mark))
                if qty > q_g:
                    qty, reason = q_g, "GROSS_NOTIONAL"
            # net: only an order that pushes |net| further out is limited
            n_lim = L.max_net_frac * nw
            new_net = net + sgn * qty * mark
            if abs(new_net) > n_lim and abs(new_net) > abs(net):
                q_n = max(0, math.floor((n_lim - sgn * net) / mark))
                if qty > q_n:
                    qty, reason = q_n, "NET_NOTIONAL"
        return Decision(max(0, int(qty)), reason)

    # ── fills, answers, connection ─────────────────────────────────────────

    def on_fill(self, side: str, symbol: str, quantity: int, price: float, fee: float = 0.0) -> None:
        self.book.apply_fill(side, symbol, quantity, price, fee)
        if symbol in self._exit_all and not self.book.qty.get(symbol):
            self._exit_all.discard(symbol)
            self._note(f"STOP DONE {symbol}: strategy position flat")

    def on_answer(self) -> None:
        self._answers.append(True)

    def on_reject(self, code: str, symbol: str | None = None) -> None:
        now = self.now()
        self._answers.append(False)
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
                              f"{self.limits.reject_window_s:.0f}s (last {code})", now):
                self._note(f"KILL reject storm ({code})")

    def on_error(self, what: str = "strategy exception") -> None:
        now = self.now()
        self._errors.append(now)
        while self._errors and now - self._errors[0] > self.limits.error_window_s:
            self._errors.popleft()
        if len(self._errors) >= self.limits.error_storm:
            if self.kill.trip(f"error storm: {len(self._errors)} × {what} in "
                              f"{self.limits.error_window_s:.0f}s", now):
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
                              f"{self.limits.disconnect_window_s / 60:.0f} min", now):
                self._note("KILL disconnect storm")

    def on_connect(self) -> None:
        now = self.now()
        if self._down_since is not None:
            down = now - self._down_since
            self._down_since = None
            if down > self.limits.max_outage_s:
                # Back after a long gap: our picture of the market is stale and rides
                # may have run without us. No new risk until a human looks.
                if self.kill.trip(f"outage of {down:.0f}s > {self.limits.max_outage_s:.0f}s", now):
                    self._note(f"KILL outage {down:.0f}s")

    def on_halt(self, symbol: str | None, duration: float | None = None) -> None:
        self.halts.on_halt(symbol, self.now(), duration)

    def on_resume(self, symbol: str | None) -> None:
        self.halts.on_resume(symbol, self.now())

    # ── 2 + 3. once a second ───────────────────────────────────────────────

    def evaluate(self, marks: Mapping[str, float], net_worth: float | None = None) -> list[str]:
        """Run the stops and the automatic kill triggers. Returns what fired (for the log)."""
        now, L, fired = self.now(), self.limits, []
        self.poll_control()
        for s in self.halts.expire(now):
            fired.append(f"halt on {s} expired (no TRADING_RESUMED seen)")
        if self.start_nw is None and net_worth:
            self.start_session(net_worth)
        # per-position stop
        for sym, q in list(self.book.qty.items()):
            m, a = marks.get(sym), self.book.avg.get(sym)
            if not m or not a or sym in self._exit_all:
                continue
            move = (m / a - 1) * (1 if q > 0 else -1)
            loss = q * (m - a)
            if move <= -L.position_stop_pct or loss <= -L.position_stop_usd:
                self._exit_all.add(sym)
                self.stopped[sym] = now + L.stop_cooldown_s
                msg = (f"POSITION STOP {sym}: {q:+d} @ avg {a:.2f}, mark {m:.2f} "
                       f"({move:+.2%}, {loss:+,.0f}) → flatten, no entry for {L.stop_cooldown_s:.0f}s")
                self._note(msg)
                fired.append(msg)
        # session stop
        if self.start_nw:
            pnl = self.book.pnl(marks)
            if pnl <= -L.session_hard_frac * self.start_nw:
                if self.kill.trip(f"session loss {pnl:+,.0f} ≤ −{L.session_hard_frac:.0%} of "
                                  f"{self.start_nw:,.0f}", now, flatten=True):
                    fired.append(f"SESSION HARD STOP {pnl:+,.0f}")
                    self._note(f"KILL session hard stop {pnl:+,.0f}")
            elif pnl <= -L.session_soft_frac * self.start_nw and not self.soft_stopped:
                self.soft_stopped = True
                msg = (f"SESSION SOFT STOP {pnl:+,.0f} ≤ −{L.session_soft_frac:.0%} of "
                       f"{self.start_nw:,.0f} → exits only")
                self._note(msg)
                fired.append(msg)
        return fired

    def poll_control(self) -> None:
        """The human switch: team/state/<seat>.kill containing halt | flatten | off."""
        try:
            cmd = self.control_path.read_text().strip().lower()
        except OSError:
            cmd = ""
        if cmd == self._control_seen:
            return
        self._control_seen = cmd
        if cmd in ("halt", "kill", "stop"):
            if self.kill.trip("manual (control file)", self.now()):
                self._note("KILL manual halt")
        elif cmd == "flatten":
            if self.kill.trip("manual flatten (control file)", self.now(), flatten=True):
                self._note("KILL manual flatten")
        elif cmd == "off":
            self.kill.reset("operator (control file)")
            self.soft_stopped = False
            self._note("KILL reset by operator")

    # ── what the guards want done ──────────────────────────────────────────

    def forced_exits(self) -> dict[str, int]:
        """symbol → signed shares to trade to bring the strategy position back to flat."""
        syms: Iterable[str] = list(self.book.qty) if self.kill.flatten else list(self._exit_all)
        return {s: -self.book.qty[s] for s in syms if self.book.qty.get(s)}

    def allows_new_risk(self) -> bool:
        return not (self.kill.tripped or self.soft_stopped)

    def status_line(self, marks: Mapping[str, float]) -> str:
        pnl = self.book.pnl(marks)
        state = ("KILLED" + ("+FLATTEN" if self.kill.flatten else "") + f" ({self.kill.reason})"
                 if self.kill.tripped else "SOFT-STOP (exits only)" if self.soft_stopped else "armed")
        return (f"risk {state} · strategy P&L {pnl:+,.0f} (start nw {self.start_nw or 0:,.0f}) · "
                f"strategy book {self.book.qty or '{}'} · halted {sorted(self.halts.halted) or '-'}"
                f"{' · MARKET HALT' if self.halts.market_halt else ''}")


# ─────────────────────────────────────────────────────────────────────────────
# Human kill switch from another terminal
# ─────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    """python -m team.risk <seat> halt|flatten|off   (or: status)"""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[1] not in ("halt", "flatten", "off", "status"):
        print(main.__doc__)
        return 2
    seat, cmd = argv
    path = STATE_DIR / f"{seat}.kill"
    if cmd == "status":
        print(f"{path}: {path.read_text().strip() if path.exists() else '(absent = armed)'}")
        return 0
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(cmd + "\n")
    print(f"{seat}: wrote '{cmd}' to {path} — the bot picks it up within 1 s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
