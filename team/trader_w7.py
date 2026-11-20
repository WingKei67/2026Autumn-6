"""Week 7 trader — week 6's bot, redesigned for the season SCORE (per-block,
risk-adjusted team net worth: mean excess return / vol, drawdown-penalised),
plus the Nov 6 post-mortem fixes:
  * event gate = round-trip fees + EDGE_BUFFER (was 3 x fees: at 40 bps every
    Nov 6 event was skipped, MSFT +3.07 % and the econ -2.25 % among them)
  * FLAT_CORE: sell the granted inventory into cash (cash earns the score's
    risk-free rate; stock carries the market and earns nothing), in open play
    before the block where it can, in small tight-spread chunks
  * probes: no re-send while the first is in flight (6 s acks on Nov 6), the
    exit retries a step lower when an IOC at the bid misses a falling book
  * IPO exits only for THIS block's allocation (Nov 6 sold the ORCA grant)
  * on_tick latency p50 / p95 / p99 logged (Lab 6) against the tick budget
Week 6 on week 4's shock-switch, on plumbing that keeps its own books.

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_w7

Strategy (from week02_alpha_bot.py): a CALENDAR_EVENT announces the move
(data["pct"], ["ramp_ticks"], ["overshoot"]) the moment it fires.
    pct > 0  RIDE  buy now, sell into the overshoot peak
    pct < 0  FADE  sell what we hold now, buy the overshoot trough once the
                   ramp is done, sell the rebound, restore the core inventory
A leg trades only if its designed edge beats round-trip fees + EDGE_BUFFER,
and a position we opened is sold only above entry + fees (stops excepted).
Shorts only inside a fade (FADE_SHORT): the derisk sells the core plus up to
_short_size() shares more (half a long entry's size, all shorts <= 25 % of net worth), and the plan's trough buy / restore buys every one
back (a restore runs at most ~2 ramps after the event, so no short outlives its
plan). Every other sell never exceeds holdings. Quiet-time dip buys are off (they
lost their fees live on Oct 23); one 1-share heartbeat round trip after the
open, crossing both ways (an IOC resting at the bid can never fill).
Week 5 risk (breakers, liquidation): a symbol under TRADING_HALT / MARKET_HALT
gets no orders and its event plan's clock is paused until TRADING_RESUMED /
MARKET_RESUMED (or the announced duration runs out); halt rejects do not count
toward MAX_REJECTS. After a resume we send a 1-share probe round trip on the
symbol (once its event plan is done), so the tape shows activity resuming. Hard limits in W7Bot._place_order: every
seat (the course's two seat limits, granted core included, long and short
both counted) holds at most SEAT_GROSS_USD = $150k of gross exposure
(|shares| x mark summed over all symbols) and at most SEAT_GROSS_SHARES = 1000
shares (|shares| summed over all symbols); a position never past our seat's share of the venue's TEAM
share limit, position_limit / TEAM_SEATS (the venue counts all four seats
together); and a buy never spends below CASH_FLOOR (no margin loan, so no
margin call or liquidation).
Week 6 (the Oct 29 post-mortem): on a breaker scenario a fade of >= 5 % skips
the pre-halt derisk (the velocity halt fires before the derisk floor) and only
buys the trough after the resume; live plans are saved every second and
reloaded after a restart; a watchdog reconnects when the exchange goes quiet;
a negative position outside a fade plan is reported; the startup log names
the exact code that is running.
Kill switch: on the strategy's P&L against just holding the opening book, not
on net worth, so a market-wide move in the granted inventory cannot trip it;
when tripped it stops new risk (entries, derisk sells), not buybacks of core.

Plumbing (W7Bot), per the Phase 1 brief:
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
import hashlib
import json
import subprocess
import logging
import math
import os
import random
import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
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
    IPOSubscribe,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config
from trader.trader import _console, _print_startup

from arena import Signal, Trader
from arena.trader import _AdaptedTraderBot
from team.ledger import Ledger

logger = logging.getLogger(__name__)

# ── IPO (ORCA: range $24-28, 4,000 shares) ──────────────────────────────────
IPO_SYMBOLS_KNOWN = ("ORCA",)   # IPO'd before this week; a new deal (Week 6: VLTA) joins from its events
IPO_RISK_FRACTION = 0.10        # at most this share of net worth in one deal, at the top of the range
IPO_DEFAULT_QTY = 100           # before the first tick has told us our cash and net worth
IPO_MAX_QTY = 50                # Nov 6: a small indication at the BOTTOM of the range — meets the
                                # bid requirement, and the exit (+0.8 % take) cannot earn the pop anyway

# ── Event machinery (teacher's parameters) ──────────────────────────────────
VENUE_TICK_SEC = 1.0
VENUE_POSITION_CAP = 400       # until SESSION_OPEN tells us the scenario's position_limit
TEAM_SEATS = int(os.environ.get("TEAM_SEATS", "4"))                 # the limit is per team: split it
SEAT_GROSS_USD = float(os.environ.get("SEAT_GROSS_USD", "150000"))   # course rule: <= $150k per seat, |shares| x mark
SEAT_GROSS_SHARES = int(os.environ.get("SEAT_GROSS_SHARES", "1000"))  # course rule: <= 1000 shares per seat, all symbols, long + short
CASH_FLOOR = 1_000.0           # a buy never spends cash below this: no margin loan, ever
HALT_RETRY_SEC = 10.0          # a halt we only learned from a reject: retry after this
BREAKER_PCT = 0.05             # the venue's velocity halt: a 5 % move in 60 s halts the symbol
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
EDGE_OVER_COST = 1.0     # w6: 3.0 — scaled the slippage buffer with the fee, so 40 bps skipped everything
EDGE_BUFFER = 0.006      # w7: edge must beat round-trip fees x EDGE_OVER_COST + this (slippage)
FLAT_AFTER_SEC = 30.0    # FLAT_CORE: start unwinding the granted inventory this long after the books sync
FLAT_CHUNK = 20
FLAT_MAX_SPREAD = 0.002  # ... only at a spread this tight (no hurry: there is no deadline)
PROBE_RETRY_SEC = 10.0   # a probe IOC still unacknowledged after this is retried (Nov 6: 6 s acks)
HB_EXIT_TRIES = 3        # a probe's exit IOC that misses is re-sent this often, a step lower each time
HB_EXIT_STEP = 0.002
LATENCY_LOG_SEC = 60.0   # log on_tick p50 / p95 / p99 this often (logical seconds)
TICK_BUDGET_US = 100_000  # the loop interval: an on_tick slower than this trades on stale prices
# Week 7 flashes: a 1.5-2.5 % jump on one symbol that walks back within ~2 ticks,
# announced by a FLASH session event (data: symbol, pct, revert_ticks, tick). Graded:
# an order on that symbol within 5 s for >= 1/4 of flashes. We fade it: an IOC
# against the jump, limited to prices still FLASH_LIMIT_FRAC of the jump away
# from the pre-flash reference (an EWMA of the mid: O(1) per tick, Lab 6), then
# buy / sell back once the price is home or after FLASH_HOLD_SEC.
FLASH_QTY_MAX = 20
FLASH_RISK = 0.03        # at most this fraction of net worth per flash
FLASH_LIMIT_FRAC = 0.4
FLASH_FILL_WAIT_SEC = 1.5    # 200 ms each way + queueing: then the entry has filled or not
FLASH_HOLD_SEC = 4.0
FLASH_EXIT_SLIP = 0.003
FLASH_KEEP_SEC = 30.0        # a finished flash still owns late fills this long
EWMA_HALFLIFE_SEC = 5.0
# Week 7 message quota: 8 order/cancel messages per tick per TEAM and venue (5
# seats share it), rejections < 5 % graded. Our seat's own token bucket:
ORDER_RATE_PER_SEC = float(os.environ.get("ORDER_RATE_PER_SEC", "1.0"))
ORDER_BURST = 2.0
QUOTA_REJECTS = ("RATE_LIMITED", "QUOTA_EXCEEDED", "MESSAGE_QUOTA", "THROTTLED")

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
COVER_AFTER_SEC = 60.0   # a short no plan owns (Oct 29's NFLX -63): start buying it back after the open settles
COVER_BY_SEC = 900.0     # ... and be flat before t950's market-wide event (direction unknown)
COVER_CHUNK = 20
COVER_MAX_SPREAD = 0.002  # before COVER_BY_SEC, buy only when the spread is this tight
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
    short_qty: int = 0        # fade: shares the derisk may sell beyond the core (bought back like it)
    core_sent: int = 0
    core_sold: int = 0
    core_back: int = 0
    extra_ok: bool = True
    log: list = field(default_factory=list)


class Week7Trader(Trader):
    # Fade knobs (class attributes, so a replay can try variants by subclassing).
    # The defaults are week 5's behaviour.
    DERISK_AT = 0.5            # fade: sell the core no lower than pre x (1 + DERISK_AT x pct)
    SKIP_DERISK_ABOVE = BREAKER_PCT   # fade on a breaker scenario: |pct| >= this -> no pre-halt derisk
                                      # (Oct 29 replay: AMD -8.3 % +$424; weeks 2-4 have no breakers -> unchanged)
    MIN_EVENT_PCT = 0.0        # ignore events smaller than this |pct|
    FADE_SHORT = True          # fade: also sell short beyond the core, covered by the plan's buybacks
    FLAT_CORE = os.environ.get("FLAT_CORE", "0") == "1"   # off: the house venue charges 200 bp taker (Nov 13); FLAT_CORE=1 sells the granted stock into cash
    EDGE_OVER_COST = EDGE_OVER_COST
    EDGE_BUFFER = EDGE_BUFFER
    SHORT_GROSS = 0.25         # all fade shorts together: at most this fraction of net worth
    SHORT_SCALE = 0.5          # a fade short is this fraction of a long entry's size
                               # (replay wk 3-5: full size +$5,089 / max DD $1,235; half +$4,165 / $616)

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
        self.books_ready = True     # W7Bot clears this until the exchange's books are in
        self.position_limit = VENUE_POSITION_CAP
        self._halts: dict[str, float] = {}           # symbol -> logical time it may resume
        self._market_halt_until: float | None = None
        self.margin_called = False
        self._probe: dict[str, int] = {}             # symbol -> probe attempts left
        self.breakers_on = False                     # SESSION_OPEN scenario flag circuit_breakers
        self._short_alerted: set[str] = set()
        self._no_short: set[str] = set()             # SSR / no borrow this block: no new shorts
        self._covering: set[str] = set()             # unplanned shorts being bought back
        self._ewma: dict[str, float] = {}            # O(1) rolling mid: the flash reference
        self._flash: dict[str, dict] = {}            # symbol -> one flash fade's state
        self.flashes_seen = 0
        self.flashes_sent = 0
        self._ipo_live: set[str] = set()             # IPOs priced in THIS block: their allocation exits
        self._hb_t: dict[str, float] = {}            # probe symbol -> when its buy filled
        self._hb_tries: dict[str, int] = {}          # probe symbol -> exit IOCs sent
        self._lat = deque(maxlen=5000)               # on_tick durations, us
        self._lat_logged = 0.0
        self.send_ok = lambda: True                  # W7Bot: False while the message budget is spent
        self.taker = DEFAULT_TAKER
        self._last_order: dict[str, int] = {}
        self._entry: dict[str, tuple[float, int]] = {}
        self._heartbeat: set[str] = set()
        self._last_entry: dict[str, float] = {}
        self._last_exit: dict[str, float] = {}
        self._entry_qty: dict[str, int] = {}
        self._ipo_px: dict[str, float] = {}         # IPO symbol -> offer price (our cost basis)
        self._ipo_symbols: set[str] = set(IPO_SYMBOLS_KNOWN)
        self._last_cash: float | None = None        # the latest book, for sizing an IPO indication
        self._last_nw: float | None = None
        self._last_pos: dict[str, int] = {}
        self._heartbeat_sent = False

    def now(self) -> float:
        """Logical seconds: on_tick calls x the loop interval."""
        return self._n * config.TICK_INTERVAL_SEC

    # ── IPO ────────────────────────────────────────────────────────────────
    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int,
               data: dict) -> tuple[int, float] | None:
        """An indication for EVERY deal (Week 6: VLTA — the course requires a bid).

        Price: the bottom of the range. We are allocated only if the deal
        prices there (an indication below the clearing price gets nothing),
        so the bid meets the requirement at little risk: the post-listing
        exit takes +0.8 % or stops at -1.5 %, so the average +12 % pop is not
        ours to earn, while a quarter of deals break issue.
        Size: the smallest of
          - IPO_MAX_QTY,
          - the seat cap left after what we hold (an allocation counts toward
            the position limit, and the venue never trims it to fit), and
            what the seat's $150k / 1000-share gross budgets leave,
          - IPO_RISK_FRACTION of net worth at the top price,
          - cash above CASH_FLOOR at the top price (the venue rejects an
            indication the cash cannot back),
          - the deal size (the venue rejects more).
        Allocation is pro rata, so we bid the size we actually want.
        """
        if not symbol or not (hi > 0) or hi < lo:
            return None
        self._ipo_symbols.add(symbol)
        px = round(float(lo if lo > 0 else hi), 2)
        room = min(self.position_cap() - max(0, int(self._last_pos.get(symbol, 0))),
                   self.room(px))
        if self._last_nw and self._last_cash is not None:
            by_risk = int(IPO_RISK_FRACTION * self._last_nw / px)
            by_cash = int(max(0.0, self._last_cash - CASH_FLOOR) / px)
        else:
            by_risk = by_cash = IPO_DEFAULT_QTY
        qty = min(IPO_MAX_QTY, room, by_risk, by_cash, int(shares) if shares else room)
        if qty <= 0:
            logger.warning("IPO %s: no room for an indication (cap room %d, risk %d, cash %d)",
                           symbol, room, by_risk, by_cash)
            return None
        logger.info("IPO bid %s qty=%d max=%.2f (range %.2f-%.2f, %s shares offered)",
                    symbol, qty, px, lo, hi, shares)
        return qty, px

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
        self._no_short.clear()
        self._covering.clear()
        self._flash.clear()
        self._ipo_live.clear()
        self._hb_t.clear()
        self._hb_tries.clear()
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
        if event == "FLASH":
            self.on_flash(data)
            return
        if event.startswith("IPO"):
            sym = data.get("symbol")
            if sym:
                self._ipo_symbols.add(sym)            # never traded on calendar events or as a heartbeat
            if sym and event in ("IPO_PRICED", "IPO_LISTED"):
                self._ipo_live.add(sym)               # this block's deal: its allocation gets the IPO exit
            if sym and event not in ("IPO_OPEN", "IPO_ANNOUNCE", "IPO_SUB_RESULT"):
                for key in ("offer_price", "price", "final_price"):
                    try:
                        val = float(data.get(key))
                    except (TypeError, ValueError):
                        continue
                    if val > 0:
                        self._ipo_px[sym] = val       # our cost basis for the allocation
                        logger.info("IPO price captured: %s %.2f (%s)", sym, val, event)
                        break
            return
        if event != "CALENDAR_EVENT":
            return
        pct = float(data.get("pct") or 0.0)
        if pct == 0.0 or abs(pct) < self.MIN_EVENT_PCT:
            return
        ramp_s = max(1, int(data.get("ramp_ticks") or 15)) * VENUE_TICK_SEC
        ov = float(data.get("overshoot") or 1.0)
        cost = 2 * self.taker * self.EDGE_OVER_COST + self.EDGE_BUFFER
        ride_edge = (RIDE_TAKE * ov - ENTRY_SLIPPAGE) * pct
        drop_edge = (ov - self.DERISK_AT) * abs(pct)
        skip_derisk = (self.breakers_on and self.SKIP_DERISK_ABOVE is not None
                       and abs(pct) >= self.SKIP_DERISK_ABOVE)
        rebound_edge = (ov - 1.0) * abs(pct)
        for sym in data.get("affected") or ([data["symbol"]] if data.get("symbol") else []):
            pre = self._mids.get(sym)
            if not pre or sym in self._ipo_symbols:
                continue
            if pct > 0:
                if ride_edge <= cost:
                    continue
                mode = "ride"
            else:
                # skipping the derisk leaves only the trough buy: edge = trough -> pre
                if (abs(pct) if skip_derisk else drop_edge) <= cost:
                    continue
                mode = "fade"
            p = Plan(sym, mode, pre, pct, ov, self.now(), ramp_s,
                     state="enter" if mode == "ride" else ("wait" if skip_derisk else "derisk"))
            if mode == "fade" and rebound_edge <= cost:
                p.extra_ok = False
            self.plans[sym] = p
            logger.info("EVENT plan %s %s pct=%+.3f ramp=%.0fs", sym, mode, pct, ramp_s)

    def on_fill(self, side, symbol, quantity, price):
        # quiet-time entry bookkeeping — NOT for event-plan fills: those
        # shares belong to the plan (incl. restored core); handing them to the
        # quiet exit let its stop-loss dump GOOGL at the trough (Oct 23).
        f = self._flash.get(symbol)
        if f is not None:                             # a flash fade owns this symbol's fills
            if side == f["side"]:
                f["filled"] += quantity
                if f["state"] == "done":
                    f["state"] = "exit"               # a late entry fill: unwind it
            else:
                f["out"] += quantity
            return
        oldq = self._entry_qty.get(symbol, 0)
        if side == "buy" and symbol in self._heartbeat:
            self._probe.pop(symbol, None)             # the probe filled: activity resumed
            self._hb_t[symbol] = self.now()
        if side == "sell" and symbol in self._heartbeat and symbol not in self.plans:
            self._heartbeat.discard(symbol)           # the probe's exit filled
            self._hb_tries.pop(symbol, None)
            self._hb_t.pop(symbol, None)
        if (symbol in self.plans or (side == "buy" and symbol in self._covering)
                or (side == "buy" and self._last_pos.get(symbol, 0) < 0)):
            pass                                      # a cover buys back a short: no quiet-exit entry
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
        """Timed (Lab 6, step 5): every decision is O(symbols + open plans) per
        tick, never O(history) — no market.prices() rescans on the hot path."""
        t0 = time.perf_counter()
        try:
            return self._decide(market, portfolio)
        finally:
            self._lat.append((time.perf_counter() - t0) * 1e6)
            if self.now() - self._lat_logged >= LATENCY_LOG_SEC and len(self._lat) >= 20:
                self._lat_logged = self.now()
                logger.info("LATENCY %s", self.latency_line())

    def latency_line(self) -> str:
        xs = sorted(self._lat)                        # once a minute, off the hot path
        q = lambda f: xs[min(int(f * len(xs)), len(xs) - 1)]
        return (f"on_tick p50={q(.50):.0f}us p95={q(.95):.0f}us p99={q(.99):.0f}us "
                f"max={xs[-1]:.0f}us over {len(xs)} ticks (budget {TICK_BUDGET_US:,}us)")

    def _decide(self, market, portfolio):
        self._n += 1
        a = 1.0 - 0.5 ** (config.TICK_INTERVAL_SEC / EWMA_HALFLIFE_SEC)
        for sym in market.symbols():
            mid = market.mid_price(sym)
            if _ok(mid) and _ok(market.best_bid(sym)) and _ok(market.best_ask(sym)):
                self._mids[sym] = mid
                e = self._ewma.get(sym)
                self._ewma[sym] = mid if e is None else e + a * (mid - e)   # O(1)
        if not self.books_ready:
            return None                               # positions / cash not known yet: no orders
        self._check_long_only(portfolio)
        nw = _net_worth(portfolio, market)
        self._last_cash, self._last_nw = portfolio.cash, nw
        self._last_pos = dict(portfolio.positions)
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

        if not self.send_ok():
            return None                               # the message budget is spent: decide next tick

        # 0) flashes first: the jump is gone within ~2 ticks
        sig = self._flash_step(market, portfolio, nw)
        if sig is not None:
            return sig

        # 1) events next, most urgent plan wins; one order per tick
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

    # ── Week 7 flashes ─────────────────────────────────────────────────────
    def on_flash(self, data: dict) -> None:
        """A FLASH: one symbol jumped `pct` and walks back within revert_ticks.
        Queue a fade against the jump from the pre-flash reference (the EWMA)."""
        sym = data.get("symbol")
        try:
            pct = float(data.get("pct") or 0.0)
        except (TypeError, ValueError):
            pct = 0.0
        self.flashes_seen += 1
        ref = self._ewma.get(sym) or self._mids.get(sym)
        logger.warning("FLASH %s %+.2f%% (revert %s ticks) ref %.2f", sym, 100 * pct,
                       data.get("revert_ticks"), ref or 0.0)
        if not sym or not pct or not ref or sym in self.plans or self._flash_live(sym):
            return
        self._flash[sym] = {"side": "sell" if pct > 0 else "buy", "pct": pct, "ref": ref,
                            "t0": self.now(), "state": "new", "qty": 0, "filled": 0, "out": 0,
                            "sent_at": None, "exit_at": -1e9}

    def _flash_live(self, sym: str) -> bool:
        f = self._flash.get(sym)
        return f is not None and f["state"] != "done"

    def _flash_step(self, market, portfolio, nw):
        """new -> enter (IOC against the jump) -> wait (for the fill) -> exit
        (back out once home, or after FLASH_HOLD_SEC) -> done. O(open flashes)."""
        now = self.now()
        for sym, f in list(self._flash.items()):
            if f["state"] == "done":
                if now - f["t0"] > FLASH_KEEP_SEC:
                    del self._flash[sym]
                continue
            if not self.tradeable(sym):
                continue
            bid, ask = market.best_bid(sym), market.best_ask(sym)
            bid, ask = (bid if _ok(bid) else None), (ask if _ok(ask) else None)
            if f["state"] == "new":
                if now - f["t0"] > 4.0:               # graded within 5 s: too late now
                    f["state"] = "done"
                    continue
                ref, pct = f["ref"], f["pct"]
                pos = int(portfolio.positions.get(sym, 0))
                held = max(-pos, 0) if f["side"] == "sell" else max(pos, 0)
                qty = min(FLASH_QTY_MAX, int(FLASH_RISK * nw / ref), self.position_cap() - held,
                          self.room(ref) + (max(pos, 0) if f["side"] == "sell" else 0))
                f.update(qty=max(1, qty), state="enter", sent_at=now)
                self.flashes_sent += 1
                limit = ref * (1 + pct * FLASH_LIMIT_FRAC)
                logger.info("FLASH FADE %s %s %d @ %.2f (ref %.2f, %+.2f%%)", sym, f["side"],
                            f["qty"], limit, ref, 100 * pct)
                return Signal(symbol=sym, side=f["side"], quantity=f["qty"], price=round(limit, 2))
            if f["state"] == "enter":                 # the IOC went out last tick
                f["state"] = "wait"
            if f["state"] == "wait":
                if now - f["sent_at"] < FLASH_FILL_WAIT_SEC:
                    continue
                f["state"] = "exit" if f["filled"] > f["out"] else "done"
                if f["state"] == "done":
                    continue
            left = f["filled"] - f["out"]
            if left <= 0:
                f["state"] = "done"
                continue
            mid = self._mids.get(sym)
            home = mid is not None and (mid <= f["ref"] * 1.001 if f["side"] == "sell"
                                        else mid >= f["ref"] * 0.999)
            if not (home or now - f["sent_at"] >= FLASH_HOLD_SEC) or now - f["exit_at"] < 1.0:
                continue
            f["exit_at"] = now
            if f["side"] == "sell" and ask:
                return Signal(symbol=sym, side="buy", quantity=left,
                              price=round(ask * (1 + FLASH_EXIT_SLIP), 2))
            if f["side"] == "buy" and bid:
                return Signal(symbol=sym, side="sell", quantity=left,
                              price=round(bid * (1 - FLASH_EXIT_SLIP), 2))
        return None

    def _check_long_only(self, portfolio) -> None:
        """The only short this bot means is a fade plan's (up to its short_qty).
        Any other negative position is an oversell (Oct 29: NFLX -68) or someone
        else trading this seat: say so, once."""
        for sym, q in portfolio.positions.items():
            p = self.plans.get(sym)
            planned = (p is not None and q >= -p.short_qty) or self._flash_live(sym)
            if q < 0 and not planned and sym not in self._short_alerted:
                self._short_alerted.add(sym)
                logger.error("SHORT %s %+d outside a fade plan — sells blocked; check for an oversell "
                             "or a second process on this seat", sym, q)
            elif q >= 0:
                self._short_alerted.discard(sym)

    def short_room(self, symbol: str) -> int:
        """How far below zero a sell may take `symbol` right now: the fade
        plan's short_qty while it is derisking, else 0 (long-only)."""
        f = self._flash.get(symbol)
        if f is not None and f["side"] == "sell" and f["state"] == "enter" and symbol not in self._no_short:
            return f["qty"]
        p = self.plans.get(symbol)
        if p is None or p.state != "derisk" or symbol in self._no_short:
            return 0
        return p.short_qty

    def no_short(self, symbol: str | None, why: str) -> None:
        """The venue refused a short (SSR, no borrow): sell only the core from
        here on, and buy back whatever was already sold short."""
        if not symbol:
            return
        self._no_short.add(symbol)
        p = self.plans.get(symbol)
        if p is not None and p.state == "derisk":
            p.short_qty = max(0, p.core_sold - p.core0)
        logger.warning("NO SHORT %s for this block (%s)", symbol, why)

    # ── plan state: survives a restart ────────────────────────────────────
    def state_dict(self, wall_now: float) -> dict:
        """Live plans and halts, with ages instead of clock readings (the
        logical clock restarts at 0 in a new process)."""
        now = self.now()
        plans = {}
        for sym, p in self.plans.items():
            d = asdict(p)
            d.pop("log", None)
            d["age"] = now - d.pop("t0")
            plans[sym] = d
        return {"saved_at": wall_now, "plans": plans,
                "halts": {s: until - now for s, until in self._halts.items()},
                "market_halt": (self._market_halt_until - now) if self._market_halt_until else None}

    def load_state(self, d: dict, wall_now: float, max_age_s: float) -> int:
        """Re-adopt the plans a previous process saved, if they are recent.
        The wall clock is read only here, at the restart edge, to age them."""
        elapsed = wall_now - float(d.get("saved_at", 0.0))
        if not 0 <= elapsed <= max_age_s:
            return 0
        now = self.now()
        for sym, f in (d.get("plans") or {}).items():
            f = dict(f)
            age = float(f.pop("age"))
            self.plans[sym] = Plan(t0=now - age - elapsed, **f)
        for sym, left in (d.get("halts") or {}).items():
            if left - elapsed > 0:
                self._halts[sym] = now + left - elapsed
        mh = d.get("market_halt")
        if mh is not None and mh - elapsed > 0:
            self._market_halt_until = now + mh - elapsed
        return len(d.get("plans") or {})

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
            if sym in self._ipo_live:                # this block's allocation (Nov 6 sold the ORCA grant)
                ipo_px = self._ipo_px.get(sym)
                base = ipo_px or market.best_bid(sym) or 0.0
                self._entry.setdefault(sym, (base, self.now()))
                if ipo_px:
                    self._entry[sym] = (ipo_px, self._entry[sym][1])
            if sym not in self._entry:
                continue
            bid, ask = market.best_bid(sym), market.best_ask(sym)
            entry_px, entry_t = self._entry[sym]
            if not _ok(bid) or not _ok(entry_px):
                continue
            ret = bid / entry_px - 1
            if sym in self._heartbeat:                       # 1-share probe
                if self.now() - self._hb_t.get(sym, entry_t) >= HEARTBEAT_HOLD_SEC:
                    # IOC at the bid, EXIT_GAP_SEC apart; one that misses a falling
                    # book (Nov 6: TSLA, NFLX) is re-sent a step lower, at most
                    # HB_EXIT_TRIES times. on_fill clears the probe when it fills.
                    tries = self._hb_tries.get(sym, 0)
                    if tries >= HB_EXIT_TRIES:
                        self._heartbeat.discard(sym)          # give up: FLAT_CORE unwinds it
                        self._hb_tries.pop(sym, None)
                        self._entry.pop(sym, None)
                        self._entry_qty.pop(sym, None)
                        continue
                    self._hb_tries[sym] = tries + 1
                    self._last_exit[sym] = self.now()
                    return self._out(sym, "sell", min(qty, 1), bid * (1 - HB_EXIT_STEP * tries))
                continue
            held = self.now() - entry_t
            if (ret >= round_trip + 0.002 or ret <= -STOP_LOSS
                    or (held >= MAX_HOLD_SEC and ret >= round_trip)
                    or held >= MAX_HOLD_SEC * 5):
                mine = (max(0, qty - self._base.get(sym, 0)) if sym in self._ipo_live
                        else self._entry_qty.get(sym, 0))
                sell = min(qty, mine)
                if sell <= 0:
                    continue
                if portfolio.can_sell(sym, sell):
                    self._last_exit[sym] = self.now()
                    return self._out(sym, "sell", sell, bid)

        # Unplanned shorts (Oct 29's NFLX -63): buy back in small chunks once the
        # open has settled, at a tight spread; by COVER_BY_SEC at any spread.
        for sym, qty in list(portfolio.positions.items()):
            if qty >= 0:
                self._covering.discard(sym)
                continue
            if (sym in self.plans or self._flash_live(sym) or self.now() < COVER_AFTER_SEC
                    or not self.tradeable(sym) or not self._ready(sym)):
                continue
            bid, ask = market.best_bid(sym), market.best_ask(sym)
            if not (_ok(bid) and _ok(ask)):
                continue
            late = self.now() >= COVER_BY_SEC
            if not late and (ask - bid) / bid > COVER_MAX_SPREAD:
                continue
            n = min(-int(qty), COVER_CHUNK)
            if portfolio.can_buy(sym, n, ask):
                self._covering.add(sym)
                logger.info("COVER %s: buying back %d of %+d%s", sym, n, qty,
                            " (deadline: any spread)" if late else "")
                return self._out(sym, "buy", n, ask * (1.003 if late else 1.0))

        # Post-resume probe: 1 share at the ask, sold by the heartbeat exit above.
        # Waits for the symbol's event plan to finish (its fills are the plan's).
        for sym, left in list(self._probe.items()):
            if (sym in self.plans or self._flash_live(sym) or not self.tradeable(sym)
                    or self.now() - self._last_order.get(sym, -1e9) < PROBE_RETRY_SEC):
                continue                              # Nov 6: a 6 s ack made a 3 s retry buy twice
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
                if (sym in self._ipo_symbols or sym in self.plans or not self.tradeable(sym)
                        or not (_ok(bid) and _ok(ask))):
                    continue
                spread = (ask - bid) / bid
                if best is None or spread < best[0]:
                    best = (spread, sym, ask)
            if best and portfolio.can_buy(best[1], 1, best[2]):
                self._heartbeat_sent = True
                self._heartbeat.add(best[1])
                return self._out(best[1], "buy", 1, best[2])

        # FLAT_CORE: the granted inventory goes to cash, a tight-spread chunk at a
        # time. Cash earns the score's risk-free rate; stock carries the market
        # and earns nothing (every Nov 6 score was negative on inventory alone).
        if self.FLAT_CORE and self.now() >= FLAT_AFTER_SEC:
            best = None
            for sym, qty in portfolio.positions.items():
                if (qty <= 0 or sym in self.plans or self._flash_live(sym) or sym in self._heartbeat
                        or sym in self._entry or not self.tradeable(sym) or not self._ready(sym)):
                    continue
                bid, ask = market.best_bid(sym), market.best_ask(sym)
                if not (_ok(bid) and _ok(ask)) or (ask - bid) / bid > FLAT_MAX_SPREAD:
                    continue
                if best is None or qty * bid > best[0]:
                    best = (qty * bid, sym, qty, bid)
            if best:
                _, sym, qty, bid = best
                n = min(qty, FLAT_CHUNK)
                logger.info("FLAT %s: selling %d of %d granted shares into cash", sym, n, qty)
                return self._out(sym, "sell", n, bid)

        # Dip buys: expected reversion must beat the round-trip fee.
        if not QUIET_DIP_BUYS:
            return None
        need = FEE_MARGIN * round_trip
        floor = self._start_cash * CASH_RESERVE
        best, best_dip = None, need
        for sym in market.symbols():
            if (sym in self._ipo_symbols or sym in self.plans or sym in self._heartbeat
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
            if (p.state == "derisk" and self.FADE_SHORT and not halted
                    and sym not in self._no_short):
                p.short_qty = self._short_size(bid or mid, nw, pos)
                if p.short_qty:
                    logger.info("FADE SHORT %s: derisk sells core %d + short %d", sym,
                                p.core0, p.short_qty)
        if p.state == "derisk":
            left = p.core0 + p.short_qty - p.core_sent
            floor_px = p.pre * (1 + self.DERISK_AT * p.pct)
            qty = min(left, MAX_CHUNK, _depth(market, sym, "bids", floor_px)) if bid else 0
            room = 0 if sym in self._no_short else p.short_qty
            qty = min(qty, pos + room)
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
        """Hard per-symbol share cap for this seat: an even share of the venue's
        team limit (the venue sums every seat of the team)."""
        return self.position_limit // max(1, TEAM_SEATS)

    @staticmethod
    def gross(positions: dict) -> int:
        """Gross shares: |position| summed over every symbol, long and short."""
        return sum(abs(int(q)) for q in positions.values())

    def gross_room(self) -> int:
        """Shares of new exposure the seat's SEAT_GROSS_SHARES budget still allows."""
        return max(0, SEAT_GROSS_SHARES - self.gross(self._last_pos))

    def mark(self, symbol: str) -> float:
        return self._mids.get(symbol) or self._ipo_px.get(symbol) or 0.0

    def gross_usd(self, positions: dict) -> float:
        """Gross exposure in dollars: |shares| x mark over every symbol."""
        return sum(abs(int(q)) * self.mark(s) for s, q in positions.items() if q)

    def room(self, px: float) -> int:
        """New shares at px both seat budgets still allow (shares and dollars)."""
        usd = max(0.0, SEAT_GROSS_USD - self.gross_usd(self._last_pos))
        return min(self.gross_room(), int(usd / px)) if px > 0 else 0

    def _size(self, px, nw, pos):
        if not px > 0:
            return 0
        by_risk = int(RISK_FRACTION * nw / px)
        return max(0, min(MAX_SHARES, self.position_cap() - max(pos, 0), by_risk,
                          self.room(px)))

    def _short_size(self, px, nw, pos):
        """Shares to sell short in a fade, beyond the core: the same risk budget
        as a long entry, the position never below -position_cap(), and all
        open fade shorts together within SHORT_GROSS of net worth (a
        market-wide event fades every symbol at once)."""
        if not px > 0:
            return 0
        open_short = sum(p.short_qty * self._mids.get(s, 0.0) for s, p in self.plans.items())
        by_gross = int(max(0.0, self.SHORT_GROSS * nw - open_short) / px)
        by_risk = int(RISK_FRACTION * nw / px)
        by_seat = self.room(px) + max(pos, 0)              # selling the core frees its budget
        full = max(0, min(MAX_SHARES, self.position_cap() - max(-pos, 0), by_risk, by_gross,
                          by_seat))
        return int(full * self.SHORT_SCALE)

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
SHORT_REJECTS = ("SSR_RESTRICTED", "BORROW_UNAVAILABLE")   # the venue's short-sale brakes
STATE_SAVE_S = 1.0     # write the live plans to disk this often (wall clock: an edge)
PLAN_RESUME_MAX_S = 600.0   # a state file older than this is a previous session's: ignored
WATCHDOG_S = 5.0
NO_DATA_ALERT_S = 30.0      # no frame from the exchange this long: log an error
NO_DATA_RECONNECT_S = 60.0  # ... this long: drop the socket and reconnect (Oct 29: a 2.3-min stall)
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

    def order(self, order) -> None:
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


class W7Bot(_AdaptedTraderBot):
    """SDK plumbing plus our own books, reconciliation, backoff and IOC orders."""

    def __init__(self, owner: Week7Trader) -> None:
        super().__init__(owner)
        owner.books_ready = False    # no orders until _sync() has the exchange's books
        self.ledger = Ledger()
        self.rejects = 0
        self.n_sent = 0               # order messages sent (the quota's denominator)
        self.quota_rejects = 0
        self.throttled = 0            # orders our own bucket held back
        self._tokens = ORDER_BURST
        self._tok_t = time.monotonic()
        self._rate = ORDER_RATE_PER_SEC
        owner.send_ok = self._has_token
        self._recent_rejects: deque[float] = deque()   # wall times of non-halt rejects
        self._last_symbol: str | None = None          # symbol of the last order sent
        self._pending: dict[tuple[str, str], list[list]] = {}   # (symbol, side) -> [[sent_at, qty_left, price]]
        self.connects = 0
        self.auction = False
        self._resync = True          # next exchange snapshot: adopt its books
        self._closing = False        # next leaderboard row after the close: reconcile
        self._last_row: dict | None = None
        self._lb_tick = 0
        self._ipo_offer: dict[str, float] = {}
        self._ipo_bid_syms: set[str] = set()       # deals we sent an indication for
        self._ipo_pending: dict[str, int] = {}     # allocation seen before its IPO_PRICED: qty
        self._inferred_cash = 0.0
        self._entry_from_board: set[str] = set()
        self.tape: Tape | None = None   # opened by run(), so offline tests write nothing
        self.state_path: Path | None = None   # set by run(); offline tests set it themselves
        self._last_frame = time.monotonic()
        self._quiet_alerted = False

    # ── connection ──────────────────────────────────────────────────────
    async def run(self) -> None:
        """Connect and trade; on any drop, reconnect with backoff + jitter."""
        _print_startup()
        logger.info("CODE %s", code_version())
        self.state_path = Path(os.environ.get("STATE_DIR", "sessions/state")) / f"{config.TEAM_ID}.json"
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
                self._last_frame = time.monotonic()
                tasks = [asyncio.create_task(self.trading_loop()),
                         asyncio.create_task(self._state_loop()),
                         asyncio.create_task(self._watchdog_loop()),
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
            self._last_frame = time.monotonic()
            self._quiet_alerted = False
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
            elif moved > 0 and sym in self._ipo_bid_syms:
                # The venue books the allocation (PortfolioUpdate) just BEFORE it
                # broadcasts IPO_PRICED: hold it until the offer price arrives.
                self._ipo_pending[sym] = moved
                logger.info("IPO allocation %d %s received — booked at the offer on IPO_PRICED",
                            moved, sym)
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
        _console.print(self.portfolio_line(msg))
        state = {"cash": msg.cash, "positions": dict(msg.positions),
                 "realized_pnl": msg.realized_pnl,
                 "fees": msg.total_fees_paid - msg.total_rebates_earned}
        if self._resync:
            self._sync("PortfolioUpdate", state)
        else:
            self._book_non_trade(state["positions"])

    def portfolio_line(self, msg: PortfolioUpdate) -> str:
        """The SDK's leaderboard line, printed for every PortfolioUpdate too
        (the leaderboard only comes every ~25 s): the exchange's own numbers."""
        rank = (self._last_row or {}).get("rank", "?")
        fees = msg.total_fees_paid - msg.total_rebates_earned
        return (f"[cyan]Tick {self._lb_tick}[/cyan]  rank=#{rank}  "
                f"net_worth=${msg.net_worth:,.2f}  realized_pnl={msg.realized_pnl:+,.2f}  "
                f"unrealized_pnl={msg.unrealized_pnl:+,.2f}  cash=${msg.cash:,.2f}  fees={fees:,.2f}")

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
        self._lb_tick = msg.tick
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
        self.resume_plans()

    # ── plan state on disk ──────────────────────────────────────────────
    def resume_plans(self) -> int:
        """After a restart: re-adopt the plans the last process left running.
        (A reconnect inside one process still has them in memory: nothing to do.)"""
        if self._owner.plans or not self.state_path or not self.state_path.exists():
            return 0
        try:
            d = json.loads(self.state_path.read_text())
        except (OSError, ValueError) as exc:
            logger.warning("STATE file unreadable (%s) — starting without plans", exc)
            return 0
        n = self._owner.load_state(d, time.time(), PLAN_RESUME_MAX_S)
        logger.warning("STATE %s: %s", self.state_path,
                       f"resumed {n} plan(s): {sorted(self._owner.plans)}" if n
                       else "too old or empty — ignored")
        return n

    def save_plans(self) -> None:
        if not self.state_path:
            return
        if not self._owner.plans:
            self.clear_plans()
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._owner.state_dict(time.time())))
        tmp.replace(self.state_path)                     # atomic: a crash never leaves half a file

    def clear_plans(self) -> None:
        if self.state_path:
            with contextlib.suppress(FileNotFoundError):
                self.state_path.unlink()

    async def _state_loop(self) -> None:
        while True:
            await asyncio.sleep(STATE_SAVE_S)
            if self._owner.books_ready:
                self.save_plans()

    async def _watchdog_loop(self) -> None:
        """The exchange streams books every tick. Silence means a stalled socket."""
        while True:
            await asyncio.sleep(WATCHDOG_S)
            await self.check_feed(time.monotonic())

    async def check_feed(self, now: float) -> None:
        quiet = now - self._last_frame
        if quiet >= NO_DATA_RECONNECT_S:
            logger.error("NO DATA for %.0fs — dropping the socket to reconnect", quiet)
            self._last_frame = now
            if self._ws:
                await self._ws.close()
        elif quiet >= NO_DATA_ALERT_S and not self._quiet_alerted:
            self._quiet_alerted = True
            logger.error("NO DATA from the exchange for %.0fs — stalled connection?", quiet)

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
        o = self._owner
        logger.info("SESSION SUMMARY connects=%d rejects=%d · sent %d, quota rejects %d (%.1f%%), "
                    "held back %d · flashes seen %d, faded %d · %s · %s", self.connects,
                    self.rejects, self.n_sent, self.quota_rejects,
                    100 * self.quota_rejects / max(1, self.n_sent), self.throttled,
                    o.flashes_seen, o.flashes_sent,
                    o.latency_line() if o._lat else "no ticks", self.ledger.summary(self._marks()))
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
        if msg.code in SHORT_REJECTS:
            # the venue's short brakes, not a fault of ours: stop shorting the symbol
            self._owner.no_short(self._last_symbol, msg.code)
            logger.warning("REJECT [%s] %s", msg.code, msg.message)
            return
        if msg.code in QUOTA_REJECTS or "quota" in (msg.message or "").lower():
            self.quota_rejects += 1                   # graded < 5 %: slow our own bucket down
            self._rate = max(0.25, self._rate * 0.5)
            logger.warning("QUOTA reject %d of %d sent — rate now %.2f/s: %s",
                           self.quota_rejects, self.n_sent, self._rate, msg.message)
            return
        self.rejects += 1
        self._recent_rejects.append(time.monotonic())
        logger.warning("REJECT #%d [%s] %s", self.rejects, msg.code, msg.message)
        if msg.code == "LIQUIDATED":
            logger.error("LIQUIDATED — the exchange has barred this account")

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(ORDER_BURST, self._tokens + (now - self._tok_t) * self._rate)
        self._tok_t = now

    def _has_token(self) -> bool:
        """Week 7 quota: 8 messages per tick per TEAM and venue; our seat keeps
        to ORDER_RATE_PER_SEC so the five seats together stay under it."""
        self._refill()
        return self._tokens >= 1.0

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
        """The hard limits, whatever the strategy asked for: sells never below
        -short_room() (0 unless a fade plan is derisking: long-only otherwise),
        position <= position_cap(), gross <= SEAT_GROSS_USD and <= SEAT_GROSS_SHARES (only
        the part of an order that grows |position| uses the budget), and buys
        paid from cash above CASH_FLOOR (no margin loan, so nothing for a
        margin call to liquidate). Orders still in flight count as done, so a
        slow fill can't oversell (Oct 29: 6 NFLX sells in 3 s on a stale
        position left us short 68)."""
        pos = int(self.portfolio.positions.get(symbol, 0))
        qty = min(qty, self._gross_cap(side, symbol, pos, price))
        if side == "sell":
            room = min(self._owner.short_room(symbol), self._owner.position_cap())
            return max(0, min(qty, pos + room - self.pending(symbol, "sell")))
        pos = max(0, pos)
        qty = min(qty, self._owner.position_cap() - pos - self.pending(symbol, "buy"))
        per_share = price * (1 + self._owner.taker + 0.001)
        spendable = self.portfolio.cash - CASH_FLOOR
        return max(0, min(qty, int(spendable // per_share) if per_share > 0 else 0))

    def _gross_cap(self, side: str, symbol: str, pos: int, price: float) -> int:
        """Most shares this order may have under the seat's gross budget: the
        shares that shrink |position| are free, the rest use the budget.
        Every order still in flight counts as growing exposure (conservative)."""
        if not price > 0:
            return 0
        owner = self._owner
        mark = lambda s: price if s == symbol else owner.mark(s)
        shares = owner.gross(self.portfolio.positions)
        usd = sum(abs(int(q)) * mark(s) for s, q in self.portfolio.positions.items() if q)
        for s, sd in list(self._pending):
            self.pending(s, sd)                                # drops the expired / filled
            for e in self._pending[(s, sd)]:
                shares += e[1]
                usd += e[1] * (e[2] if len(e) > 2 else mark(s))
        shrink = max(0, (-pos if side == "buy" else pos) - self.pending(symbol, side))
        return shrink + max(0, min(SEAT_GROSS_SHARES - shares, int((SEAT_GROSS_USD - usd) / price)))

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
        if not self._has_token():
            self.throttled += 1
            return
        self._tokens -= 1.0
        self.n_sent += 1
        self._last_symbol = signal.symbol
        self._pending.setdefault((signal.symbol, signal.side), []).append([time.monotonic(), qty, signal.price])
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
        if msg.event == "SESSION_PREOPEN":
            self.clear_plans()                           # a new block: old plans are not ours
        if msg.event == "SESSION_OPEN":
            scen = d.get("scenario") or {}
            limit = scen.get("position_limit")
            if limit:
                self._owner.position_limit = int(limit)
            if "flags" in scen:
                self._owner.breakers_on = bool((scen.get("flags") or {}).get("circuit_breakers"))
            logger.info("POSITION LIMIT %d per symbol (we cap at %d) · gross cap $%s / %d shares · "
                        "circuit breakers %s",
                        self._owner.position_limit, self._owner.position_cap(),
                        f"{SEAT_GROSS_USD:,.0f}", SEAT_GROSS_SHARES,
                        "ON" if self._owner.breakers_on else "off")
        elif msg.event == "LIQUIDATION":
            logger.error("LIQUIDATION event: %s", msg.message)
        if msg.event == "IPO_PRICED" and d.get("symbol") and d.get("offer_price"):
            sym, offer = d["symbol"], float(d["offer_price"])
            if sym in self._ipo_pending:
                qty = self._ipo_pending.pop(sym)
                self.ledger.apply_allocation(sym, qty, offer)
                logger.info("IPO ALLOCATED %d %s @ %.2f", qty, sym, offer)
            else:
                self._ipo_offer[sym] = offer              # the allocation is still to come
        elif msg.event == "DIVIDEND" and d.get("symbol"):
            self.ledger.apply_dividend(d["symbol"], float(d.get("amount_per_share", 0.0)))
        elif msg.event == "SESSION_CLOSED":
            self._closing = True
            self.clear_plans()
        await super()._on_session_event(msg)

    async def _send(self, msg) -> None:
        """The SDK sends the IPO indication itself (not through _place_order): tape it too."""
        if isinstance(msg, IPOSubscribe):
            self._ipo_bid_syms.add(msg.symbol)
            if self.tape:
                self.tape.order(msg)
        await super()._send(msg)

    async def flatten_all_positions(self) -> None:
        """Disabled: the stock market-order flatten cost ~$820 of spread on Oct 23."""
        logger.info("SESSION_CLOSED: keeping positions (no market flatten)")


def code_version() -> str:
    """Which code is running: this file's sha256 and mtime, and the git commit."""
    path = Path(__file__).resolve()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    try:
        git = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=2).stdout.strip() or "?"
        dirty = subprocess.run(["git", "-C", str(path.parent), "status", "--porcelain", "--", str(path)],
                               capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        git, dirty = "?", ""
    return f"{path.name} sha256 {sha} modified {mtime} · git {git}{' + local changes' if dirty else ''}"


def _run(trader: Week7Trader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    asyncio.run(W7Bot(trader).run())


if __name__ == "__main__":
    try:
        _run(Week7Trader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
