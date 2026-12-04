"""team/risk.py — the bot's risk layer (Phase 3: "make your bot hard to kill").

One object, `RiskManager`, sits between the strategy and the wire. Every
order-sending path in team/trader_w9.py asks `RiskManager.check()` first: the
primary strategy orders (W7Bot._place_order), the lead-lag link orders on the
primary, every secondary-venue order (VenueClient.send_ioc: link orders, event
trades, stray closes) and the IPO indication. An order the check refuses is
never sent. One that only part of the order fits is cut down to that part.

The module is pure Python with an injectable clock and no I/O except the
kill file, so every guard is unit-tested offline (tests/test_risk_manager.py).

Guards (thresholds argued in RISK.md):
  * hard limits     per-symbol shares and $ notional, seat gross $ and shares,
                    seat net $, max order size, the LULD price collar and a fat
                    finger check against the touch. The check runs BEFORE send.
                    Only the part of an order that grows |position| uses the
                    budgets: reducing risk is never blocked by a limit.
  * stop-loss       per position: what OUR fills added on a venue, against its
                    average cost; at -POS_STOP_PCT (and >= $POS_STOP_MIN_USD)
                    it flattens that position (cheap venue) or freezes
                    the symbol in reduce-only mode (a dear venue, where
                    crossing costs more than the stop saves).
                    Session: P&L of our fills (cash flow + marks - fees) vs
                    start net worth. Soft stop -> reduce-only for the
                    session; hard stop -> kill switch + flatten.
  * kill switch     one latch, `kill()`. While it is on, no new order goes
                    out (with flatten: only the risk layer's own flatten
                    orders). Automatic: hard session loss, reject rate,
                    primary disconnect / flapping. Manual: the kill file
                    (touch sessions/KILL_<team>; write "flatten" in it to also
                    flatten), SIGUSR1 / SIGUSR2 in trader_w9, or `kill()` /
                    `reset()` from code.
  * halts & shocks  TRADING_HALT / MARKET_HALT (and halt rejects) block the
                    symbol on that venue with no retries. On resume we wait
                    REENTRY_DELAY_S, then need a sane two-sided book, then
                    send at REENTRY_SIZE_FRAC size until REENTRY_RAMP_S.
                    SHOCK events and book gaps >= GAP_PCT put the symbol in
                    reduce-only mode for SHOCK_WINDOW_S.
                    A reject repeated for the same symbol blocks that symbol
                    for DUP_REJECT_BLOCK_S, so there is no reject storm.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable, Mapping

logger = logging.getLogger("team.risk")

PRIMARY = "primary"
INF = float("inf")

HALT_REJECTS = ("SYMBOL_HALTED", "MARKET_HALTED")
VENUE_BRAKE_REJECTS = ("SSR_RESTRICTED", "BORROW_UNAVAILABLE")   # the venue's short brakes: not our error


def _ok(x: float | None) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


# ── thresholds ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RiskLimits:
    """Every threshold in one place. RISK.md argues each value. Any field can
    be overridden from the environment as RISK_<FIELD NAME IN CAPS>, e.g.
    RISK_MAX_GROSS_USD=120000."""

    # hard limits (seat-wide: primary + every secondary venue account)
    max_pos_shares: int = 200            # |shares| per symbol (venue team limit 1000 / 4 seats = 250)
    max_pos_usd: float = 30_000.0        # |shares| x mark per symbol, ~10 % of seat net worth
    max_gross_usd: float = 135_000.0     # 90 % of the course's $150k seat rule: a full LULD gap stays inside
    max_gross_shares: int = 900          # 90 % of the course's 1,000-share seat rule
    max_net_usd: float = 100_000.0       # signed $ exposure: the market beta we can carry
    max_order_shares: int = 200          # fat finger: one order (the engine's own cap is 500)
    fat_finger_pct: float = 0.02         # a limit this far through the touch is a typo, not a trade
    luld_band_pct: float = 0.10          # replaced by SESSION_OPEN scenario.config.LULD_BAND_PCT
    luld_margin: float = 0.005           # stay this far inside the band (the mark moves while we send)
    seats: int = 4                       # the venue's position_limit is per TEAM

    # stop-loss
    pos_stop_pct: float = 0.03           # adverse move vs our average cost
    pos_stop_min_usd: float = 25.0       # ... and at least this many dollars (a 1-share probe is noise)
    pos_stop_cooloff_s: float = 120.0    # the stopped symbol stays reduce-only this long
    session_soft_stop: float = 0.010     # session P&L <= -1 % of start net worth: reduce-only
    session_hard_stop: float = 0.020     # session P&L <= -2 %: kill switch + flatten
    start_nw: float = 250_000.0          # until the bot tells us the real start net worth

    # kill switch: error rate and connectivity
    reject_window_s: float = 60.0
    reject_min: int = 6                  # at least this many of our own rejects in the window ...
    reject_rate: float = 0.25            # ... and at least this fraction of what we sent
    disconnect_kill_s: float = 30.0      # primary down this long: kill until it is stable again
    flap_count: int = 4                  # this many primary drops ...
    flap_window_s: float = 300.0         # ... inside this window: kill until stable
    stable_s: float = 30.0               # connected this long clears a connectivity kill
    kill_file_poll_s: float = 1.0

    # halts, re-entry, shocks, reject storms
    halt_default_s: float = 10.0         # a halt known only from a reject without "Resume in Ns"
    reentry_delay_s: float = 5.0         # after a resume: no order at all for this long
    reentry_max_spread: float = 0.01     # ... then only once the book is two-sided and this tight
    reentry_ramp_s: float = 30.0         # ... and orders that add risk go out at reduced size until here
    reentry_size_frac: float = 0.5
    shock_window_s: float = 60.0         # SHOCK or gap: the symbol is reduce-only this long
    gap_pct: float = 0.03                # one-update mid jump that counts as a gap (flashes are 1.5-2.5 %)
    gap_max_age_s: float = 5.0           # ... only between updates this close (no "gap" across a reconnect)
    dup_reject_block_s: float = 10.0     # the same reject twice on a symbol: leave it alone this long

    # flatten
    flatten_slip: float = 0.003          # IOC through the touch by this much
    flatten_gap_s: float = 2.0           # per position: one flatten order per this many seconds
    flatten_tries: int = 5
    dear_taker: float = 0.01             # a venue charging >= 1 % taker is not crossed to flatten
    in_flight_ttl_s: float = 5.0         # an IOC with no fill after this is dead

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RiskLimits":
        env = os.environ if env is None else env
        kw = {}
        for f in fields(cls):
            raw = env.get("RISK_" + f.name.upper())
            if raw is None or raw == "":
                continue
            kw[f.name] = int(raw) if f.type in ("int", int) else float(raw)
        return cls(**kw)


@dataclass
class Decision:
    """What check() allows: `qty` shares (0 = do not send) and why it was cut."""
    qty: int
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.qty > 0


@dataclass
class FlattenOrder:
    venue: str
    symbol: str
    side: str
    qty: int
    price: float
    why: str


@dataclass
class _Book:
    """Our own fills on one venue in one symbol (never a grant or allocation)."""
    pos: int = 0
    cost: float = 0.0          # average entry of the open position
    cash: float = 0.0          # cash flow from fills, fees included
    fees: float = 0.0

    def fill(self, side: str, qty: int, px: float, fee: float) -> None:
        d = qty if side == "buy" else -qty
        self.cash -= d * px + fee
        self.fees += fee
        new = self.pos + d
        if self.pos == 0 or (self.pos > 0) != (d > 0):       # opening, or reducing / flipping
            if new == 0:
                self.cost = 0.0
            elif self.pos == 0 or (new > 0) != (self.pos > 0):
                self.cost = px                                # opened or flipped: the new leg's price
        else:                                                 # adding: weighted average
            self.cost = (self.cost * abs(self.pos) + px * qty) / abs(new)
        self.pos = new

    def pnl(self, mark: float | None) -> float:
        return self.cash + (self.pos * mark if self.pos and _ok(mark) else 0.0)


@dataclass
class _Halts:
    """One venue's breakers: symbol -> logical deadline, plus the market."""
    symbols: dict[str, float] = field(default_factory=dict)
    market: float | None = None
    resumed: dict[str, float] = field(default_factory=dict)  # symbol -> resume time ("*" = market)


