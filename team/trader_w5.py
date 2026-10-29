"""Week 5 trader (Risk: breakers, stops, liquidation) — week 4's shock-switch
on plumbing that keeps its own books (Phase 1 requirements).

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_w5

Strategy (from week02_alpha_bot.py): a CALENDAR_EVENT announces the move
(data["pct"], ["ramp_ticks"], ["overshoot"]) the moment it fires.
    pct > 0  RIDE  buy now, sell into the overshoot peak
    pct < 0  FADE  sell what we hold now, buy the overshoot trough once the
                   ramp is done, sell the rebound, restore the core inventory
A leg trades only if its designed edge beats EDGE_OVER_COST x round-trip fees,
and a position we opened is sold only above entry + fees (stops excepted).
Long-only: a sell never exceeds holdings. Quiet-time dip buys are off (they
lost their fees live on Oct 23); one 1-share heartbeat round trip after the
open, crossing both ways (an IOC resting at the bid can never fill).
Week 5 risk (breakers, liquidation): a symbol under TRADING_HALT / MARKET_HALT
gets no orders and its event plan's clock is paused until TRADING_RESUMED /
MARKET_RESUMED (or the announced duration runs out); halt rejects do not count
toward MAX_REJECTS. After a resume we send a 1-share probe round trip on the
symbol (once its event plan is done), so the tape shows activity resuming. Hard limits in W5Bot._place_order: a buy never takes the
position past our seat's share of the TEAM limit, min(SEAT_MAX_SHARES,
position_limit / TEAM_SEATS) — the venue counts all four seats together — and never
spends below CASH_FLOOR (no margin loan, so no margin call or liquidation).
Kill switch: on the strategy's P&L against just holding the opening book, not
on net worth, so a market-wide move in the granted inventory cannot trip it;
when tripped it stops new risk (entries, derisk sells), not buybacks of core.

Plumbing (W5Bot), per the Phase 1 brief:
  * books     team/ledger.py (the team's ledger): position, average entry,
              realized / unrealized P&L and fees from our own fills; IPO
              allocations, starting grants and dividends booked separately
  * reconcile against our leaderboard row at SESSION_CLOSED, logged OK/MISMATCH
  * reconnect exponential backoff + jitter; books and book re-synced from the
              exchange after every (re)connect
  * wire      every frame parsed through the typed union; orders are PlaceOrder
              models (IOC: nothing rests, so nothing stacks or self-crosses)
  * rejects   nothing is sent during auctions; trading stops at MAX_REJECTS
  * close     no market-order flatten (it cost ~$820 of spread on Oct 23)
  * clock     decisions use now() = on_tick count x TICK_INTERVAL, never the
              wall clock (Lab 4, step 7); the wall clock only paces reconnects
              and stamps the tape
  * tape      every frame we receive, and every order we send, appended to
              sessions/live_<team>_<start>.jsonl (TAPE_DIR overrides; TAPE=0
              turns it off). Same {"ts", "msg"} lines as the course tapes, so
              today's session replays in scripts/week02_event_backtest.py and
              scripts/markout.py splits its fills into fees / slippage / markout
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Teacher's advice: poll every 0.1 s (event legs are sub-second races). One
# order per tick keeps us at <= 10 orders/s. Must be set before config loads;
# an explicit TICK_INTERVAL in the shell still wins.
os.environ.setdefault("TICK_INTERVAL", "0.1")

import websockets
from pydantic import TypeAdapter, ValidationError
from shared.messages import (
    AnyExchangeMessage,
    BookSnapshot,
    ErrorMsg,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config
from trader.trader import _print_startup

from arena import Signal, Trader
from arena.trader import _AdaptedTraderBot
from team.ledger import Ledger

logger = logging.getLogger(__name__)

# ── IPO (ORCA: range $24-28, 4,000 shares) ──────────────────────────────────
IPO_SYMBOL = "ORCA"
IPO_QTY = 100            # small: cash is only debited if allocated
IPO_MAX_PRICE = 27.0     # bid just under the top of the range

# ── Event machinery (teacher's parameters) ──────────────────────────────────
VENUE_TICK_SEC = 1.0
VENUE_POSITION_CAP = 400       # until SESSION_OPEN tells us the scenario's position_limit
TEAM_SEATS = int(os.environ.get("TEAM_SEATS", "4"))                 # the limit is per team: split it
SEAT_MAX_SHARES = int(os.environ.get("SEAT_MAX_SHARES", "150"))     # and never more than this per seat
CASH_FLOOR = 1_000.0           # a buy never spends cash below this: no margin loan, ever
HALT_RETRY_SEC = 10.0          # a halt we only learned from a reject: retry after this
PROBE_TRIES = 5                # post-resume 1-share probe: IOC attempts before giving up
MAX_SHARES = 100         # per symbol, per event (smaller than the teacher's 200)
RISK_FRACTION = 0.10     # max notional per symbol, fraction of net worth
MAX_CHUNK = 40
ENTRY_SLIPPAGE = 0.5
RIDE_TAKE = 0.9
FADE_STOP = 0.015
RIDE_TIME_STOP = 3.0
FADE_TIME_STOP = 6.0
KILL_SWITCH = 0.03       # halt when strategy P&L falls this fraction of start net worth below its peak
DEFAULT_TAKER = 0.0030
EDGE_OVER_COST = 3.0     # trade an event leg only if its edge > 3x round-trip fees (slippage buffer)

# ── Quiet-time trading: only when the expected gain beats the fees ──────────
# Round trip costs 2 x taker (0.60 % at 0.30 %). A dip must exceed that by
# FEE_MARGIN before we bother; entries are passive (at the bid, no taker fee).
WINDOW = 20
QUIET_DIP_BUYS = False   # off: the 0.9 % dip edge did not pay the fees live
FEE_MARGIN = 1.5         # required dip = FEE_MARGIN x round-trip fees
STOP_LOSS = 0.015
MAX_HOLD_SEC = 120.0     # time stop for quiet-time positions
HEARTBEAT_SEC = 20.0     # one 1-share marketable buy, so we are active after the cross
HEARTBEAT_HOLD_SEC = 10.0
ORDER_QTY = 10
MAX_POSITION = 50
CASH_RESERVE = 0.5
COOLDOWN_SEC = 3.0       # per-symbol gap between quiet-time orders
EXIT_GAP_SEC = 15.0      # quiet-time exits: a resting sell may still be open
ENTRY_GAP_SEC = 30.0     # quiet dip-buys: a resting buy may still be open
EVENT_GAP_SEC = 0.6      # per-symbol gap between event-plan orders (stops piling up)


@dataclass
class Plan:
    symbol: str
    mode: str                 # "ride" | "fade"
    pre: float
    pct: float
    overshoot: float
    t0: float
    ramp_s: float
    state: str = "enter"      # ride: enter→hold→done ; fade: derisk→wait→enter→hold→restore→done
    target_qty: int = 0
    held: int = 0
    entry_px: float = 0.0
    core0: int = -1
    core_sent: int = 0
    core_sold: int = 0
    core_back: int = 0
    extra_ok: bool = True
    log: list = field(default_factory=list)


class Week5Trader(Trader):
    def __init__(self) -> None:
        super().__init__()
        self._n = 0                                   # logical clock
        self.plans: dict[str, Plan] = {}
        self._mids: dict[str, float] = {}
        self._peak_pnl = 0.0
        self._start_cash: float | None = None
        self._start_nw = 0.0
        self._base: dict[str, int] = {}             # opening book: what "do nothing" holds
        self.halted = False
        self.books_ready = True     # W5Bot clears this until the exchange's books are in
        self.position_limit = VENUE_POSITION_CAP
        self._halts: dict[str, float] = {}           # symbol -> logical time it may resume
        self._market_halt_until: float | None = None
        self.margin_called = False
        self._probe: dict[str, int] = {}             # symbol -> probe attempts left
        self.taker = DEFAULT_TAKER
        self._last_order: dict[str, int] = {}
        self._entry: dict[str, tuple[float, int]] = {}
        self._heartbeat: set[str] = set()
        self._last_entry: dict[str, float] = {}
        self._last_exit: dict[str, float] = {}
        self._entry_qty: dict[str, int] = {}
        self._ipo_px: float | None = None
        self._heartbeat_sent = False

    def now(self) -> float:
        """Logical seconds: on_tick calls x the loop interval."""
        return self._n * config.TICK_INTERVAL_SEC

    # ── IPO ────────────────────────────────────────────────────────────────
    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int,
               data: dict) -> tuple[int, float] | None:
        """ORCA: 100 shares up to $27, i.e. a 2.5 % of the deal, below the top.

        Why: the listing may pop or break, so the size is small (≈$2.7k of a
        ~$195k seat) and fits the cash at any offer. Allocation is pro rata,
        so we bid the size we actually want rather than inflating it. $27 skips
        a deal priced at the very top, where the expected pop is thinnest.
        """
        px = min(IPO_MAX_PRICE, hi)
        if symbol != IPO_SYMBOL or px < lo:
            return None
        logger.info("IPO bid %s qty=%d max=%.2f (range %.2f-%.2f)",
                    symbol, IPO_QTY, px, lo, hi)
        return IPO_QTY, px

    # ── Events ─────────────────────────────────────────────────────────────
    def _reset(self):
        """Fresh block (week switch / reopen): forget open-play state."""
        self.plans.clear()
        self._entry.clear()
        self._heartbeat.clear()
        self._heartbeat_sent = False
        self._last_order.clear()
        self._last_entry.clear()
        self._last_exit.clear()
        self._entry_qty.clear()
        self._start_cash = None
        self._start_nw = 0.0
        self._base.clear()
        self._peak_pnl = 0.0
        self.halted = False
        self._halts.clear()
        self._market_halt_until = None
        self.margin_called = False
        self._probe.clear()
        self._n = 0
        logger.info("RESET for new session block")

    # ── Halts (week 5 circuit breakers) ────────────────────────────────────
    def halt(self, symbol: str | None, duration: float | None) -> None:
        """Stop trading `symbol` (None = the whole market) until it resumes."""
        until = self.now() + (float(duration) if duration else HALT_RETRY_SEC) + 1.0
        if symbol is None:
            self._market_halt_until = until
        else:
            self._halts[symbol] = until
        logger.warning("HALT %s for %.0fs", symbol or "MARKET", until - self.now())

    def resume(self, symbol: str | None) -> None:
        """Trading is back: lift the halt and queue a probe so we trade again."""
        if symbol is None:
            self._market_halt_until = None
            for sym in list(self.plans) or list(self._mids)[:1]:
                self._probe[sym] = PROBE_TRIES
        else:
            self._halts.pop(symbol, None)
            self._probe[symbol] = PROBE_TRIES
        logger.info("RESUMED %s", symbol or "MARKET")

    def tradeable(self, symbol: str) -> bool:
        """False while the symbol or the market is halted. A halt whose
        resume we missed (e.g. across a reconnect) lapses at its deadline."""
        now = self.now()
        if self._market_halt_until is not None:
            if now < self._market_halt_until:
                return False
            self._market_halt_until = None
        until = self._halts.get(symbol)
        if until is not None:
            if now < until:
                return False
            self._halts.pop(symbol, None)
        return True

    def on_event(self, event, message, data):
        if event == "SESSION_PREOPEN":
            self._reset()
            return
        if event == "TRADING_HALT" and data.get("symbol"):
            self.halt(data["symbol"], data.get("duration"))
            return
        if event == "TRADING_RESUMED" and data.get("symbol"):
            self.resume(data["symbol"])
            return
        if event == "MARKET_HALT":
            self.halt(None, data.get("duration"))
            return
        if event == "MARKET_RESUMED":
            self.resume(None)
            return
        if event == "MARGIN_CALL":
            self.margin_called = True                 # no new buys from here on
            logger.error("MARGIN CALL: %s", message)
            return
        if event == "FEE_SCHEDULE" and data.get("taker") is not None:
            try:
                fee = float(data["taker"])
                if math.isfinite(fee) and fee >= 0:
                    self.taker = fee
            except (TypeError, ValueError):
                pass
            return
        if event.startswith("IPO") and event not in ("IPO_OPEN", "IPO_ANNOUNCE", "IPO_SUB_RESULT"):
            for key in ("offer_price", "price", "final_price"):
                try:
                    val = float(data.get(key))
                except (TypeError, ValueError):
                    continue
                if val > 0:
                    self._ipo_px = val        # our true ORCA cost basis
                    logger.info("IPO price captured: %.2f (%s)", val, event)
                    break
            return
        if event != "CALENDAR_EVENT":
            return
        pct = float(data.get("pct") or 0.0)
        if pct == 0.0:
            return
        ramp_s = max(1, int(data.get("ramp_ticks") or 15)) * VENUE_TICK_SEC
        ov = float(data.get("overshoot") or 1.0)
        cost = 2 * self.taker * EDGE_OVER_COST
        ride_edge = (RIDE_TAKE * ov - ENTRY_SLIPPAGE) * pct
        drop_edge = (ov - 0.5) * abs(pct)
        rebound_edge = (ov - 1.0) * abs(pct)
        for sym in data.get("affected") or ([data["symbol"]] if data.get("symbol") else []):
            pre = self._mids.get(sym)
            if not pre or sym == IPO_SYMBOL:
                continue
            if pct > 0:
                if ride_edge <= cost:
                    continue
                mode = "ride"
            else:
                if drop_edge <= cost:
                    continue
                mode = "fade"
            p = Plan(sym, mode, pre, pct, ov, self.now(), ramp_s,
                     state="enter" if mode == "ride" else "derisk")
            if mode == "fade" and rebound_edge <= cost:
                p.extra_ok = False
            self.plans[sym] = p
            logger.info("EVENT plan %s %s pct=%+.3f ramp=%.0fs", sym, mode, pct, ramp_s)

    def on_fill(self, side, symbol, quantity, price):
        # quiet-time entry bookkeeping — NOT for event-plan fills: those
        # shares belong to the plan (incl. restored core); handing them to the
        # quiet exit let its stop-loss dump GOOGL at the trough (Oct 23).
        oldq = self._entry_qty.get(symbol, 0)
        if side == "buy" and symbol in self._heartbeat:
            self._probe.pop(symbol, None)             # the probe filled: activity resumed
        if symbol in self.plans:
            pass
        elif side == "buy":
            old, _ = self._entry.get(symbol, (price, self.now()))
            newq = oldq + quantity
            self._entry[symbol] = ((old * oldq + price * quantity) / newq, self.now())
            self._entry_qty[symbol] = newq
        else:
            left = oldq - quantity
            if left > 0:
                self._entry_qty[symbol] = left
            else:
                self._entry.pop(symbol, None)
                self._entry_qty.pop(symbol, None)
        # event-plan bookkeeping
        p = self.plans.get(symbol)
        if not p:
            return
        p.log.append((self.now(), side, quantity, price))
        if side == "buy":
            back = min(quantity, p.core_sold - p.core_back)
            p.core_back += back
            quantity -= back
            if quantity > 0:
                cost = p.entry_px * p.held + price * quantity
                p.held += quantity
                p.entry_px = cost / p.held
        elif p.state in ("derisk", "wait"):
            p.core_sold += quantity
        else:
            p.held = max(0, p.held - quantity)

    # ── Decisions ──────────────────────────────────────────────────────────
    def on_tick(self, market, portfolio):
        self._n += 1
        for sym in market.symbols():
            mid = market.mid_price(sym)
            if _ok(mid) and _ok(market.best_bid(sym)) and _ok(market.best_ask(sym)):
                self._mids[sym] = mid
        if not self.books_ready:
            return None                               # positions / cash not known yet: no orders
        nw = _net_worth(portfolio, market)
        if self._start_cash is None:
            self._start_cash = portfolio.cash
            self._start_nw = nw
            self._base = {s: int(q) for s, q in portfolio.positions.items() if q}

        pnl = self.strategy_pnl(portfolio)
        self._peak_pnl = max(self._peak_pnl, pnl)
        halted = pnl < self._peak_pnl - KILL_SWITCH * self._start_nw
        if halted != self.halted:
            self.halted = halted
            logger.warning("KILL SWITCH %s: strategy P&L %+.2f (peak %+.2f)",
                           "ON" if halted else "off", pnl, self._peak_pnl)

        # 1) events first, most urgent plan wins; one order per tick
        best = None
        for sym, p in list(self.plans.items()):
            if not self.tradeable(sym):
                p.t0 += config.TICK_INTERVAL_SEC      # pause the plan's clock through the halt
                continue
            sig, urgency = self._step(p, market, portfolio, nw, halted or self.margin_called)
            if p.state == "done":
                self.plans.pop(sym, None)
            if sig is not None and (
                    self.now() - self._last_order.get(sig.symbol, -1e9) < EVENT_GAP_SEC):
                if p.state == "derisk":
                    pass                      # not sent: core_sent untouched
                sig = None
            if sig is not None and (best is None or urgency > best[0]):
                best = (urgency, sig, p)
        if best:
            _, sig, p = best
            if p.state == "derisk":
                p.core_sent += sig.quantity
            self._last_order[sig.symbol] = self.now()
            return sig

        # 2) quiet time: skip symbols that are in an active plan
        return self._quiet(market, portfolio)

    def books_synced(self) -> None:
        """The portfolio now holds the exchange's books: trade, and measure the
        kill switch from here (Oct 29: a mid-session join based it on the SDK's
        default cash and an empty book, so it read +$120k and tripped)."""
        self.books_ready = True
        self._start_cash = None
        self._base = {}
        self._peak_pnl = 0.0
        self.halted = False

    def strategy_pnl(self, portfolio) -> float:
        """P&L against holding the opening book: (cash - start cash) plus the
        shares we hold beyond (or short of) it, at the last two-sided mid.
        The granted inventory's own mark-to-market is not ours, so it is out."""
        pnl = portfolio.cash - (self._start_cash or 0.0)
        for sym in set(portfolio.positions) | set(self._base):
            extra = int(portfolio.positions.get(sym, 0)) - self._base.get(sym, 0)
            if extra and sym in self._mids:
                pnl += extra * self._mids[sym]
        return pnl

    def _quiet(self, market, portfolio):
        round_trip = 2 * self.taker
        # Exits: only positions WE opened here (and the ORCA allocation).
        # The granted core inventory is never touched: selling it costs a fee.
        for sym, qty in list(portfolio.positions.items()):
            if (qty <= 0 or sym in self.plans or not self._ready(sym) or not self.tradeable(sym)
                    or self.now() - self._last_exit.get(sym, -1e9) < EXIT_GAP_SEC):
                continue
            if sym == IPO_SYMBOL:
                base = self._ipo_px or market.best_bid(sym) or 0.0
                self._entry.setdefault(sym, (base, self.now()))
                if self._ipo_px:
                    self._entry[sym] = (self._ipo_px, self._entry[sym][1])
            if sym not in self._entry:
                continue
            bid, ask = market.best_bid(sym), market.best_ask(sym)
            entry_px, entry_t = self._entry[sym]
            if not _ok(bid) or not _ok(entry_px):
                continue
            ret = bid / entry_px - 1
            if sym in self._heartbeat:                       # 1-share probe
                if self.now() - entry_t >= HEARTBEAT_HOLD_SEC:
                    # Send the exit ONCE, at the bid: an IOC only fills if it
                    # crosses. Re-sending stacked sells on Oct 23.
                    self._heartbeat.discard(sym)
                    self._entry.pop(sym, None)
                    self._entry_qty.pop(sym, None)
                    self._last_exit[sym] = self.now()
                    return self._out(sym, "sell", min(qty, 1), bid)
                continue
            held = self.now() - entry_t
            if (ret >= round_trip + 0.002 or ret <= -STOP_LOSS
                    or (held >= MAX_HOLD_SEC and ret >= round_trip)
                    or held >= MAX_HOLD_SEC * 5):
                mine = qty if sym == IPO_SYMBOL else self._entry_qty.get(sym, 0)
                sell = min(qty, mine)
                if sell <= 0:
                    continue
                if portfolio.can_sell(sym, sell):
                    self._last_exit[sym] = self.now()
                    return self._out(sym, "sell", sell, bid)

        # Post-resume probe: 1 share at the ask, sold by the heartbeat exit above.
        # Waits for the symbol's event plan to finish (its fills are the plan's).
        for sym, left in list(self._probe.items()):
            if sym in self.plans or not self.tradeable(sym) or not self._ready(sym):
                continue
            bid, ask = market.best_bid(sym), market.best_ask(sym)
            pos = int(portfolio.positions.get(sym, 0))
            if left <= 0 or pos + 1 > self.position_cap():
                self._probe.pop(sym, None)
                continue
            if _ok(bid) and _ok(ask) and portfolio.can_buy(sym, 1, ask):
                self._probe[sym] = left - 1
                self._heartbeat.add(sym)
                logger.info("RESUME PROBE %s (try %d)", sym, PROBE_TRIES - left + 1)
                return self._out(sym, "buy", 1, ask)

        # Heartbeat: a single 1-share buy at the ask of the tightest book
        # (IOC: at the bid it would be cancelled unfilled).
        if self.now() >= HEARTBEAT_SEC and not self._heartbeat_sent:
            best = None
            for sym in market.symbols():
                bid, ask = market.best_bid(sym), market.best_ask(sym)
                if (sym == IPO_SYMBOL or sym in self.plans or not self.tradeable(sym)
                        or not (_ok(bid) and _ok(ask))):
                    continue
                spread = (ask - bid) / bid
                if best is None or spread < best[0]:
                    best = (spread, sym, ask)
            if best and portfolio.can_buy(best[1], 1, best[2]):
                self._heartbeat_sent = True
                self._heartbeat.add(best[1])
                return self._out(best[1], "buy", 1, best[2])

        # Dip buys: expected reversion must beat the round-trip fee.
        if not QUIET_DIP_BUYS:
            return None
        need = FEE_MARGIN * round_trip
        floor = self._start_cash * CASH_RESERVE
        best, best_dip = None, need
        for sym in market.symbols():
            if (sym == IPO_SYMBOL or sym in self.plans or sym in self._heartbeat
                    or not self._ready(sym) or not self.tradeable(sym)
                    or self.now() - self._last_entry.get(sym, -1e9) < ENTRY_GAP_SEC):
                continue
            hist = market.prices(sym)
            mid, bid = market.mid_price(sym), market.best_bid(sym)
            if len(hist) < WINDOW or not _ok(mid) or not _ok(bid):
                continue
            if portfolio.positions.get(sym, 0) + ORDER_QTY > MAX_POSITION:
                continue
            if portfolio.cash - bid * ORDER_QTY * 1.01 < floor:
                continue
            dip = 1 - mid / (sum(hist[-WINDOW:]) / WINDOW)
            if dip > best_dip:
                best, best_dip = (sym, bid), dip
        if best and portfolio.can_buy(best[0], ORDER_QTY, best[1]):
            self._last_entry[best[0]] = self.now()
            return self._out(best[0], "buy", ORDER_QTY, best[1])
        return None

    # ── the teacher's state machine (logical clock) ────────────────────────
    def _step(self, p: Plan, market, portfolio, nw, halted):
        sym = p.symbol
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        bid, ask = (bid if _ok(bid) else None), (ask if _ok(ask) else None)
        mid = market.mid_price(sym) if (bid and ask) else self._mids.get(sym)
        if not (bid or ask) or not mid:
            return None, 0.0
        age = self.now() - p.t0
        pos = int(portfolio.positions.get(sym, 0))

        if p.mode == "ride":
            if p.state == "enter":
                if not p.target_qty:
                    p.target_qty = self._size(ask or mid, nw, pos)
                limit = p.pre * (1 + ENTRY_SLIPPAGE * p.pct)
                want = p.target_qty - p.held
                if halted or want <= 0 or age > p.ramp_s * 0.5 or (ask and ask > limit):
                    p.state = "hold" if p.held else "done"
                    return None, 0.0
                if not ask:
                    return None, 0.0
                qty = min(want, MAX_CHUNK, _depth(market, sym, "asks", limit))
                if qty <= 0 or not portfolio.can_buy(sym, qty, limit):
                    return None, 0.0
                return Signal(symbol=sym, side="buy", quantity=qty,
                              price=round(limit, 2)), 3.0
            if p.state == "hold":
                take = p.pre * (1 + RIDE_TAKE * p.overshoot * p.pct)
                stop = p.entry_px * (1 - abs(p.pct) / 2) if p.entry_px else 0.0
                if p.held <= 0:
                    p.state = "done"
                    return None, 0.0
                paid = self._covers_fees(p.entry_px, bid)
                if bid and ((mid >= take and paid) or mid <= stop
                            or (age > p.ramp_s * RIDE_TIME_STOP and paid)
                            or age > p.ramp_s * RIDE_TIME_STOP * 3):
                    return self._exit(p, bid, pos), 5.0
            return None, 0.0

        # fade
        if p.core0 < 0:
            p.core0 = max(0, pos)
        if p.state == "derisk":
            left = p.core0 - p.core_sent
            floor_px = p.pre * (1 + 0.5 * p.pct)
            qty = min(left, MAX_CHUNK, _depth(market, sym, "bids", floor_px)) if bid else 0
            qty = min(qty, pos)
            if halted:                                # no new risk: keep the core we still hold
                p.state = "wait"
                return None, 0.0
            if qty > 0 and age < p.ramp_s * 0.5:
                return Signal(symbol=sym, side="sell", quantity=qty,
                              price=round(floor_px, 2)), 4.0
            if left <= 0 or age >= p.ramp_s * 0.5:
                p.state = "wait"
            return None, 0.0

        owed = p.core_sold - p.core_back
        trough = p.pre * (1 + p.overshoot * p.pct)
        if p.state == "wait":
            if age >= p.ramp_s or mid <= trough * 1.002:
                p.state = "enter"
                p.target_qty = (0 if (halted or not p.extra_ok)
                                else self._size(ask or mid, nw, pos))
            return None, 0.0
        if p.state == "enter":
            limit = p.pre * (1 + p.pct)
            want = owed + p.target_qty - p.held
            if want <= 0 or age > p.ramp_s * 2:
                p.state = "hold" if p.held else "restore"
                return None, 0.0
            qty = min(want, MAX_CHUNK, _depth(market, sym, "asks", limit))
            if not ask or ask > limit or qty <= 0 or not portfolio.can_buy(sym, qty, limit):
                return None, 0.0
            return Signal(symbol=sym, side="buy", quantity=qty, price=round(limit, 2)), \
                2.0 + (p.pre - ask) / p.pre
        if p.state == "hold":
            if p.held <= 0:
                p.state = "restore"
                return None, 0.0
            stop = p.entry_px * (1 - FADE_STOP)
            paid = self._covers_fees(p.entry_px, bid)
            if bid and ((mid >= p.pre and paid) or mid <= stop
                        or (age > p.ramp_s * FADE_TIME_STOP and paid)
                        or age > p.ramp_s * FADE_TIME_STOP * 3):
                return self._exit(p, bid, pos), 5.0
            return None, 0.0
        if p.state == "restore":
            return self._restore(p, market, portfolio, owed)
        return None, 0.0

    def _restore(self, p, market, portfolio, owed):
        ask = market.best_ask(p.symbol)
        if owed <= 0 or not _ok(ask):
            if owed <= 0:
                p.state = "done"
            return None, 0.0
        px = ask * 1.003
        qty = min(owed, MAX_CHUNK, _depth(market, p.symbol, "asks", px))
        if qty <= 0 or not portfolio.can_buy(p.symbol, qty, px):
            return None, 0.0
        return Signal(symbol=p.symbol, side="buy", quantity=qty, price=round(px, 2)), 1.0

    # ── helpers ────────────────────────────────────────────────────────────
    def position_cap(self) -> int:
        """Hard per-symbol cap for this seat: an even share of the team's
        limit (the venue sums every seat of the team), at most SEAT_MAX_SHARES."""
        return min(SEAT_MAX_SHARES, self.position_limit // max(1, TEAM_SEATS))

    def _size(self, px, nw, pos):
        by_risk = int(RISK_FRACTION * nw / px) if px > 0 else 0
        return max(0, min(MAX_SHARES, self.position_cap() - max(pos, 0), by_risk))

    def _exit(self, p, bid, pos):
        qty = min(p.held, max(pos, 0), MAX_CHUNK)
        if qty <= 0:
            p.state = "done"
            return None
        return Signal(symbol=p.symbol, side="sell", quantity=qty,
                      price=round(bid * 0.995, 2))

    def _covers_fees(self, entry_px, bid):
        """Selling here must beat the buy price by the round-trip fee."""
        return bool(entry_px and bid and bid >= entry_px * (1 + 2 * self.taker))

    def _ready(self, sym):
        return self.now() - self._last_order.get(sym, -1e9) >= COOLDOWN_SEC

    def _out(self, sym, side, qty, px):
        self._last_order[sym] = self.now()
        logger.info("ORDER %s %d %s @ %.2f", side, qty, sym, px)
        return Signal(symbol=sym, side=side, quantity=qty, price=round(px, 2))


def _depth(market, sym, side, limit):
    levels = (getattr(market, "_books", {}).get(sym) or {}).get(side) or []
    ok = (lambda p: p <= limit) if side == "asks" else (lambda p: p >= limit)
    return int(sum(q for p, q in levels if ok(p)))


def _net_worth(portfolio, market):
    try:
        nw = portfolio.net_worth(market)
    except TypeError:
        nw = portfolio.net_worth()
    return float(nw) if nw and not math.isnan(nw) else float(getattr(portfolio, "cash", 0.0))


def _ok(x):
    return x is not None and not math.isnan(x) and x > 0


# ── Plumbing ────────────────────────────────────────────────────────────────
BACKOFF_MIN_S, BACKOFF_MAX_S = 1.0, 30.0   # reconnect waits 1, 2, 4 … 30 s, x jitter
STABLE_S = 30.0                            # a connection that lived 30 s resets the backoff
MAX_REJECTS = 8                            # non-halt rejects in REJECT_WINDOW_S: pause sending
REJECT_WINDOW_S = 60.0
HALT_REJECTS = ("SYMBOL_HALTED", "MARKET_HALTED")
PENDING_TTL_S = 10.0   # an unconfirmed order's quantity stays reserved this long (Oct 29: fills lagged 3 s)
BOOKS_EVERY_S = 30.0                       # log the books (and the exchange check) this often
ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC = 5.0, 1e-4   # cash gap per row taken as interest/carry
AUCTION_EVENTS = ("SESSION_PREOPEN", "SESSION_PRECLOSE", "AUCTION_INDICATIVE")
WIRE = TypeAdapter(AnyExchangeMessage)
TAPE_FLUSH_S = 5.0                         # a crash loses at most this much of the tape


class Tape:
    """Append-only session recording: {"ts", "msg"} per inbound frame, plus
    {"ts", "out": true, "msg"} per order we send. ts is the wall clock at
    receipt, which is what a replay uses as tape time."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = open(path, "a", encoding="utf-8")
        self._flushed = time.monotonic()

    @classmethod
    def open_default(cls, team_id: str) -> "Tape | None":
        if os.environ.get("TAPE", "1") == "0":
            return None
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return cls(Path(os.environ.get("TAPE_DIR", "sessions")) / f"live_{team_id}_{stamp}.jsonl")

    def frame(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if "\n" in raw:                               # keep one record per line
            raw = json.dumps(json.loads(raw), separators=(",", ":"))
        self._write(f'{{"ts": {time.time():.3f}, "msg": {raw}}}\n')

    def order(self, order: PlaceOrder) -> None:
        self._write(f'{{"ts": {time.time():.3f}, "out": true, "msg": {order.model_dump_json()}}}\n')

    def _write(self, line: str) -> None:
        self._fh.write(line)
        if time.monotonic() - self._flushed >= TAPE_FLUSH_S:
            self.flush()

    def flush(self) -> None:
        self._fh.flush()
        self._flushed = time.monotonic()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._fh.close()


def next_backoff(delay: float) -> float:
    """Exponential backoff, capped."""
    return min(delay * 2, BACKOFF_MAX_S)


class W5Bot(_AdaptedTraderBot):
    """SDK plumbing plus our own books, reconciliation, backoff and IOC orders."""

    def __init__(self, owner: Week5Trader) -> None:
        super().__init__(owner)
        owner.books_ready = False    # no orders until _sync() has the exchange's books
        self.ledger = Ledger()
        self.rejects = 0
        self._recent_rejects: deque[float] = deque()   # wall times of non-halt rejects
        self._last_symbol: str | None = None          # symbol of the last order sent
        self._pending: dict[tuple[str, str], list[list]] = {}   # (symbol, side) -> [[sent_at, qty_left]]
        self.connects = 0
        self.auction = False
        self._resync = True          # next exchange snapshot: adopt its books
        self._closing = False        # next leaderboard row after the close: reconcile
        self._last_row: dict | None = None
        self._ipo_offer: dict[str, float] = {}
        self._inferred_cash = 0.0
        self._entry_from_board: set[str] = set()
        self.tape: Tape | None = None   # opened by run(), so offline tests write nothing

    # ── connection ──────────────────────────────────────────────────────
    async def run(self) -> None:
        """Connect and trade; on any drop, reconnect with backoff + jitter."""
        _print_startup()
        self.tape = Tape.open_default(config.TEAM_ID)
        if self.tape:
            logger.info("TAPE recording to %s", self.tape.path)
        try:
            await self._run_forever()
        finally:
            if self.tape:
                self.tape.close()

    async def _run_forever(self) -> None:
        delay = BACKOFF_MIN_S
        while True:
            up_since = time.monotonic()
            try:
                await self.connect()
                self.connects += 1
                logger.info("CONNECT #%d as %s", self.connects, config.TEAM_ID)
                self._session_open = False
                self.market = type(self.market)()        # stale book: rebuild from snapshots
                self._resync = True
                self._owner.books_ready = False
                tasks = [asyncio.create_task(self.trading_loop()),
                         asyncio.create_task(self._books_loop())]
                try:
                    await self.listen()
                finally:
                    for t in tasks:
                        t.cancel()
                    for t in tasks:
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
                logger.warning("DISCONNECT: exchange closed the connection")
            except websockets.exceptions.ConnectionClosed as exc:
                logger.warning("DISCONNECT: %s", exc)
            except OSError as exc:
                logger.warning("DISCONNECT: cannot reach exchange (%s)", exc)
            except Exception:
                logger.exception("DISCONNECT: unexpected error")
            finally:
                if self.tape:
                    self.tape.flush()
                if self._ws:
                    with contextlib.suppress(Exception):
                        await self._ws.close()
            if time.monotonic() - up_since > STABLE_S:
                delay = BACKOFF_MIN_S
            wait = delay * random.uniform(0.5, 1.0)
            logger.warning("RECONNECT in %.1fs", wait)
            await asyncio.sleep(wait)
            delay = next_backoff(delay)

    async def listen(self) -> None:
        """Typed dispatch: every frame goes through the discriminated union."""
        async for raw in self._ws:
            try:
                msg = WIRE.validate_json(raw)
            except ValidationError as exc:
                if exc.errors()[0]["type"] != "union_tag_invalid":
                    logger.warning("Malformed frame dropped: %s", exc.errors()[0].get("msg"))
                    continue
                if self.tape:                            # a type we don't parse: still tape it
                    self.tape.frame(raw)
                continue
            if self.tape:
                self.tape.frame(raw)
            if isinstance(msg, BookSnapshot):
                self.market.update_book(msg)
            elif isinstance(msg, TradeExecution):
                self.market.update_trade(msg)
                self._on_trade(msg)
            elif isinstance(msg, PortfolioUpdate):
                self.portfolio.apply_server_update(msg)
                self._on_portfolio(msg)
            elif isinstance(msg, OrderAck):
                if msg.team_id == config.TEAM_ID:
                    logger.info("ACK %s %s %d %s @ %.2f", msg.order_id[:8], msg.side,
                                msg.quantity, msg.symbol, msg.price)
            elif isinstance(msg, ErrorMsg):
                self._on_reject(msg)
            elif isinstance(msg, SessionEvent):
                await self._on_session_event(msg)
            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)

    # ── books ───────────────────────────────────────────────────────────
    def _marks(self) -> dict[str, float]:
        return dict(self._owner._mids)

    def _on_trade(self, msg: TradeExecution) -> None:
        """Our fill: strategy first, then the ledger, then patch the SDK portfolio
        (its PortfolioUpdate lags; a stale position could turn a sell into a short)."""
        me = config.TEAM_ID
        if me not in (msg.buyer_id, msg.seller_id):
            return
        side = "buy" if msg.buyer_id == me else "sell"
        self._release(msg.symbol, side, msg.quantity)
        self._owner.on_fill(side, msg.symbol, msg.quantity, msg.price)
        fee = (msg.fee if msg.taker_id == me
               else -msg.maker_rebate if msg.maker_id == me else 0.0)
        self.ledger.apply_fill(side, msg.symbol, msg.quantity, msg.price, fee)
        d = msg.quantity if side == "buy" else -msg.quantity
        self.portfolio.positions[msg.symbol] = self.portfolio.positions.get(msg.symbol, 0) + d
        self.portfolio.cash -= d * msg.price + fee
        logger.info("FILL %s %d %s @ %.2f (fee %.2f) → %s", side, msg.quantity, msg.symbol,
                    msg.price, fee, self.ledger.position_line(msg.symbol, self._marks()))

    def _book_non_trade(self, positions: dict[str, int]) -> None:
        """Position changes with no fill: IPO allocation at the offer, else a grant."""
        for sym in sorted(set(positions) | set(self.ledger.positions)):
            moved = positions.get(sym, 0) - self.ledger.positions.get(sym, 0)
            if not moved:
                continue
            if moved > 0 and sym in self._ipo_offer:
                self.ledger.apply_allocation(sym, moved, self._ipo_offer.pop(sym))
                logger.info("IPO ALLOCATED %d %s @ %.2f", moved, sym,
                            self.ledger.avg_entry[sym])
            elif moved > 0 and not self._session_open:
                self.ledger.apply_grant(sym, moved, self._marks().get(sym, 0.0))
                self._entry_from_board.add(sym)
                logger.info("GRANT %d %s", moved, sym)
            else:
                logger.warning("UNEXPLAINED position change %s %+d — adopting the exchange's",
                               sym, moved)
                self._sync("unexplained change", {"cash": self.portfolio.cash,
                                                  "positions": positions,
                                                  "realized_pnl": self.portfolio.realized_pnl})
                return

    def _on_portfolio(self, msg: PortfolioUpdate) -> None:
        state = {"cash": msg.cash, "positions": dict(msg.positions),
                 "realized_pnl": msg.realized_pnl,
                 "fees": msg.total_fees_paid - msg.total_rebates_earned}
        if self._resync:
            self._sync("PortfolioUpdate", state)
        else:
            self._book_non_trade(state["positions"])

    @staticmethod
    def row_state(row: dict) -> dict:
        """The exchange's books from our leaderboard row (the dashboard's numbers)."""
        return {"cash": float(row.get("cash", 0.0)),
                "positions": dict(row.get("positions") or {}),
                "realized_pnl": float(row.get("realized_pnl", 0.0)),
                "avg_cost": dict(row.get("avg_cost") or {}),
                "fees": float(row.get("total_fees_paid", 0.0))
                - float(row.get("total_rebates_earned", 0.0))}

    def _on_leaderboard(self, msg: Leaderboard) -> None:
        super()._on_leaderboard(msg)                    # the SDK's "Tick … rank … net_worth" line
        row = next((r for board in (msg.traders, msg.brokers) for r in board
                    if r.get("team_id") == config.TEAM_ID), None)
        if row is None:
            return
        self._last_row = row
        state = self.row_state(row)
        if self._resync:
            self._sync("leaderboard", state)
            return
        for sym in list(self._entry_from_board):        # grants: the exchange's entry wins
            if state["avg_cost"].get(sym) is not None:
                self.ledger.avg_entry[sym] = state["avg_cost"][sym]
                self._entry_from_board.discard(sym)
        gap = state["cash"] - self.ledger.cash          # interest / carry has no message
        if gap and abs(gap) <= max(ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC * abs(self.ledger.cash)):
            self._inferred_cash += gap
            self.ledger.accrue(gap)
        if self._closing:
            self._closing = False
            self.reconcile_close(row)

    def _sync(self, source: str, state: dict) -> None:
        """Adopt the exchange's books after a (re)connect; log what differed."""
        diffs = self.ledger.sync_from(marks=self._marks(), **state)
        self._resync = False
        # The SDK portfolio only hears from the exchange on a PortfolioUpdate,
        # which can come a minute after a mid-session join (or after our first
        # fill); until then it holds defaults. cap_order() reads it, so adopt
        # the exchange's numbers into it now.
        self.portfolio.cash = float(state["cash"])
        self.portfolio.positions = {s: int(q) for s, q in state["positions"].items() if q}
        self.portfolio.realized_pnl = float(state.get("realized_pnl", 0.0))
        self._owner.books_synced()
        logger.info("RESYNC from %s — %s", source,
                    f"adopted {len(diffs)} difference(s): {diffs}" if diffs
                    else "books already agree")

    def reconcile_close(self, row: dict) -> list[str]:
        """Our books vs the exchange at the close. Empty list = they match."""
        state = self.row_state(row)
        diffs = self.ledger.reconcile(**state)
        by_sym = row.get("unrealized_by_sym") or {}
        marks = {s: state["avg_cost"][s] + float(by_sym[s]) / q
                 for s, q in state["positions"].items()
                 if q and s in by_sym and s in state["avg_cost"]}
        if row.get("unrealized_pnl") is not None and set(marks) >= set(self.ledger.positions):
            ours = self.ledger.unrealized_pnl(marks)
            if abs(ours - float(row["unrealized_pnl"])) > 1.0:
                diffs.append(f"unrealized: ours {ours:+.2f} vs exchange "
                             f"{float(row['unrealized_pnl']):+.2f}")
        else:
            logger.info("RECONCILE: no per-symbol marks in the row — unrealized not checked")
        if diffs:
            logger.warning("RECONCILE at close — MISMATCH: %s", diffs)
        else:
            logger.info("RECONCILE at close — OK (inferred cash adjustments %+.2f)",
                        self._inferred_cash)
        logger.info("SESSION SUMMARY connects=%d rejects=%d · %s", self.connects,
                    self.rejects, self.ledger.summary(self._marks()))
        return diffs

    async def _books_loop(self) -> None:
        while True:
            await asyncio.sleep(BOOKS_EVERY_S)
            check = ("no leaderboard row yet" if self._last_row is None else
                     "; ".join(self.ledger.reconcile(**self.row_state(self._last_row)))
                     or "books match the exchange")
            logger.info("BOOKS · %s\n%s", check, self.ledger.table(self._marks()))

    # ── orders and session ──────────────────────────────────────────────
    def _on_reject(self, msg: ErrorMsg) -> None:
        """A halt reject marks the symbol halted and is not held against us;
        anything else counts toward the MAX_REJECTS-per-window pause."""
        if msg.code in HALT_REJECTS:
            m = re.search(r"Resume in (\d+(?:\.\d+)?)s", msg.message or "")
            sym = None if msg.code == "MARKET_HALTED" else self._last_symbol
            self._owner.halt(sym, float(m.group(1)) if m else None)
            logger.warning("REJECT [%s] %s — waiting for the resume", msg.code, msg.message)
            return
        self.rejects += 1
        self._recent_rejects.append(time.monotonic())
        logger.warning("REJECT #%d [%s] %s", self.rejects, msg.code, msg.message)
        if msg.code == "LIQUIDATED":
            logger.error("LIQUIDATED — the exchange has barred this account")

    def _rejects_paused(self) -> bool:
        cutoff = time.monotonic() - REJECT_WINDOW_S
        while self._recent_rejects and self._recent_rejects[0] < cutoff:
            self._recent_rejects.popleft()
        return len(self._recent_rejects) >= MAX_REJECTS

    def pending(self, symbol: str, side: str) -> int:
        """Quantity sent on this side but not yet confirmed by a fill."""
        cutoff = time.monotonic() - PENDING_TTL_S
        live = [e for e in self._pending.get((symbol, side), []) if e[0] >= cutoff and e[1] > 0]
        self._pending[(symbol, side)] = live
        return sum(e[1] for e in live)

    def _release(self, symbol: str, side: str, qty: int) -> None:
        for e in self._pending.get((symbol, side), []):
            take = min(qty, e[1])
            e[1] -= take
            qty -= take
            if qty <= 0:
                break

    def cap_order(self, side: str, symbol: str, qty: int, price: float) -> int:
        """The hard limits, whatever the strategy asked for: long-only sells,
        position <= position_cap(), and buys paid from cash above CASH_FLOOR
        (no margin loan, so nothing for a margin call to liquidate). Orders
        still in flight count as done, so a slow fill can't oversell (Oct 29:
        6 NFLX sells in 3 s on a stale position left us short 68)."""
        pos = int(self.portfolio.positions.get(symbol, 0))
        if side == "sell":
            return max(0, min(qty, pos - self.pending(symbol, "sell")))
        pos = max(0, pos)
        qty = min(qty, self._owner.position_cap() - pos - self.pending(symbol, "buy"))
        per_share = price * (1 + self._owner.taker + 0.001)
        spendable = self.portfolio.cash - CASH_FLOOR
        return max(0, min(qty, int(spendable // per_share) if per_share > 0 else 0))

    async def _place_order(self, signal: Signal) -> None:
        """IOC limit order (nothing rests), never during an auction or a halt,
        never while rejects are piling up, and always inside cap_order()."""
        if self.auction or self._rejects_paused() or not self._owner.tradeable(signal.symbol):
            return
        if not (signal.price > 0):
            return
        qty = self.cap_order(signal.side, signal.symbol, int(signal.quantity), signal.price)
        if qty <= 0:
            return
        if signal.side == "buy" and self._owner.margin_called:
            return
        self._last_symbol = signal.symbol
        self._pending.setdefault((signal.symbol, signal.side), []).append([time.monotonic(), qty])
        order = PlaceOrder(team_id=config.TEAM_ID, symbol=signal.symbol,
                           side=signal.side, order_type="ioc",
                           price=signal.price, quantity=qty)
        if self.tape:
            self.tape.order(order)
        await self._send(order)

    async def _on_session_event(self, msg: SessionEvent) -> None:
        d = msg.data or {}
        if msg.event in AUCTION_EVENTS:
            self.auction = True
        elif msg.event in ("SESSION_OPEN", "SESSION_CLOSED", "AUCTION_RESULT"):
            self.auction = False
        if msg.event == "SESSION_OPEN":
            limit = (d.get("scenario") or {}).get("position_limit")
            if limit:
                self._owner.position_limit = int(limit)
            logger.info("POSITION LIMIT %d per symbol (we cap at %d)",
                        self._owner.position_limit, self._owner.position_cap())
        elif msg.event == "LIQUIDATION":
            logger.error("LIQUIDATION event: %s", msg.message)
        if msg.event == "IPO_PRICED" and d.get("symbol") and d.get("offer_price"):
            self._ipo_offer[d["symbol"]] = float(d["offer_price"])
        elif msg.event == "DIVIDEND" and d.get("symbol"):
            self.ledger.apply_dividend(d["symbol"], float(d.get("amount_per_share", 0.0)))
        elif msg.event == "SESSION_CLOSED":
            self._closing = True
        await super()._on_session_event(msg)

    async def flatten_all_positions(self) -> None:
        """Disabled: the stock market-order flatten cost ~$820 of spread on Oct 23."""
        logger.info("SESSION_CLOSED: keeping positions (no market flatten)")


def _run(trader: Week5Trader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    asyncio.run(W5Bot(trader).run())


if __name__ == "__main__":
    try:
        _run(Week5Trader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