# ── the manager ─────────────────────────────────────────────────────────────
class RiskManager:
    """Pre-trade limits, stops, the kill switch and halt / shock handling.

    Feed it with on_quote / on_event / on_fill / on_order_sent / on_reject /
    on_connect / on_disconnect, call tick() about twice a second, ask check()
    before every order and send what flatten_orders() returns."""

    def __init__(self, limits: RiskLimits | None = None, *, team_id: str = "",
                 kill_file: str | Path | None = None, reset_file: str | Path | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits or RiskLimits()
        self.team_id = team_id
        self.clock = clock
        self.kill_file = Path(kill_file) if kill_file else None
        self.reset_file = Path(reset_file) if reset_file else None
        self.start_nw = self.limits.start_nw
        self.start_nw_known = False
        self.pos_cap = self.limits.max_pos_shares
        self.luld: dict[str, float] = {}                       # venue -> band
        self.taker: dict[str, float] = {}                      # venue -> taker fee
        # kill switch
        self.killed = False
        self.kill_reason = ""
        self.kill_source = ""                                  # "auto" | "human"
        self.kill_flatten = False
        self.kill_auto_clear = False                           # connectivity: clears once stable
        self.kills: list[tuple[float, str]] = []               # history, for the evidence log
        self._kill_file_t = -INF
        # session stop
        self.reduce_only = False
        self.reduce_only_reason = ""
        # per-symbol reduce-only windows: symbol -> (until, reason)
        self.sym_reduce: dict[str, tuple[float, str]] = {}
        # state
        self.books: dict[tuple[str, str], _Book] = {}
        self.marks: dict[str, float] = {}                      # symbol -> seat mark (latest mid / ref)
        self.quotes: dict[tuple[str, str], tuple[float | None, float | None, float]] = {}
        self.refs: dict[tuple[str, str], float] = {}
        self.halts: dict[str, _Halts] = {}
        self.in_flight: list[list] = []                        # [t, venue, sym, side, qty, px]
        self._sent: deque[float] = deque()
        self._rejects: deque[float] = deque()
        self._last_reject: dict[tuple[str, str, str], float] = {}
        self.blocked_until: dict[tuple[str, str], float] = {}  # (venue, sym) -> reject-storm block
        self.connected: dict[str, bool] = {}
        self.conn_since: dict[str, float] = {}
        self.drops: dict[str, deque[float]] = {}
        self.ever_connected: set[str] = set()
        self.flatten: dict[tuple[str, str], dict] = {}         # (venue, sym) -> {"why", "tries", "last"}
        self.n_blocked: dict[str, int] = {}
        self._log_t: dict[tuple, float] = {}

    # ── feeds ─────────────────────────────────────────────────────────────
    def set_start_nw(self, nw: float) -> None:
        if _ok(nw):
            self.start_nw = float(nw)
            self.start_nw_known = True
            logger.info("RISK start net worth $%s: soft stop $%s, hard stop $%s", f"{nw:,.0f}",
                        f"{-self.limits.session_soft_stop * nw:,.0f}",
                        f"{-self.limits.session_hard_stop * nw:,.0f}")

    def on_quote(self, venue: str, symbol: str, bid: float | None, ask: float | None,
                 ref: float | None = None) -> None:
        """A book update. Keeps marks and the venue's touch; a one-update jump
        of the mid >= gap_pct puts the symbol into the shock window."""
        now = self.clock()
        if _ok(ref):
            self.refs[(venue, symbol)] = float(ref)
        if not (_ok(bid) and _ok(ask)) or bid >= ask:
            prev = self.quotes.get((venue, symbol))
            self.quotes[(venue, symbol)] = (bid, ask, prev[2] if prev else now)
            if _ok(ref) and symbol not in self.marks:
                self.marks[symbol] = float(ref)
            return
        mid = 0.5 * (bid + ask)
        prev = self.quotes.get((venue, symbol))
        if prev and _ok(prev[0]) and _ok(prev[1]) and now - prev[2] <= self.limits.gap_max_age_s:
            pmid = 0.5 * (prev[0] + prev[1])
            jump = mid / pmid - 1.0
            if abs(jump) >= self.limits.gap_pct:
                self._reduce_sym(symbol, self.limits.shock_window_s,
                                 f"gap {jump:+.1%} on {venue}")
        self.quotes[(venue, symbol)] = (bid, ask, now)
        if venue == PRIMARY or symbol not in self.marks:      # the primary's mid is the seat mark
            self.marks[symbol] = mid

    def on_event(self, venue: str, event: str, data: Mapping | None) -> None:
        """Session events of one venue: halts, resumes, shocks, the session's
        LULD band and position limit, fees, block boundaries."""
        d = data or {}
        now = self.clock()
        h = self.halts.setdefault(venue, _Halts())
        sym = d.get("symbol")
        if event == "TRADING_HALT" and sym:
            dur = _num(d.get("duration"), self.limits.halt_default_s)
            h.symbols[sym] = now + dur + 1.0
            h.resumed.pop(sym, None)
            self._drop_in_flight(venue, sym)
            logger.warning("RISK HALT %s on %s for %.0fs (%s): no orders until it resumes",
                           sym, venue, dur, d.get("reason", ""))
        elif event == "TRADING_RESUMED" and sym:
            h.symbols.pop(sym, None)
            h.resumed[sym] = now
            logger.info("RISK RESUMED %s on %s: re-entry after %.0fs and a sane book", sym, venue,
                        self.limits.reentry_delay_s)
        elif event == "MARKET_HALT":
            dur = _num(d.get("duration"), self.limits.halt_default_s)
            h.market = now + dur + 1.0
            h.resumed.pop("*", None)
            self._drop_in_flight(venue, None)
            logger.warning("RISK MARKET HALT on %s for %.0fs (level %s)", venue, dur, d.get("level"))
        elif event == "MARKET_RESUMED":
            h.market = None
            h.resumed["*"] = now
            for s in list(h.symbols) if not d.get("symbols") else d["symbols"]:
                if s in h.symbols:
                    h.symbols.pop(s, None)
                    h.resumed[s] = now
            logger.info("RISK MARKET RESUMED on %s", venue)
        elif event == "SHOCK":
            syms = d.get("affected") or list((d.get("prices") or {}).keys())
            for s in syms:
                self._reduce_sym(s, self.limits.shock_window_s, f"SHOCK {d.get('shock_id', '')}")
            if not syms:
                self._reduce_sym("*", self.limits.shock_window_s, f"SHOCK {d.get('shock_id', '')}")
        elif event == "FEE_SCHEDULE":
            t = _num(d.get("taker"), None)
            if t is not None and t >= 0:
                self.taker[venue] = t
        elif event == "SESSION_OPEN":
            scen = d.get("scenario") or {}
            band = _num((scen.get("config") or {}).get("LULD_BAND_PCT"), None)
            if band:
                self.luld[venue] = band
            limit = scen.get("position_limit")
            if venue == PRIMARY and limit:
                self.pos_cap = min(self.limits.max_pos_shares, int(limit) // max(1, self.limits.seats))
            logger.info("RISK SESSION_OPEN on %s: LULD band %.1f%%, per-symbol cap %d shares",
                        venue, 100 * self.luld.get(venue, self.limits.luld_band_pct), self.pos_cap)
        elif event == "SESSION_PREOPEN" and venue == PRIMARY:
            self.new_session()
        if event in ("SESSION_PREOPEN", "SESSION_CLOSED"):
            self.halts[venue] = _Halts()

    def new_session(self) -> None:
        """A fresh block: forget this session's P&L, stops and windows. A kill a
        human set (or an automatic one) stays on: only reset() clears it."""
        self.books.clear()
        self.flatten.clear()
        self.sym_reduce.clear()
        self.reduce_only = False
        self.reduce_only_reason = ""
        self.in_flight.clear()
        self.blocked_until.clear()
        self.start_nw_known = False
        logger.info("RISK new session: P&L, stops and windows reset%s",
                    f" (kill switch still ON: {self.kill_reason})" if self.killed else "")

    def on_fill(self, venue: str, symbol: str, side: str, qty: int, price: float,
                fee: float = 0.0) -> None:
        self.books.setdefault((venue, symbol), _Book()).fill(side, int(qty), float(price), float(fee))
        left = int(qty)
        for e in self.in_flight:
            if left <= 0:
                break
            if e[1] == venue and e[2] == symbol and e[3] == side and e[4] > 0:
                take = min(left, e[4])
                e[4] -= take
                left -= take
        b = self.books[(venue, symbol)]
        if b.pos == 0:
            self.flatten.pop((venue, symbol), None)

    def on_order_sent(self, venue: str, symbol: str, side: str, qty: int, price: float) -> None:
        now = self.clock()
        self._sent.append(now)
        self.in_flight.append([now, venue, symbol, side, int(qty), float(price)])

    def on_reject(self, venue: str, code: str, message: str = "", symbol: str | None = None) -> None:
        """A reject: halts mark the symbol halted (no retry until the resume);
        a repeat on one symbol blocks it; our own errors feed the rate kill."""
        now = self.clock()
        if symbol:
            self._drop_in_flight(venue, symbol)
        if code in HALT_REJECTS:
            h = self.halts.setdefault(venue, _Halts())
            secs = _resume_in(message) or self.limits.halt_default_s
            if code == "MARKET_HALTED" or not symbol:
                h.market = max(h.market or 0.0, now + secs + 1.0)
            else:
                h.symbols[symbol] = max(h.symbols.get(symbol, 0.0), now + secs + 1.0)
            self._log(("halt-reject", venue, symbol), "RISK %s on %s %s: treated as a halt for %.0fs",
                      code, venue, symbol or "", secs)
            return
        if symbol:
            key = (venue, symbol, code)
            if now - self._last_reject.get(key, -INF) <= self.limits.dup_reject_block_s:
                self.blocked_until[(venue, symbol)] = now + self.limits.dup_reject_block_s
                self._log(("dup", venue, symbol), "RISK %s %s rejected twice [%s]: blocked %.0fs",
                          venue, symbol, code, self.limits.dup_reject_block_s)
            self._last_reject[key] = now
        if code in VENUE_BRAKE_REJECTS:
            return
        self._rejects.append(now)
        self._error_rate_check(now)

    def on_connect(self, venue: str) -> None:
        now = self.clock()
        self.connected[venue] = True
        self.conn_since[venue] = now
        self.ever_connected.add(venue)

    def on_disconnect(self, venue: str) -> None:
        now = self.clock()
        self.connected[venue] = False
        self.conn_since[venue] = now
        q = self.drops.setdefault(venue, deque())
        q.append(now)
        while q and q[0] < now - self.limits.flap_window_s:
            q.popleft()
        self._drop_in_flight(venue, None)
        if venue == PRIMARY and len(q) >= self.limits.flap_count:
            self.kill(f"primary link flapping: {len(q)} drops in {self.limits.flap_window_s:.0f}s",
                      auto_clear=True)

    # ── the kill switch ───────────────────────────────────────────────────
    def kill(self, reason: str, *, flatten: bool = False, source: str = "auto",
             auto_clear: bool = False) -> None:
        """Trip the switch: no new orders. flatten=True also closes what our
        fills opened (cheap venues only). A stronger trip upgrades a weaker
        one (a connectivity kill becomes latched; flatten is never undone)."""
        if self.killed:
            self.kill_flatten = self.kill_flatten or flatten
            if self.kill_auto_clear and not auto_clear:
                self.kill_auto_clear = False
                self.kill_reason, self.kill_source = reason, source
            if flatten:
                self._flatten_all(reason)
            return
        self.killed = True
        self.kill_reason, self.kill_source = reason, source
        self.kill_flatten, self.kill_auto_clear = flatten, auto_clear
        self.kills.append((self.clock(), reason))
        logger.error("RISK KILL SWITCH ON (%s%s%s): %s", source,
                     ", flatten" if flatten else "", ", clears when stable" if auto_clear else "",
                     reason)
        if flatten:
            self._flatten_all(reason)

    def reset(self, source: str = "human") -> None:
        if not self.killed:
            return
        logger.warning("RISK KILL SWITCH OFF (%s; was: %s)", source, self.kill_reason)
        self.killed = False
        self.kill_reason = self.kill_source = ""
        self.kill_flatten = self.kill_auto_clear = False

    # ── the periodic check ────────────────────────────────────────────────
    def tick(self) -> None:
        """Run about twice a second: kill / reset files, connectivity,
        session and position stops, expired windows."""
        now = self.clock()
        self._poll_files(now)
        self._connectivity(now)
        self._session_stop()
        self._position_stops(now)
        for s, (until, _) in list(self.sym_reduce.items()):
            if now >= until:
                self.sym_reduce.pop(s, None)
        self.in_flight = [e for e in self.in_flight
                          if e[4] > 0 and now - e[0] < self.limits.in_flight_ttl_s]

    def _poll_files(self, now: float) -> None:
        if now - self._kill_file_t < self.limits.kill_file_poll_s:
            return
        self._kill_file_t = now
        if self.reset_file is not None and self.reset_file.exists():
            try:
                self.reset_file.unlink()
            except OSError:
                pass
            self.reset("human: reset file")
        if self.kill_file is None:
            return
        if self.kill_file.exists():
            if not self.killed or self.kill_auto_clear:
                try:
                    flat = "flatten" in self.kill_file.read_text().lower()
                except OSError:
                    flat = False
                self.kill(f"human: kill file {self.kill_file}", flatten=flat, source="human")
        elif self.killed and self.kill_source == "human" and "kill file" in self.kill_reason:
            self.reset("human: kill file removed")

    def _connectivity(self, now: float) -> None:
        if PRIMARY not in self.ever_connected:
            return
        up = self.connected.get(PRIMARY, False)
        since = self.conn_since.get(PRIMARY, now)
        if not up and now - since >= self.limits.disconnect_kill_s:
            self.kill(f"primary disconnected for {now - since:.0f}s", auto_clear=True)
        elif up and self.killed and self.kill_auto_clear and now - since >= self.limits.stable_s:
            self.reset(f"auto: primary stable for {now - since:.0f}s")

    def _error_rate_check(self, now: float) -> None:
        w = self.limits.reject_window_s
        while self._rejects and self._rejects[0] < now - w:
            self._rejects.popleft()
        while self._sent and self._sent[0] < now - w:
            self._sent.popleft()
        n_rej, n_sent = len(self._rejects), max(1, len(self._sent))
        if n_rej >= self.limits.reject_min and n_rej / n_sent >= self.limits.reject_rate:
            self.kill(f"error rate: {n_rej} rejects / {len(self._sent)} orders in {w:.0f}s")

    def session_pnl(self) -> float:
        """P&L of our own fills this session (cash flow + marks - fees): the
        strategy's P&L against just holding the opening book."""
        return sum(b.pnl(self._mark(v, s)) for (v, s), b in self.books.items())

    def _session_stop(self) -> None:
        pnl = self.session_pnl()
        nw = self.start_nw
        if pnl <= -self.limits.session_hard_stop * nw:
            self.kill(f"session stop: P&L ${pnl:,.0f} <= -{self.limits.session_hard_stop:.1%} "
                      f"of ${nw:,.0f}", flatten=True)
        elif pnl <= -self.limits.session_soft_stop * nw and not self.reduce_only:
            self.reduce_only = True
            self.reduce_only_reason = (f"session soft stop: P&L ${pnl:,.0f} <= "
                                       f"-{self.limits.session_soft_stop:.1%} of ${nw:,.0f}")
            logger.error("RISK REDUCE-ONLY: %s", self.reduce_only_reason)

    def position_pnl(self, venue: str, symbol: str) -> tuple[float, float]:
        """(adverse move as a fraction of cost, $ P&L of the open part)."""
        b = self.books.get((venue, symbol))
        mark = self._mark(venue, symbol)
        if not b or not b.pos or not _ok(mark) or not _ok(b.cost):
            return 0.0, 0.0
        move = (mark / b.cost - 1.0) * (1 if b.pos > 0 else -1)
        return move, (mark - b.cost) * b.pos

    def _position_stops(self, now: float) -> None:
        for (venue, sym), b in list(self.books.items()):
            if not b.pos or (venue, sym) in self.flatten:
                continue
            move, usd = self.position_pnl(venue, sym)
            if move <= -self.limits.pos_stop_pct and usd <= -self.limits.pos_stop_min_usd:
                why = (f"position stop {venue} {sym} {b.pos:+d} @ {b.cost:.2f}: "
                       f"{move:+.1%} (${usd:,.0f})")
                self._reduce_sym(sym, self.limits.pos_stop_cooloff_s, why)
                if self.dear(venue):
                    logger.error("RISK %s — %s charges %.0f bp taker: reduce-only, no crossing",
                                 why, venue, 1e4 * self.taker.get(venue, 0.0))
                    self.flatten[(venue, sym)] = {"why": why, "tries": self.limits.flatten_tries,
                                                  "last": now}   # done: never crossed
                else:
                    logger.error("RISK %s — flattening", why)
                    self.flatten[(venue, sym)] = {"why": why, "tries": 0, "last": -INF}

    def _flatten_all(self, why: str) -> None:
        for (venue, sym), b in self.books.items():
            if b.pos and not self.dear(venue):
                self.flatten.setdefault((venue, sym), {"why": why, "tries": 0, "last": -INF})

    def flatten_orders(self) -> list[FlattenOrder]:
        """IOCs to send now: what our fills opened on (venue, symbol), at the
        venue's touch through by flatten_slip. Never the grant, never into a
        halt, at most one per position per flatten_gap_s, flatten_tries in all."""
        now = self.clock()
        out = []
        for (venue, sym), st in list(self.flatten.items()):
            b = self.books.get((venue, sym))
            if not b or not b.pos:
                self.flatten.pop((venue, sym), None)
                continue
            if st["tries"] >= self.limits.flatten_tries or now - st["last"] < self.limits.flatten_gap_s:
                continue
            if self.halted(venue, sym):
                continue
            bid, ask, _ = self.quotes.get((venue, sym), (None, None, 0.0))
            if b.pos > 0 and _ok(bid):
                o = FlattenOrder(venue, sym, "sell", b.pos, bid * (1 - self.limits.flatten_slip), st["why"])
            elif b.pos < 0 and _ok(ask):
                o = FlattenOrder(venue, sym, "buy", -b.pos, ask * (1 + self.limits.flatten_slip), st["why"])
            else:
                continue
            st["tries"] += 1
            st["last"] = now
            out.append(o)
        return out

    # ── the SDK's gate ────────────────────────────────────────────────────
    def check_order(self, symbol: str, side: str, qty: int, price: float,
                    portfolio=None, market=None) -> tuple[bool, str]:
        """The SDK's `trading_loop` calls `bot.risk.check_order(...)` on every
        signal before `_place_order`. W9Bot puts this RiskManager at `bot.risk`,
        replacing the SDK's Level-1 gate (which approves everything); without
        this method the first strategy signal raised AttributeError and killed
        the trading loop (flash fades, event plans and the heartbeat stopped;
        found replaying the Nov 13 tape through w10, Dec 4). Approve here, as
        the SDK gate did: the real check is `check()`, run in W9Bot._place_order
        with every venue's positions, where it can also trim the quantity."""
        return True, "checked in _place_order"

    # ── the pre-trade check ───────────────────────────────────────────────
    def check(self, venue: str, symbol: str, side: str, qty: int, price: float,
              positions: Mapping[str, Mapping[str, int]], *, bid: float | None = None,
              ask: float | None = None, purpose: str = "strategy") -> Decision:
        """How many of `qty` may go out now. `positions` is every venue
        account's holdings (venue -> symbol -> shares), grants included.
        purpose: "strategy" | "flatten" (the risk layer's own) | "ipo"."""
        lim = self.limits
        now = self.clock()
        if qty <= 0 or not _ok(price) or side not in ("buy", "sell"):
            return self._block(venue, symbol, "bad order")
        if bid is None and ask is None:
            bid, ask, _ = self.quotes.get((venue, symbol), (None, None, 0.0))

        pos = int((positions.get(venue) or {}).get(symbol, 0)) + self._flight(venue, symbol)
        reducing = min(qty, max(0, pos if side == "sell" else -pos))

        # 1. kill switch: nothing, except our own flatten while it is on with flatten
        if self.killed:
            if not (purpose == "flatten" and self.kill_flatten and reducing > 0):
                return self._block(venue, symbol, f"kill switch: {self.kill_reason}")
        # 2. halts: never into a halted symbol or market, never retried
        if self.halted(venue, symbol):
            return self._block(venue, symbol, "halted")
        # 3. deliberate re-entry after a resume
        phase = self._reentry(venue, symbol, now, bid, ask)
        if phase in ("wait", "book"):
            return self._block(venue, symbol, f"re-entry {phase}")
        # 4. reject storm
        if now < self.blocked_until.get((venue, symbol), -INF):
            return self._block(venue, symbol, "repeat reject")
        # 5. price sanity: the venue's LULD collar and the fat finger
        ref = self.refs.get((venue, symbol)) or self.refs.get((PRIMARY, symbol))
        band = self.luld.get(venue, self.luld.get(PRIMARY, lim.luld_band_pct)) - lim.luld_margin
        if _ok(ref) and band > 0 and not (ref * (1 - band) <= price <= ref * (1 + band)):
            return self._block(venue, symbol, f"LULD collar {price:.2f} outside {ref:.2f} ±{band:.1%}")
        if purpose != "ipo":
            if side == "buy" and _ok(ask) and price > ask * (1 + lim.fat_finger_pct):
                return self._block(venue, symbol, f"fat finger: buy {price:.2f} vs ask {ask:.2f}")
            if side == "sell" and _ok(bid) and price < bid * (1 - lim.fat_finger_pct):
                return self._block(venue, symbol, f"fat finger: sell {price:.2f} vs bid {bid:.2f}")

        if purpose == "flatten":
            return Decision(min(reducing, lim.max_order_shares), "" if reducing >= qty else "flatten: reduce only")

        # 6. reduce-only states: the session soft stop, a stopped / shocked symbol
        why_ro = self.reduce_only_reason if self.reduce_only else self._sym_reduce(symbol, now)
        adding = qty - reducing
        reason = ""
        if why_ro and adding > 0:
            adding, reason = 0, f"reduce-only ({why_ro})"
        # 7. the hard limits, on the part that adds exposure
        if adding > 0:
            room, why = self._room(venue, symbol, side, price, positions)
            if room < adding:
                adding, reason = max(0, room), why
            if phase == "ramp" and adding > 0:
                cut = max(1, int(adding * lim.reentry_size_frac)) if adding > 1 else adding
                if cut < adding:
                    adding, reason = cut, "re-entry ramp: reduced size"
        allowed = reducing + adding
        if allowed > lim.max_order_shares:
            allowed, reason = lim.max_order_shares, f"max order {lim.max_order_shares}"
        if allowed <= 0:
            return self._block(venue, symbol, reason or "limit")
        if allowed < qty:
            self._count(reason + " (cut)")
        return Decision(allowed, reason if allowed < qty else "")

    def _room(self, venue: str, symbol: str, side: str, price: float,
              positions: Mapping[str, Mapping[str, int]]) -> tuple[int, str]:
        """New exposure the limits leave for this order (shares), and which one binds."""
        lim = self.limits
        sgn = 1 if side == "buy" else -1
        seat: dict[str, int] = {}
        for v, book in positions.items():
            for s, q in (book or {}).items():
                if q:
                    seat[s] = seat.get(s, 0) + int(q)
        for e in self.in_flight:
            if e[4] > 0:
                seat[e[2]] = seat.get(e[2], 0) + (e[4] if e[3] == "buy" else -e[4])
        sym_pos = seat.get(symbol, 0)
        mark = lambda s: (max(price, self.marks.get(s, 0.0)) if s == symbol
                          else self.marks.get(s, 0.0))
        rooms: list[tuple[int, str]] = []
        # per symbol: shares and $ (seat-wide)
        if sym_pos * sgn >= 0:
            rooms.append((self.pos_cap - abs(sym_pos), f"max position {self.pos_cap} shares"))
            rooms.append((int((lim.max_pos_usd - abs(sym_pos) * mark(symbol)) // price),
                          f"max position ${lim.max_pos_usd:,.0f}"))
        else:                                   # the order first unwinds the seat's other side
            rooms.append((abs(sym_pos) + self.pos_cap, f"max position {self.pos_cap} shares"))
            rooms.append((abs(sym_pos) + int(lim.max_pos_usd // price), f"max position ${lim.max_pos_usd:,.0f}"))
        gross_sh = sum(abs(q) for q in seat.values())
        gross_usd = sum(abs(q) * mark(s) for s, q in seat.items())
        net_usd = sum(q * mark(s) for s, q in seat.items())
        rooms.append((lim.max_gross_shares - gross_sh, f"max gross {lim.max_gross_shares} shares"))
        rooms.append((int((lim.max_gross_usd - gross_usd) // price), f"max gross ${lim.max_gross_usd:,.0f}"))
        net_room = (lim.max_net_usd - sgn * net_usd) // price
        rooms.append((int(net_room), f"max net ${lim.max_net_usd:,.0f}"))
        room, why = min(rooms, key=lambda r: r[0])
        return max(0, room), why

    # ── helpers ───────────────────────────────────────────────────────────
    def dear(self, venue: str) -> bool:
        return self.taker.get(venue, 0.0) >= self.limits.dear_taker

    def halted(self, venue: str, symbol: str) -> bool:
        """True while the venue's market or the symbol is halted. A halt whose
        resume we never heard (a reconnect) lapses at its deadline and counts
        as a resume then, so the re-entry gate still applies."""
        h = self.halts.get(venue)
        if h is None:
            return False
        now = self.clock()
        if h.market is not None:
            if now < h.market:
                return True
            h.resumed["*"] = h.market
            h.market = None
        until = h.symbols.get(symbol)
        if until is not None:
            if now < until:
                return True
            h.symbols.pop(symbol, None)
            h.resumed[symbol] = until
        return False

    def _reentry(self, venue: str, symbol: str, now: float, bid, ask) -> str:
        """"" (normal) | "wait" | "book" | "ramp" for a symbol after a resume."""
        h = self.halts.get(venue)
        if h is None:
            return ""
        t = max(h.resumed.get(symbol, -INF), h.resumed.get("*", -INF))
        if t == -INF:
            return ""
        age = now - t
        if age >= self.limits.reentry_ramp_s:
            return ""
        if age < self.limits.reentry_delay_s:
            return "wait"
        if not (_ok(bid) and _ok(ask)) or bid >= ask or (ask - bid) / bid > self.limits.reentry_max_spread:
            return "book"
        return "ramp"

    def _reduce_sym(self, symbol: str, secs: float, why: str) -> None:
        until = self.clock() + secs
        cur = self.sym_reduce.get(symbol)
        if cur is None or cur[0] < until:
            self.sym_reduce[symbol] = (until, why)
        if cur is None:
            logger.warning("RISK REDUCE-ONLY %s for %.0fs: %s", symbol, secs, why)

    def _sym_reduce(self, symbol: str, now: float) -> str:
        for s in (symbol, "*"):
            w = self.sym_reduce.get(s)
            if w and now < w[0]:
                return w[1]
        return ""

    def _flight(self, venue: str, symbol: str) -> int:
        now = self.clock()
        return sum((e[4] if e[3] == "buy" else -e[4]) for e in self.in_flight
                   if e[1] == venue and e[2] == symbol and e[4] > 0
                   and now - e[0] < self.limits.in_flight_ttl_s)

    def _drop_in_flight(self, venue: str, symbol: str | None) -> None:
        self.in_flight = [e for e in self.in_flight
                          if not (e[1] == venue and (symbol is None or e[2] == symbol))]

    def _mark(self, venue: str, symbol: str) -> float | None:
        q = self.quotes.get((venue, symbol))
        if q and _ok(q[0]) and _ok(q[1]) and q[0] < q[1]:
            return 0.5 * (q[0] + q[1])
        return self.marks.get(symbol)

    def _count(self, reason: str) -> str:
        key = re.split(r"[:(\d$]", reason)[0].strip()
        if reason.endswith(" (cut)"):
            key += " (cut)"
        self.n_blocked[key] = self.n_blocked.get(key, 0) + 1
        return key

    def _block(self, venue: str, symbol: str, reason: str) -> Decision:
        key = self._count(reason)
        self._log(("block", venue, symbol, key), "RISK BLOCK %s %s: %s", venue, symbol, reason)
        return Decision(0, reason)

    def _log(self, key: tuple, fmt: str, *args) -> None:
        """At most one line per key per 10 s: a blocked strategy must not flood the log."""
        now = self.clock()
        if now - self._log_t.get(key, -INF) >= 10.0:
            self._log_t[key] = now
            logger.warning(fmt, *args)

    def status_line(self) -> str:
        pnl = self.session_pnl()
        halted = {v: sorted(s for s in h.symbols if self.halted(v, s)) + (["*MARKET*"] if h.market else [])
                  for v, h in self.halts.items()}
        halted = {v: s for v, s in halted.items() if s}
        return (f"kill {'ON (' + self.kill_reason + ')' if self.killed else 'off'} · "
                f"reduce-only {'ON' if self.reduce_only else 'off'} · session P&L ${pnl:,.0f} "
                f"({pnl / self.start_nw:+.2%} of ${self.start_nw:,.0f}) · open "
                + (", ".join(f"{v}:{s} {b.pos:+d}" for (v, s), b in self.books.items() if b.pos) or "none")
                + f" · halted {halted or 'none'} · reduce {sorted(self.sym_reduce) or 'none'}"
                f" · blocked {self.n_blocked or '{}'}")


def _num(x, default):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _resume_in(message: str | None) -> float | None:
    m = re.search(r"Resume in (\d+(?:\.\d+)?)s", message or "")
    return float(m.group(1)) if m else None
